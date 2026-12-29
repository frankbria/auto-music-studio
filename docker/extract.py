"""Stem separation and MIDI transcription on the RunPod worker.

``handler.py`` runs this as a separate program, with its own Python: the image installs demucs, basic-pitch,
onnxruntime and soundfile into it, on the base image's torch. Running it apart returns the GPU memory when each job
ends, and the handler never starts the ACE-Step server for it, so a stems or MIDI job doesn't load the song models.

    python extract.py stems --source song.wav --out DIR
    python extract.py midi  --source song.wav --out DIR [--stems-dir DIR] [--bpm 120]

``stems`` writes ``drums.wav``, ``bass.wav``, ``other.wav`` and ``vocals.wav`` to ``--out``: 48 kHz, 24-bit,
stereo, all the same length, starting where the song starts (what a DAW expects).

``midi`` writes ``melody.mid``, ``chords.mid``, ``bass.mid`` and ``drums.mid``, all four even when a part has no
notes (an instrumental has no melody), and fails only when the song has no notes at all. It transcribes the separated parts, not the full mix: the melody from the vocals, the chords from the other
instruments, the bass from the bass, and the drum hits from the drums. Stems already made for the song can be passed
with ``--stems-dir``; otherwise it separates first into a temporary folder and keeps none of those stems.

Prints one JSON line on success: ``{"files": {"<label>": "<path>", ...}}``. Exits non-zero with the reason on stderr
on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

STEM_LABELS = ("drums", "bass", "other", "vocals")
MIDI_LABELS = ("melody", "chords", "drums", "bass")
OUTPUT_SAMPLE_RATE = 48000
DEMUCS_MODEL = "htdemucs"

# Which stem each MIDI part is transcribed from.
MIDI_SOURCE_STEM = {"melody": "vocals", "chords": "other", "bass": "bass"}

# MIDI channels (0-indexed): drums on channel 10, as General MIDI expects.
MIDI_CHANNELS = {"melody": 0, "chords": 1, "bass": 2, "drums": 9}
TICKS_PER_BEAT = 480
KICK, SNARE = 36, 38


class ExtractError(Exception):
    """A failure to report to the platform."""


# --- stems -------------------------------------------------------------------------------------------------------


def read_audio(path: Path):
    """Read an audio file as a float32 ``[channels, samples]`` tensor and its sample rate."""
    import soundfile as sf
    import torch

    try:
        data, rate = sf.read(str(path), dtype="float32", always_2d=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is the same failure to the user
        raise ExtractError(f"Couldn't read the source audio: {exc}") from exc
    if data.shape[0] == 0:
        raise ExtractError("The source audio has no samples")
    return torch.from_numpy(data.T.copy()), int(rate)


def resample(wav, rate_from: int, rate_to: int):
    if rate_from == rate_to:
        return wav
    import julius

    return julius.resample_frac(wav, rate_from, rate_to)


def to_stereo(wav):
    if wav.shape[0] == 1:
        return wav.repeat(2, 1)
    return wav[:2]


def write_wav(path: Path, wav, rate: int) -> None:
    import soundfile as sf

    sf.write(str(path), wav.clamp(-1.0, 1.0).T.cpu().numpy(), rate, subtype="PCM_24")


def load_model():
    from demucs.pretrained import get_model

    model = get_model(DEMUCS_MODEL)
    model.eval()
    return model


def separate(source: Path, out_dir: Path) -> dict[str, Path]:
    """Split ``source`` into four stems in ``out_dir``; return label -> path."""
    import torch
    from demucs.apply import apply_model

    wav, rate = read_audio(source)
    wav = to_stereo(wav)
    target_len = round(wav.shape[1] * OUTPUT_SAMPLE_RATE / rate)

    model = load_model()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    mix = resample(wav, rate, model.samplerate)
    ref = mix.mean(0)
    mean, std = ref.mean(), ref.std()
    if std < 1e-8:
        std = torch.tensor(1.0)
    normalised = ((mix - mean) / std)[None]
    with torch.no_grad():
        try:
            sources = apply_model(model, normalised, device=device, split=True, overlap=0.25, progress=False)
        except torch.cuda.OutOfMemoryError:
            # A warm worker can still hold the song models on the GPU: finish on the CPU (slower) rather than fail.
            print("GPU out of memory for separation; continuing on the CPU", file=sys.stderr)
            torch.cuda.empty_cache()
            sources = apply_model(model, normalised, device="cpu", split=True, overlap=0.25, progress=False)
    sources = sources[0].cpu() * std + mean

    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for index, label in enumerate(model.sources):
        if label not in STEM_LABELS:
            continue
        stem = fit_length(resample(sources[index].cpu(), model.samplerate, OUTPUT_SAMPLE_RATE), target_len)
        path = out_dir / f"{label}.wav"
        write_wav(path, stem, OUTPUT_SAMPLE_RATE)
        paths[label] = path
    missing = [label for label in STEM_LABELS if label not in paths]
    if missing:
        raise ExtractError(f"Separation didn't produce: {', '.join(missing)}")
    return paths


def fit_length(wav, length: int):
    """Trim or zero-pad to exactly ``length`` samples, so every stem lines up with the others."""
    import torch.nn.functional as F

    if wav.shape[-1] >= length:
        return wav[..., :length]
    return F.pad(wav, (0, length - wav.shape[-1]))


# --- MIDI --------------------------------------------------------------------------------------------------------


def transcribe(path: Path) -> list[tuple[float, float, int, int]]:
    """Pitched notes in ``path`` as (start s, end s, pitch, velocity), by basic-pitch (its ONNX model).

    basic-pitch gives each note's amplitude from 0 to 1, and scales it by 127 for its own MIDI files; so does this.
    """
    from basic_pitch.inference import predict

    _output, _midi, events = predict(str(path))
    return [(float(e[0]), float(e[1]), int(round(e[2])), int(round(float(e[3]) * 127))) for e in events]


def drum_hits(path: Path) -> list[tuple[float, float, int, int]]:
    """Drum hits in the drum stem, as alternating kick and snare notes."""
    import librosa

    y, sr = librosa.load(str(path), sr=22050, mono=True)
    onsets = librosa.onset.onset_detect(y=y, sr=sr, backtrack=True, units="time")
    return [(float(t), float(t) + 0.1, KICK if i % 2 == 0 else SNARE, 100) for i, t in enumerate(onsets)]


def midi_notes(stems: dict[str, Path]) -> dict[str, list[tuple[float, float, int, int]]]:
    notes = {label: transcribe(stems[stem]) for label, stem in MIDI_SOURCE_STEM.items()}
    notes["drums"] = drum_hits(stems["drums"])
    return notes


def write_midi(path: Path, label: str, notes: list[tuple[float, float, int, int]], bpm: float) -> None:
    """A type-1 MIDI file: a tempo track (tempo, 4/4, name) and one track of notes on the part's channel."""
    import mido

    mid = mido.MidiFile(type=1, ticks_per_beat=TICKS_PER_BEAT)
    tempo = mido.MidiTrack(
        [
            mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(bpm), time=0),
            mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0),
            mido.MetaMessage("track_name", name=label, time=0),
            mido.MetaMessage("end_of_track", time=0),
        ]
    )
    channel = MIDI_CHANNELS[label]
    events = []
    for start, end, pitch, velocity in notes:
        pitch = max(0, min(127, pitch))
        velocity = max(1, min(127, velocity))
        events.append(
            (seconds_to_ticks(start, bpm), 1, mido.Message("note_on", channel=channel, note=pitch, velocity=velocity))
        )
        events.append(
            (
                max(seconds_to_ticks(end, bpm), seconds_to_ticks(start, bpm) + 1),
                0,
                mido.Message("note_off", channel=channel, note=pitch, velocity=0),
            )
        )
    # At the same tick, note-offs go before note-ons, so a repeated note isn't cut short.
    events.sort(key=lambda e: (e[0], e[1]))
    track = mido.MidiTrack()
    previous = 0
    for tick, _order, message in events:
        message.time = tick - previous
        track.append(message)
        previous = tick
    track.append(mido.MetaMessage("end_of_track", time=0))
    mid.tracks.extend([tempo, track])
    mid.save(str(path))


def seconds_to_ticks(seconds: float, bpm: float) -> int:
    return int(round(seconds * TICKS_PER_BEAT * bpm / 60.0))


def extract_midi(source: Path, out_dir: Path, bpm: float, stems_dir: Path | None) -> dict[str, Path]:
    with tempfile.TemporaryDirectory(prefix="midi-stems-") as scratch:
        if stems_dir is not None:
            stems = {label: stems_dir / f"{label}.wav" for label in STEM_LABELS}
            missing = [label for label, path in stems.items() if not path.is_file()]
            if missing:
                raise ExtractError(f"Stems missing for MIDI: {', '.join(missing)}")
        else:
            # Separated only to transcribe from: written to a temporary folder and never returned.
            stems = separate(source, Path(scratch))
        notes = midi_notes(stems)
    if not any(notes.get(label) for label in MIDI_LABELS):
        raise ExtractError("No notes were found in the song")
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for label in MIDI_LABELS:
        # Every part gets its file, an empty part too (tempo and time signature, no notes): an instrumental has no
        # melody, and the DAW pack and the clip's MIDI set expect all four.
        path = out_dir / f"{label}.mid"
        write_midi(path, label, notes.get(label) or [], bpm)
        paths[label] = path
    return paths


# --- command line ------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("task", choices=("stems", "midi"))
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--stems-dir", type=Path)
    parser.add_argument("--bpm", type=float, default=120.0)
    args = parser.parse_args(argv)

    try:
        if not args.source.is_file():
            raise ExtractError("The source audio is missing")
        if args.task == "stems":
            files = separate(args.source, args.out)
        else:
            if not 20.0 <= args.bpm <= 400.0:
                raise ExtractError(f"Tempo out of range: {args.bpm}")
            files = extract_midi(args.source, args.out, args.bpm, args.stems_dir)
    except ExtractError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps({"files": {label: os.fspath(path) for label, path in files.items()}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
