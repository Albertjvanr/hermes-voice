"""English-only local drafts. Separate preview interpreter, private stdin/out, no audio files."""
import json
from pathlib import Path
import struct
import sys


def main():
    import numpy as np
    import torch
    import whisper

    torch.set_num_threads(4)
    # An explicit local filename prevents automatic model downloads.
    weights = Path.home() / '.cache' / 'whisper' / 'tiny.pt'
    if not weights.is_file():
        raise FileNotFoundError('missing preview weights')
    model = whisper.load_model(str(weights), device='cpu')
    print('ready', flush=True)
    stream = sys.stdin.buffer
    while header := stream.read(4):
        size, = struct.unpack('!I', header)
        if not 0 < size <= 8 * 32000 or size % 2:
            return
        audio = np.frombuffer(stream.read(size), dtype='<i2').astype(np.float32) / 32768
        if len(audio) * 2 != size:
            return
        text = ''
        if np.max(np.abs(audio)) > 0.003:
            result = model.transcribe(audio, language='en', task='transcribe', temperature=0.0,
                                      fp16=False, without_timestamps=True, condition_on_previous_text=False,
                                      sample_len=64)
            text = result['text'].strip()
            del result
        print(json.dumps(text[:1024]), flush=True)
        del audio, text


if __name__ == '__main__':
    main()
