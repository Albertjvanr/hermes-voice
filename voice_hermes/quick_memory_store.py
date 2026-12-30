"""Holographic adapter for opt-in Quick memory. Runs only inside a worker bound to one profile home.

It uses the installed provider's own `fact_store` tool entry point (list / add / update) and never sets anything up.
Before the original store is opened for writing, all of this must be proven: the worker's home is this profile's home,
the provider and its scope, and that the configured database is exactly the operator-approved regular file, private to
this profile and not reachable through a link. Any doubt returns "refused". Reads use the caller's private snapshot.

Ownership: only records in CATEGORY carrying MARKER and matching our exact format are ever updated. An owned record is
updated in place with a higher version and its previous value; nothing is merged or deleted.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .quick_memory import DEFAULT_PROFILE, SLOTS
else:
    from quick_memory import DEFAULT_PROFILE, SLOTS

PROVIDER = "holographic"
PLUGIN_NAMES = ("hermes-memory-store", PROVIDER, "memory/" + PROVIDER)
CATEGORY = "voice_quick"
MARKER = "voice-quick-memory"
SESSION = "voice-quick-memory"
LIST_LIMIT = 100


class Refused(Exception):
    pass


@dataclass(frozen=True)
class Record:
    fact_id: int
    value: str
    version: int


def _require(condition) -> None:
    if not condition:
        raise Refused


def _default_loaders() -> dict:
    """Canonical library entry points, imported lazily: only the worker's interpreter has them."""
    def home():
        from hermes_constants import get_hermes_home
        return get_hermes_home()

    def profile_dir(name):
        from hermes_cli.profiles import get_profile_dir
        return get_profile_dir(name)

    def profile_names():
        from hermes_cli.profiles import list_profile_names
        return list_profile_names()

    def config():
        from hermes_cli.config import load_config_readonly
        return load_config_readonly()

    def provider(name):
        from plugins.memory import load_memory_provider
        return load_memory_provider(name, register_skills=False)
    return {"home": home, "profile_dir": profile_dir, "profile_names": profile_names, "config": config,
            "provider": provider}


# -- proofs --------------------------------------------------------------------------------------

def _prove_home(profile, ld) -> tuple:
    """(this profile's resolved home, every other profile's resolved home)."""
    names = set(ld["profile_names"]()) | {DEFAULT_PROFILE}
    _require(isinstance(profile, str) and profile in names)
    home = Path(ld["home"]()).resolve(strict=True)
    _require(Path(ld["profile_dir"](profile)).resolve() == home)
    others = [Path(ld["profile_dir"](name)).resolve() for name in names if name != profile]
    _require(home not in others)
    return home, others


def _prove_store(approved, configured, lexical_home: Path, home: Path, others) -> Path:
    text = str(configured).replace("${HERMES_HOME}", str(home)).replace("$HERMES_HOME", str(home))
    _require(not text.startswith("~") or text.startswith("~/"))  # never another account's home
    raw = Path(text).expanduser()
    _require(raw.is_absolute() and ".." not in raw.parts)
    base = next((b for b in (home, lexical_home) if raw.is_relative_to(b)), None)
    _require(base is not None and raw != base)
    path = home
    for part in raw.relative_to(base).parts:
        path = path / part
        _require(not path.is_symlink())
    _require(isinstance(approved, str) and approved == str(path))
    # The default home can contain the other profiles' homes, listed or not; their stores are still theirs.
    # Casefolded: the filesystem may ignore case.
    folded = Path(str(path).casefold())
    _require(folded.relative_to(str(home).casefold()).parts[0] != "profiles")
    _require(not any(other.is_relative_to(home) and folded.is_relative_to(str(other).casefold()) for other in others))
    _require(not any(Path(str(path) + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal")))
    _identity(path)
    return path


def _identity(path: Path) -> tuple:
    info = os.lstat(path)  # a missing store raises: it is never created here
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
             and not info.st_mode & 0o022)
    return info.st_dev, info.st_ino


def _section(parent, key) -> dict:
    """An optional configuration mapping. Anything else in its place is refused."""
    value = parent.get(key)
    _require(value is None or isinstance(value, dict))
    return value or {}


def _prove_provider(ld) -> tuple:
    cfg = ld["config"]()
    _require(isinstance(cfg, dict))
    memory = cfg.get("memory")
    _require(isinstance(memory, dict) and memory.get("provider") == PROVIDER)
    _require(memory.get("memory_enabled", True) is True)
    plugins, store = _section(cfg, "plugins"), _section(cfg, "store")
    plugin = _section(plugins, "hermes-memory-store")
    disabled = plugins.get("disabled", [])
    _require(isinstance(disabled, list) and not any(name in disabled for name in PLUGIN_NAMES))
    _require(plugin.get("enabled", True) is True)
    # Background work can never answer an approval: each setting must be absent or exactly False.
    _require(all(section.get("write_approval", False) is False for section in (memory, store, plugin)))
    _require(str(plugin.get("scope", "profile")).strip().lower() == "profile")
    prov = ld["provider"](PROVIDER)
    _require(type(prov).__name__ == "HolographicMemoryProvider" and getattr(prov, "name", None) == PROVIDER)
    _require(prov.is_available() is True)
    return type(prov), plugin


# -- provider access -----------------------------------------------------------------------------

@contextlib.contextmanager
def _opened(cls, plugin, path, home, wal_alias, context):
    inst = None
    try:
        with wal_alias():
            inst = cls(config={**plugin, "db_path": str(path), "scope": "profile", "auto_extract": False})
            inst.initialize(SESSION, hermes_home=str(home), agent_context=context, platform="voice-quick")
        actual = getattr(getattr(inst, "_store", None), "db_path", None)
        _require(actual is not None and os.path.realpath(str(actual)) == os.path.realpath(str(path)))
        yield inst
    finally:
        if inst is not None:
            with contextlib.suppress(Exception), wal_alias():
                inst.shutdown()


def _tool(inst, **args) -> dict:
    raw = inst.handle_tool_call("fact_store", args)
    result = json.loads(raw) if isinstance(raw, str) else raw
    _require(isinstance(result, dict) and not result.get("error"))
    return result


def _content(slot, value, version) -> str:
    return "Quick Call preference: %s is %s (version %d)" % (SLOTS[slot][0], value, version)


def _tags(slot, value, version, previous) -> str:
    return "%s,slot:%s,value:%s,version:%d,previous:%s" % (MARKER, slot, value, version, previous or "none")


def _parse(row):
    """(slot, Record) for our record, None for anyone else's. One of ours that was edited elsewhere is refused."""
    tags = row.get("tags")
    parts = [p.strip() for p in tags.split(",")] if isinstance(tags, str) else []
    if MARKER not in parts:
        return None
    fields = dict(p.split(":", 1) for p in parts if ":" in p)
    _require(len(parts) == 5 and set(fields) == {"slot", "value", "version", "previous"} and fields["slot"] in SLOTS)
    slot, value = fields["slot"], fields["value"]
    _require(value in SLOTS[slot][1] and fields["previous"] in (*SLOTS[slot][1], "none"))
    _require(re.fullmatch(r"[1-9]\d{0,5}", fields["version"]) and type(row.get("fact_id")) is int)
    record = Record(row["fact_id"], value, int(fields["version"]))
    _require(row.get("content") == _content(slot, value, record.version))
    return slot, record


def _owned(inst) -> dict:
    rows = _tool(inst, action="list", category=CATEGORY, min_trust=0.0, limit=LIST_LIMIT).get("facts")
    _require(isinstance(rows, list) and len(rows) < LIST_LIMIT)  # a truncated list cannot prove uniqueness
    owned: dict = {}
    for row in rows:
        _require(isinstance(row, dict) and row.get("category") == CATEGORY)
        found = _parse(row)
        if found is not None:
            _require(found[0] not in owned)
            owned[found[0]] = found[1]
    return owned


def _write(inst, slot, value) -> tuple:
    """Add or version exactly one owned record, then read it back."""
    before = _owned(inst)
    current = before.get(slot)
    if current is not None and current.value == value:
        return "known", before
    version = current.version + 1 if current else 1
    fields = {"content": _content(slot, value, version),
              "tags": _tags(slot, value, version, current.value if current else None)}
    if current is None:
        _tool(inst, action="add", category=CATEGORY, **fields)
    else:
        _tool(inst, action="update", fact_id=current.fact_id, **fields)
    after = _owned(inst)
    written = after.get(slot)
    _require(written is not None and (written.value, written.version) == (value, version))
    _require(current is None or written.fact_id == current.fact_id)
    _require({k: v for k, v in after.items() if k != slot} == {k: v for k, v in before.items() if k != slot})
    return ("changed" if current else "saved"), after


def _run(profile, request, snapshot, wal_alias, ld) -> dict:
    _require(isinstance(request, dict) and request.get("op") in ("read", "learn"))
    slots, slot, value = request.get("slots"), request.get("slot"), request.get("value")
    _require(isinstance(slots, list) and slots and all(isinstance(s, str) and s in SLOTS for s in slots))
    learning = request["op"] == "learn"
    if learning:
        _require(isinstance(slot, str) and slot in slots and value in SLOTS[slot][1])

    home, others = _prove_home(profile, ld)
    cls, plugin = _prove_provider(ld)
    path = _prove_store(request.get("store"), plugin.get("db_path") or "$HERMES_HOME/memory_store.db",
                        Path(ld["home"]()), home, others)
    identity = _identity(path)

    status = "ok"
    with snapshot(str(path)) as copy, _opened(cls, plugin, copy, home, wal_alias, "subagent") as inst:
        owned = _owned(inst)
    if learning:
        if slot in owned and owned[slot].value == value:
            status = "known"  # a repeat never opens the original for writing
        else:
            _require(_identity(path) == identity)
            with _opened(cls, plugin, path, home, wal_alias, "primary") as inst:
                _require(_identity(path) == identity)
                status, owned = _write(inst, slot, value)
    return {"status": status, "facts": {s: r.value for s, r in owned.items() if s in slots}}


def run(profile, request, *, snapshot, wal_alias, loaders=None) -> dict:
    """Never raises and never describes a failure: paths, configuration and provider errors stay in the worker."""
    try:
        return _run(profile, request, snapshot, wal_alias, {**_default_loaders(), **(loaders or {})})
    except Exception:
        return {"status": "refused"}
