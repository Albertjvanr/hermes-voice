"""One shared, stateless local decoder. Drop busy frames rather than delaying real turns."""
import asyncio
import json
import logging
import os
from pathlib import Path
import struct
import time

log = logging.getLogger('voice_hermes.preview')
PYTHON = os.environ.get('VOICE_HERMES_PREVIEW_PYTHON','')
WINDOW = 8 * 32000
STEP = 16000  # 500 ms of mono 16 kHz signed 16-bit PCM


class LocalPreview:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.proc = None
        self.lock = asyncio.Lock()
        self.retry_at = 0

    async def _stop(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()

    async def _start(self):
        if self.proc and self.proc.returncode is None:
            return
        self.proc = await asyncio.create_subprocess_exec(
            PYTHON, '-I', '-u', str(Path(__file__).with_name('preview_worker.py')),
            env={k: os.environ[k] for k in ('HOME', 'PATH', 'TMPDIR', 'LANG') if k in os.environ},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=16384)
        if await asyncio.wait_for(self.proc.stdout.readline(), 15) != b'ready\n':
            raise RuntimeError('decoder not ready')
        log.info('English preview ready (local)')

    async def _exchange(self, pcm):
        self.proc.stdin.write(struct.pack('!I', len(pcm)) + pcm)
        await self.proc.stdin.drain()
        return json.loads(await self.proc.stdout.readline())

    async def transcribe(self, pcm):
        if not self.enabled or self.lock.locked() or time.monotonic() < self.retry_at:
            return ''
        async with self.lock:
            try:
                await self._start()
                if not pcm:
                    return ''  # warm-up
                return await asyncio.wait_for(self._exchange(pcm[-WINDOW:]), 2)
            except asyncio.CancelledError:
                # Never let an unread reply become another caller's draft.
                await self._stop()
                raise
            except Exception as exc:
                self.retry_at = time.monotonic() + 15
                log.warning('Local preview unavailable (%s); final STT unchanged', type(exc).__name__)
                await self._stop()
                return ''

    async def lifecycle(self, app):
        warm = asyncio.create_task(self.transcribe(b'')) if self.enabled else None
        try:
            yield
        finally:
            self.enabled = False
            if warm:
                warm.cancel()
                await asyncio.gather(warm, return_exceptions=True)
            async with self.lock:
                await self._stop()
