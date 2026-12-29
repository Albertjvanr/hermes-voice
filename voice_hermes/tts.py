"""Server-side speech synthesis (Edge, en-US-JennyNeural by default) and spoken-text preparation."""
from __future__ import annotations

import re

_HIDDEN = re.compile(r"(```|~~~).*?(?:\1|\Z)|<(script|style)\b[^>]*>.*?(?:</\2\s*>|\Z)", re.I | re.S)
_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\((?:[^()\n]|\([^()\n]*\))*\)")
_URL = re.compile(r"(?:\b(?:[a-z][a-z0-9+.-]{0,20}://|www\.|(?:javascript|mailto|data):(?=\S))"
                  r"|(?<![\w.-])(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}/)\S*", re.I)
_TAG = re.compile(r"</?[a-zA-Z][^<>\n]*>")
_LIST = re.compile(r"^[ \t]*(?:>[ \t]*)?(?:#{1,6}[ \t]+)?(?:[-+*•–—]|\d{1,3}[.)])[ \t]+", re.M)
_MD = re.compile(r"^>+[ \t]*|[*_`#|~\[\]•]+", re.M)
_SEPARATOR = re.compile(r"[-—–=─═]{2,}|(?<!\S)[—–](?!\S)|^[ \t]*-[ \t]*$", re.M)
_BOUNDARY = re.compile(r"```|~~~|<(?P<open>script|style)\b[^<>]*>|</(?P<close>script|style)\s*>"
                       r"|(?<=[.!?])[ \t]+|[\r\n]+", re.I)
_NUMBER_PREFIX = re.compile(r"\s*(?:#{1,6}\s+)?\d{1,3}\.")


def speakable(text: str) -> str:
    """Make a speech copy only. Keep link names, not destinations or HTML."""
    text = _HIDDEN.sub(' ', text)
    text = _LINK.sub(r'\1', text)
    text = _TAG.sub(' ', text)
    text = _URL.sub(' ', text)
    text = _LIST.sub('', text)
    text = _SEPARATOR.sub(' ', text)
    text = _MD.sub('', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text if re.search(r'\w', text) else ''


class SentenceChunker:
    """Accumulates streamed deltas and yields whole sentences as soon as they are complete."""

    def __init__(self, min_chars: int = 24):
        self.buf, self.min_chars = "", min_chars
        self.pending = ""
        self.fence = None

    def _collect(self, fragment):
        # Clean before combining short lines: otherwise a bullet becomes mid-sentence punctuation.
        clean = speakable(fragment)
        if not clean:
            return
        if self.pending:
            self.pending += ' ' if self.pending.endswith(('.', '?', '!', ':', ',')) else '. '
        self.pending += clean

    def feed(self, delta: str, *, short_first: bool = False) -> list:
        self.buf += delta
        out = []
        start = 0
        for match in _BOUNDARY.finditer(self.buf):
            marker = (match['close'] or match.group()).lower()
            if self.fence:
                if marker == self.fence:
                    self.fence = None
            else:
                part = self.buf[start:match.start()]
                if match['open']:
                    self.fence = match['open'].lower()
                elif marker in ('```', '~~~'):
                    self.fence = marker
                elif marker[0] in ' \t' and (_NUMBER_PREFIX.fullmatch(part) or part.rfind('[') > part.rfind(']')):
                    continue  # don't split a numbered prefix or a link label like [Dr. Gray]
                self._collect(part)
                # Don't wait for a second sentence to speak a short Quick answer.
                # Keep headings, list prefixes and subsequent chunks grouped.
                opening = short_first and not out and self.pending.endswith(('.', '?', '!'))
                if self.pending and (opening or len(self.pending) >= self.min_chars):
                    out.append(self.pending)
                    self.pending = ''
            start = match.end()
        self.buf = self.buf[start:]
        return out

    def flush(self) -> list:
        if not self.fence:
            self._collect(self.buf)
        rest, self.pending, self.buf, self.fence = self.pending, '', '', None
        return [rest] if rest else []


class EdgeTts:
    def __init__(self, voice: str = "en-US-JennyNeural"):
        self.voice = voice

    async def blocks(self, text):
        import edge_tts
        async for chunk in edge_tts.Communicate(text,voice=self.voice).stream():
            if chunk.get('type')=='audio' and chunk['data']:
                yield chunk['data']

    async def synth(self, text: str) -> bytes:
        import edge_tts  # present in the Hermes venv

        out = bytearray()
        async for chunk in edge_tts.Communicate(text, voice=self.voice).stream():
            if chunk.get("type") == "audio":
                out += chunk["data"]
        if not out:
            raise RuntimeError("TTS produced no audio")
        return bytes(out)
