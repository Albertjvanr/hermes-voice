"""Stream a single continuous MP3 decoder into independently playable mono WAV buffers."""
import asyncio
import contextlib
import shutil
from .backend import pcm16_to_wav


async def decode(source, executable=None):
    """Keep a small lookahead so only the last packet marks a sentence heard."""
    ffmpeg=executable or shutil.which('ffmpeg') or 'ffmpeg'
    opening=asyncio.create_task(asyncio.create_subprocess_exec(
        ffmpeg,'-nostdin','-hide_banner','-loglevel','error','-probesize','128','-analyzeduration','0',
        '-f','mp3','-i','pipe:0','-ac','1','-ar','24000','-f','s16le','-flush_packets','1','pipe:1',
        stdin=-1,stdout=-1,stderr=asyncio.subprocess.DEVNULL))
    try:
        p=await asyncio.shield(opening)
    except asyncio.CancelledError:
        p=await opening
        if p.returncode is None: p.kill()
        await p.wait()
        raise

    async def feed():
        try:
            async for block in source:
                p.stdin.write(block)
                await p.stdin.drain()
        finally:
            p.stdin.close()
    writing=asyncio.create_task(feed())
    buf=bytearray()
    target=28800   # 600 ms to start; larger follow-up buffers reduce boundaries
    try:
        while block:=await p.stdout.read(16384):
            buf.extend(block)
            if len(buf)>=target+2400:
                yield pcm16_to_wav(bytes(buf[:target]),24000),False
                del buf[:target]
                target=57600
        await writing
        if await p.wait()!=0 or not buf or len(buf)%2:
            raise ValueError('decoder failed')
        yield pcm16_to_wav(bytes(buf),24000),True
    finally:
        writing.cancel()
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError): p.kill()
        await asyncio.gather(writing,return_exceptions=True)
        # Drain the transport even when the consumer stopped with a full stdout buffer.
        await p.stdout.read()
        await p.wait()


async def parts(tts,text):
    # Fallback uses the very same upstream request if no audio has been released.
    buffered=bytearray()
    delivered=False
    upstream=tts.blocks(text)
    upstream_failed=False
    async def copy():
        nonlocal upstream_failed
        try:
            async for data in upstream:
                if not delivered: buffered.extend(data)
                yield data
        except Exception:
            upstream_failed=True
            raise
    async with contextlib.aclosing(upstream):
        try:
            async with contextlib.aclosing(decode(copy())) as decoded:
                async for audio,final in decoded:
                    delivered=True
                    buffered.clear()
                    yield audio,final,'wav'
        except Exception:
            if delivered or upstream_failed: raise  # never replay a prefix or accept incomplete upstream data
            async for data in upstream: buffered.extend(data)
            if not buffered: raise
            yield bytes(buffered),True,'mp3'
