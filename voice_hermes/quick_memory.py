"""Opt-in Quick Call memory: operator policy, a closed English vocabulary and one bounded background queue.

Nothing here opens a memory store. `quick_memory_store` does that inside a worker bound to one profile home, after
proving identity, configuration and paths. Spoken text never leaves this module: only a known slot and value do.
Standard library only, because the worker also imports the vocabulary outside this package.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("voice_hermes.quick_memory")

DEFAULT_PROFILE = "default"
QUEUE_LIMIT = 8
JOB_SECONDS = 60.0
MAX_TEXT = 200
MAX_POLICY_BYTES = 64 * 1024

_REPLY = {"concise": "concise", "short": "concise", "brief": "concise",
          "detailed": "detailed", "thorough": "detailed", "long": "detailed"}
_DRINKS = ("coffee", "espresso", "tea", "green tea", "black tea", "herbal tea", "water", "sparkling water",
           "hot chocolate", "orange juice", "apple juice", "lemonade", "milk")
_COLOURS = ("red", "orange", "yellow", "green", "blue", "purple", "pink", "brown", "black", "white", "grey", "turquoise")

# slot -> (label, allowed values). Values contain no commas or colons: the store adapter relies on that.
SLOTS = {
    "reply_length": ("preferred reply length", ("concise", "detailed")),
    "reply_format": ("preferred reply format", ("bullet points", "no bullet points", "paragraphs")),
    "theme": ("preferred display theme", ("dark mode", "light mode")),
    "units": ("preferred units", ("metric", "imperial")),
    "time_format": ("preferred time format", ("24-hour", "12-hour")),
    "drink": ("favourite drink", _DRINKS),
    "colour": ("favourite colour", _COLOURS),
}


def _same(*values):
    return {v: v for v in values}


def _one_of(mapping):
    return "(?P<value>%s)" % "|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True))


_I = "i (?:now )?(?:prefer|like) "
_HOURS = {"24": "24-hour", "twenty four": "24-hour", "twenty-four": "24-hour", "12": "12-hour", "twelve": "12-hour"}
_COLOUR_WORDS = {**_same(*_COLOURS), "gray": "grey"}
_BULLETS, _FORMATS = {"bullet points": "no bullet points"}, _same("bullet points", "paragraphs")
_THEMES, _UNITS = _same("dark mode", "light mode"), _same("metric", "imperial")

# The WHOLE utterance must be one of these statements. Anything extra (a condition, a second sentence) is skipped.
_STATEMENTS = (
    ("reply_length", _I + _one_of(_REPLY) + " (?:replies|answers|responses)", _REPLY),
    ("reply_format", _I + _one_of(_FORMATS), _FORMATS),
    ("reply_format", "i (?:don't|do not) like " + _one_of(_BULLETS), _BULLETS),
    ("theme", _I + _one_of(_THEMES), _THEMES),
    ("units", "i (?:now )?(?:prefer|use) " + _one_of(_UNITS) + "(?: units)?", _UNITS),
    ("time_format", "i (?:now )?(?:prefer|use) (?:the |a )?" + _one_of(_HOURS) + "[- ]hour (?:time|clock)", _HOURS),
    ("drink", "my favou?rite drink is (?:now )?" + _one_of(_same(*_DRINKS)), _same(*_DRINKS)),
    ("colour", "my favou?rite colou?r is (?:now )?" + _one_of(_COLOUR_WORDS), _COLOUR_WORDS),
)
_LEAD = "(?:(?:actually|correction|sorry|no)[,:]? ){0,2}(?:please )?(?:(?:remember|note)(?: that)? )?"
_TAIL = "(?: from now on| please)?[.!]?"

_ALL = re.compile(r"\bmy (?:saved )?preferences\b|\bwhat do you (?:know|remember) about me\b")
_ASK = re.compile(r"\bmy (?:saved |usual |current )?(?:prefer\w*|favou?rites?|usual)\b"
                  r"|\b(?:do|did|would|might) i (?:usually |normally )?(?:like|prefer|use|want)\b"
                  r"|\bi(?:'d| would| might)? (?:usually |normally )?(?:like|prefer|use)\b")
_CUES = {
    "reply_length": re.compile(r"\b(?:reply|replies|answers?|responses?)\b"),
    "reply_format": re.compile(r"\b(?:bullet points?|paragraphs|(?:reply|answer|response) format)\b"),
    "theme": re.compile(r"\b(?:theme|dark mode|light mode)\b"),
    "units": re.compile(r"\b(?:units?|metric|imperial|measurements?)\b"),
    "time_format": re.compile(r"\b(?:clock|time format)\b"),
    "drink": re.compile(r"\b(?:drinks?|beverages?)\b"),
    "colour": re.compile(r"\bcolou?rs?\b"),
}


class PolicyError(ValueError):
    """A fixed, content-free reason: safe to log."""


@dataclass(frozen=True)
class Grant:
    store: str
    slots: tuple
    aliases: tuple = ()


def _normal(text) -> str:
    if not isinstance(text, str) or len(text) > MAX_TEXT or any(ord(c) < 32 for c in text):
        return ""
    return " ".join(text.replace("’", "'").split()).casefold()


class Policy:
    def __init__(self, owner_scope: str, grants: dict):
        self.owner_scope, self.grants = owner_scope, grants
        self.aliases = {alias: name for name, grant in grants.items() for alias in grant.aliases}
        self._alias_re = {a: re.compile(r"(?<!\w)%s(?!\w)" % re.escape(a)) for a in self.aliases}
        scope = ""
        if self.aliases:
            names = "|".join(re.escape(a) for a in sorted(self.aliases, key=len, reverse=True))
            scope = "(?:for (?:the |my )?(?P<alias>%s)[,:]? )?" % names
        self._statements = tuple((slot, re.compile(_LEAD + scope + core + _TAIL), values)
                                 for slot, core, values in _STATEMENTS)

    def _parse(self, text: str):
        for slot, pattern, values in self._statements:
            match = pattern.fullmatch(text)
            if match:
                alias = match.groupdict().get("alias")
                return (self.aliases[alias] if alias else DEFAULT_PROFILE), slot, values[match["value"]]
        return None

    def statement(self, text):
        """(profile, slot, value) for one certain, permitted preference statement, else None."""
        found = self._parse(_normal(text))
        if found is None:
            return None
        grant = self.grants.get(found[0])  # an ungranted slot is skipped, never redirected to another profile
        return found if grant and found[1] in grant.slots else None

    def question(self, text):
        """(profile, slots) when the user asks about their own saved preferences, else None."""
        text = _normal(text)
        if not text or self._parse(text):
            return None
        named = [a for a, pattern in self._alias_re.items() if pattern.search(text)]
        profiles = {self.aliases[a] for a in named}
        if len(profiles) > 1:
            return None  # two scopes in one question: do not guess
        profile = profiles.pop() if profiles else DEFAULT_PROFILE
        grant = self.grants.get(profile)
        if grant is None:
            return None
        for alias in named:
            text = self._alias_re[alias].sub(" ", text)
        if _ALL.search(text):
            return profile, grant.slots
        if not _ASK.search(text):
            return None
        slots = tuple(s for s in grant.slots if _CUES[s].search(text))
        return (profile, slots) if slots else None


# -- operator policy -----------------------------------------------------------------------------

def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise PolicyError("duplicate key")
    return data


def parse_policy(data) -> Policy | None:
    if not isinstance(data, dict):
        raise PolicyError("policy must be an object")
    if data.get("enabled") is False:
        return None
    if data.get("enabled") is not True or set(data) != {"enabled", "owner_scope", "profiles"}:
        raise PolicyError("unexpected top-level settings")
    scope, profiles = data["owner_scope"], data["profiles"]
    if not isinstance(scope, str) or not re.fullmatch("[0-9a-f]{64}", scope):
        raise PolicyError("invalid owner scope")
    if not isinstance(profiles, dict) or not 1 <= len(profiles) <= 16:
        raise PolicyError("invalid profile allowlist")
    grants, stores, seen = {}, set(), set()
    for name, entry in profiles.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
            raise PolicyError("invalid profile name")
        if not isinstance(entry, dict) or not {"store", "slots"} <= set(entry) <= {"store", "slots", "aliases"}:
            raise PolicyError("invalid profile entry")
        store, slots, aliases = entry["store"], entry["slots"], entry.get("aliases", [])
        if (not isinstance(store, str) or not os.path.isabs(store) or os.path.normpath(store) != store
                or store.casefold() in stores):
            raise PolicyError("invalid or shared store path")
        if (not isinstance(slots, list) or not slots or any(not isinstance(s, str) or s not in SLOTS for s in slots)
                or len(set(slots)) != len(slots)):
            raise PolicyError("invalid slot allowlist")
        if not isinstance(aliases, list) or len(aliases) > 8 or bool(aliases) == (name == DEFAULT_PROFILE):
            raise PolicyError("only specialist profiles take aliases, and each needs one")
        for alias in aliases:
            if (not isinstance(alias, str) or not re.fullmatch("[a-z0-9]+(?: [a-z0-9]+){0,4}", alias)
                    or not 3 <= len(alias) <= 40 or alias in seen):
                raise PolicyError("invalid or repeated alias")
            seen.add(alias)
        stores.add(store.casefold())
        grants[name] = Grant(store, tuple(slots), tuple(aliases))
    return Policy(scope, grants)


def load_policy(path, app_dir) -> Policy | None:
    """The operator's private local file. None means off; anything unproven raises PolicyError."""
    if path is None:
        return None
    path = Path(path)
    if not path.is_absolute() or path.resolve().is_relative_to(Path(app_dir).resolve()):
        raise PolicyError("policy must be an absolute path outside the checkout")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PolicyError("policy must be your own regular file with mode 0600")
            raw = fh.read(MAX_POLICY_BYTES + 1)
        if len(raw) > MAX_POLICY_BYTES:
            raise PolicyError("policy too large")
        return parse_policy(json.loads(raw, object_pairs_hook=_unique))
    except PolicyError:
        raise
    except (OSError, ValueError, RecursionError):
        raise PolicyError("policy missing or unreadable") from None


# -- background service --------------------------------------------------------------------------

@dataclass(frozen=True)
class _Job:
    profile: str
    auth_ok: object
    slot: str | None = None  # None: refresh the read cache only
    value: str | None = None


class QuickMemory:
    """One job at a time, a short queue, no retries. Callers never wait: a full queue drops the new job."""

    def __init__(self, policy: Policy, call, scope):
        self.policy, self._call, self._scope = policy, call, scope
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self._facts: dict = {}  # profile -> {slot: value}, only as verified by the store worker
        self._pending: Counter = Counter()  # (profile, slot) being changed: its old value must not be recalled
        self._refreshing: set = set()
        self._failed: set = set()
        self._task: asyncio.Task | None = None

    def bind(self, auth_ok) -> "Listener":
        """Start a Quick call's view of memory and refresh the cache in the background."""
        for profile in self.policy.grants:
            if profile not in self._refreshing and self._put(_Job(profile, auth_ok)):
                self._refreshing.add(profile)
        return Listener(self, auth_ok)

    def status(self) -> str:
        return "unavailable" if self._failed else "on"

    def _authorized(self, auth_ok) -> bool:
        """The call's sign-in is still valid AND this is still the enrolled owner the operator approved."""
        try:
            return bool(auth_ok()) and hmac.compare_digest(self._scope(), self.policy.owner_scope)
        except Exception:
            return False

    def _put(self, job: _Job) -> bool:
        try:
            self.queue.put_nowait(job)
        except asyncio.QueueFull:
            log.info("quick memory queue full; job dropped")
            return False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        return True

    def recall(self, text, auth_ok) -> list:
        found = self.policy.question(text)
        if found is None or not self._authorized(auth_ok):
            return []
        profile, slots = found
        facts = self._facts.get(profile, {})
        return ["%s: %s" % (SLOTS[s][0], facts[s]) for s in slots if s in facts and not self._pending[(profile, s)]]

    def learn(self, text, auth_ok) -> None:
        found = self.policy.statement(text)
        if found is None or not self._authorized(auth_ok):
            return
        profile, slot, value = found
        self._facts.get(profile, {}).pop(slot, None)  # superseded by what the user just said, stored or not
        if self._put(_Job(profile, auth_ok, slot, value)):
            self._pending[(profile, slot)] += 1

    async def _run(self) -> None:
        while not self.queue.empty():
            job = self.queue.get_nowait()
            try:
                await self._one(job)
            finally:
                self._settle(job)

    def _settle(self, job: _Job) -> None:
        if job.slot is None:
            self._refreshing.discard(job.profile)
        else:
            self._pending[(job.profile, job.slot)] -= 1

    async def _one(self, job: _Job) -> None:
        if not self._authorized(job.auth_ok):  # signed out, expired or re-enrolled while the job waited
            self._facts.clear()
            return
        grant = self.policy.grants[job.profile]
        request = {"op": "read", "store": grant.store, "slots": list(grant.slots)}
        if job.slot is not None:
            request.update(op="learn", slot=job.slot, value=job.value)
        try:
            async with asyncio.timeout(JOB_SECONDS):
                facts = self._verified(await self._call(job.profile, request), grant)
            if job.slot is not None and facts.get(job.slot) != job.value:
                raise ValueError("unverified write")
        except Exception as exc:
            self._facts.pop(job.profile, None)
            self._failed.add(job.profile)
            log.warning("quick memory unavailable: %s", type(exc).__name__)  # never the profile, path or value
            return
        self._facts[job.profile] = facts
        self._failed.discard(job.profile)

    @staticmethod
    def _verified(result, grant: Grant) -> dict:
        if not isinstance(result, dict) or result.get("status") not in ("ok", "known", "saved", "changed"):
            raise ValueError("refused")
        facts = result.get("facts")
        if not isinstance(facts, dict) or any(s not in grant.slots or v not in SLOTS[s][1] for s, v in facts.items()):
            raise ValueError("unexpected facts")
        return dict(facts)

    def drop_waiting(self) -> None:
        while not self.queue.empty():
            self._settle(self.queue.get_nowait())

    async def idle(self) -> None:
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def close(self) -> None:
        self.drop_waiting()
        if self._task is not None:
            self._task.cancel()
        await self.idle()
        self._facts.clear()


class Listener:
    """What one Quick conversation may do: read the cache, or offer one completed confirmed user turn."""

    def __init__(self, memory: QuickMemory, auth_ok):
        self._memory, self._auth_ok = memory, auth_ok

    def recall(self, text) -> list:
        return self._memory.recall(text, self._auth_ok)

    def learn(self, text) -> None:
        self._memory.learn(text, self._auth_ok)
