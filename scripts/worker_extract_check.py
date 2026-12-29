"""Check, inside the worker image, that stems and MIDI really run (worker-image CI; CPU, a few seconds of audio).

Run with the worker's system Python, with ``scripts/`` mounted at ``/checks``:

    docker run --rm -v "$PWD/scripts:/checks:ro" --entrypoint python <image> /checks/worker_extract_check.py

It writes a short stereo song (a bass line, a melody and drum clicks) at 44.1 kHz, then runs ``/app/extract.py``:
stems must give four 48 kHz 24-bit WAVs of one length, and MIDI (from those stems, and from the song alone) must give
MIDI files that open. Exits non-zero with the reason on any failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import mido
import numpy as np
import soundfile as sf

EXTRACT = "/app/extract.py"
RATE = 44100
SECONDS = 6.0


def tone(freq: float, start: float, length: float, t: np.ndarray, level: float) -> np.ndarray:
    on = (t >= start) & (t < start + length)
    return level * np.sin(2 * np.pi * freq * t) * on


def write_song(path: Path) -> None:
    t = np.arange(int(RATE * SECONDS)) / RATE
    song = np.zeros_like(t)
    for i, freq in enumerate([55.0, 55.0, 73.4, 65.4] * 3):  # bass, half a second each
        song += tone(freq, i * 0.5, 0.45, t, 0.3)
    for i, freq in enumerate([440.0, 494.0, 523.0, 587.0, 659.0, 587.0] * 2):  # melody
        song += tone(freq, i * 0.5, 0.4, t, 0.2)
    for beat in np.arange(0, SECONDS, 0.5):  # drum clicks
        start = int(beat * RATE)
        song[start : start + 400] += np.random.default_rng(int(beat * 10)).uniform(-0.5, 0.5, 400)
    stereo = np.stack([song, song * 0.9], axis=1)
    sf.write(str(path), np.clip(stereo, -1, 1), RATE, subtype="PCM_16")


def run(*args: str) -> dict[str, str]:
    done = subprocess.run([sys.executable, EXTRACT, *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        sys.exit(f"extract.py {args[0]} failed:\n{done.stderr}")
    return json.loads(done.stdout.strip().splitlines()[-1])["files"]


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        song = root / "song.wav"
        write_song(song)

        stems = run("stems", "--source", str(song), "--out", str(root / "stems"))
        if sorted(stems) != ["bass", "drums", "other", "vocals"]:
            sys.exit(f"stems gave {sorted(stems)}")
        lengths = set()
        for label, path in stems.items():
            info = sf.info(path)
            if info.samplerate != 48000 or info.subtype != "PCM_24" or info.channels != 2:
                sys.exit(f"stem {label}: {info.samplerate} Hz, {info.subtype}, {info.channels} channels")
            lengths.add(info.frames)
        if lengths != {int(SECONDS * 48000)}:
            sys.exit(f"stem lengths {sorted(lengths)}, expected {int(SECONDS * 48000)}")
        print(f"stems ok: {sorted(stems)}")

        for name, extra in (("from stems", ["--stems-dir", str(root / "stems")]), ("from the song", [])):
            out = root / f"midi-{len(extra)}"
            midi = run("midi", "--source", str(song), "--out", str(out), "--bpm", "120", *extra)
            if not midi:
                sys.exit(f"midi {name} gave no files")
            for label, path in midi.items():
                mido.MidiFile(path)
            leftovers = sorted(p.name for p in out.iterdir() if p.suffix != ".mid")
            if leftovers:
                sys.exit(f"midi {name} left other files: {leftovers}")
            print(f"midi {name} ok: {sorted(midi)}")


if __name__ == "__main__":
    main()
