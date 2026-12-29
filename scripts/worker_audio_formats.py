"""Save one second of tone in every format ACE-Step can write, inside the worker image, on CPU.

The worker image CI runs this with ACE-Step's own venv Python. It uses ACE-Step's own AudioSaver, the code that
writes each finished song. On 29 Dec a 120 s MP3 song ran its full GPU work and then failed at this save step
("saving the audio failed"), while WAV songs saved fine, so the save step needs its own check: no GPU, models or
RunPod are needed to exercise it.

It prints, for each format, whether the save worked and the error if not, and the raw torchaudio.save result. The
WAV and FLAC paths quietly fall back to soundfile when torchaudio.save fails, so that result shows a failure the
fallback would hide. It exits non-zero if any format the platform accepts fails.
"""

import math
import sys
import tempfile
import traceback
from pathlib import Path

import torch
import torchaudio
from acestep.audio_utils import AudioSaver

RATE = 48000
FORMATS = ("wav", "flac", "mp3", "opus", "aac")


def tone() -> torch.Tensor:
    t = torch.arange(RATE) / RATE
    wave = 0.3 * torch.sin(2 * math.pi * 440.0 * t)
    return torch.stack([wave, wave])  # [channels, samples]


def main() -> int:
    print(f"torch {torch.__version__}, torchaudio {torchaudio.__version__}")
    audio = tone()
    failed = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            torchaudio.save(str(Path(tmp) / "raw.wav"), audio, RATE, channels_first=True, backend="soundfile")
            print("torchaudio.save(wav, backend=soundfile): ok")
        except Exception as exc:  # informational: AudioSaver's wav/flac fallback hides this
            print(f"torchaudio.save(wav, backend=soundfile): FAILED: {type(exc).__name__}: {exc}")
        saver = AudioSaver()
        for fmt in FORMATS:
            target = Path(tmp) / f"tone.{fmt}"
            try:
                path = Path(saver.save_audio(audio, target, sample_rate=RATE, format=fmt))
                size = path.stat().st_size if path.exists() else 0
                if size == 0:
                    raise RuntimeError(f"no file written at {path}")
                print(f"{fmt}: ok ({size} bytes)")
            except Exception as exc:
                failed.append(fmt)
                print(f"{fmt}: FAILED: {type(exc).__name__}: {exc}")
                traceback.print_exc(limit=3)
    if failed:
        print(f"Formats that fail to save: {', '.join(failed)}")
        return 1
    print("Every format saves.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
