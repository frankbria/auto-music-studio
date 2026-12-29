"""The worker's stems and MIDI program (``docker/extract.py``), with demucs and basic-pitch replaced by stand-ins.

The real models run only inside the worker image (worker-image CI, ``scripts/worker_extract_check.py``). These tests
cover what the program does around them: which stem each MIDI part comes from, the MIDI files it writes, that stems
made only for MIDI are never returned, and its command line.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import mido
import pytest

_EXTRACT_PATH = Path(__file__).resolve().parent.parent / "docker" / "extract.py"
STEMS = ("drums", "bass", "other", "vocals")


@pytest.fixture
def extract():
    spec = importlib.util.spec_from_file_location("worker_extract", _EXTRACT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_stems(folder: Path) -> dict[str, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = {}
    for label in STEMS:
        paths[label] = folder / f"{label}.wav"
        paths[label].write_bytes(b"RIFF")
    return paths


@pytest.fixture
def fake_models(extract, monkeypatch):
    """basic-pitch gives each stem its own note; drum hits come from the drum stem."""
    pitch = {"vocals": 76, "other": 60, "bass": 40}
    transcribed: list[str] = []

    def transcribe(path):
        transcribed.append(Path(path).stem)
        return [(0.0, 0.5, pitch[Path(path).stem], 90)]

    def drum_hits(path):
        transcribed.append(Path(path).stem)
        return [(0.0, 0.1, 36, 100), (0.5, 0.6, 38, 100)]

    monkeypatch.setattr(extract, "transcribe", transcribe)
    monkeypatch.setattr(extract, "drum_hits", drum_hits)
    return transcribed


def notes_in(path: Path) -> list[tuple[int, int]]:
    """(channel, note) for each note-on in the file."""
    return [(m.channel, m.note) for track in mido.MidiFile(str(path)).tracks for m in track if m.type == "note_on"]


class TestMidiFromStems:
    def test_each_part_comes_from_its_stem(self, extract, fake_models, tmp_path):
        stems_dir = tmp_path / "stems"
        make_stems(stems_dir)
        files = extract.extract_midi(tmp_path / "song.wav", tmp_path / "out", 120.0, stems_dir)
        assert set(files) == {"melody", "chords", "bass", "drums"}
        assert notes_in(files["melody"]) == [(0, 76)]  # from the vocals
        assert notes_in(files["chords"]) == [(1, 60)]  # from the other instruments
        assert notes_in(files["bass"]) == [(2, 40)]
        assert notes_in(files["drums"]) == [(9, 36), (9, 38)]
        assert sorted(fake_models) == ["bass", "drums", "other", "vocals"]

    def test_missing_stems_are_refused(self, extract, fake_models, tmp_path):
        stems_dir = tmp_path / "stems"
        make_stems(stems_dir)
        (stems_dir / "vocals.wav").unlink()
        with pytest.raises(extract.ExtractError, match="Stems missing for MIDI: vocals"):
            extract.extract_midi(tmp_path / "song.wav", tmp_path / "out", 120.0, stems_dir)

    def test_without_stems_it_separates_and_keeps_none(self, extract, fake_models, monkeypatch, tmp_path):
        made_in: list[Path] = []

        def separate(source, out_dir):
            made_in.append(Path(out_dir))
            return make_stems(Path(out_dir))

        monkeypatch.setattr(extract, "separate", separate)
        out = tmp_path / "out"
        files = extract.extract_midi(tmp_path / "song.wav", out, 120.0, None)
        assert set(files) == {"melody", "chords", "bass", "drums"}
        assert sorted(p.name for p in out.iterdir()) == ["bass.mid", "chords.mid", "drums.mid", "melody.mid"]
        assert not made_in[0].exists()  # the separation folder is gone

    def test_a_part_with_no_notes_still_gets_its_file(self, extract, monkeypatch, tmp_path):
        # An instrumental: nothing in the vocals, so the melody file holds only the tempo track.
        stems_dir = tmp_path / "stems"
        make_stems(stems_dir)
        monkeypatch.setattr(
            extract, "transcribe", lambda path: [] if Path(path).stem == "vocals" else [(0.0, 1.0, 48, 80)]
        )
        monkeypatch.setattr(extract, "drum_hits", lambda path: [])
        files = extract.extract_midi(tmp_path / "song.wav", tmp_path / "out", 120.0, stems_dir)
        assert set(files) == {"melody", "chords", "bass", "drums"}
        assert notes_in(files["melody"]) == []
        assert notes_in(files["drums"]) == []
        tempo = {m.type for m in mido.MidiFile(str(files["melody"])).tracks[0]}
        assert {"set_tempo", "time_signature"} <= tempo

    def test_no_notes_at_all_fails(self, extract, monkeypatch, tmp_path):
        stems_dir = tmp_path / "stems"
        make_stems(stems_dir)
        monkeypatch.setattr(extract, "transcribe", lambda path: [])
        monkeypatch.setattr(extract, "drum_hits", lambda path: [])
        with pytest.raises(extract.ExtractError, match="No notes"):
            extract.extract_midi(tmp_path / "song.wav", tmp_path / "out", 120.0, stems_dir)


class TestWriteMidi:
    def test_tempo_time_signature_and_timing(self, extract, tmp_path):
        path = tmp_path / "bass.mid"
        extract.write_midi(path, "bass", [(1.0, 1.5, 40, 90)], 90.0)
        mid = mido.MidiFile(str(path))
        assert mid.type == 1 and mid.ticks_per_beat == 480
        meta = {m.type: m for m in mid.tracks[0]}
        assert mido.tempo2bpm(meta["set_tempo"].tempo) == pytest.approx(90.0)
        assert (meta["time_signature"].numerator, meta["time_signature"].denominator) == (4, 4)
        on, off = [m for m in mid.tracks[1] if m.type in ("note_on", "note_off")]
        assert on.time == 720  # 1 s at 90 bpm = 1.5 beats
        assert off.time == 360

    def test_a_repeated_note_is_not_cut_short(self, extract, tmp_path):
        path = tmp_path / "melody.mid"
        extract.write_midi(path, "melody", [(0.0, 0.5, 60, 90), (0.5, 1.0, 60, 90)], 120.0)
        kinds = [m.type for m in mido.MidiFile(str(path)).tracks[1] if m.type in ("note_on", "note_off")]
        assert kinds == ["note_on", "note_off", "note_on", "note_off"]

    def test_pitch_and_velocity_are_kept_in_range(self, extract, tmp_path):
        path = tmp_path / "chords.mid"
        extract.write_midi(path, "chords", [(0.0, 0.0, 200, 0)], 120.0)
        on = next(m for m in mido.MidiFile(str(path)).tracks[1] if m.type == "note_on")
        assert (on.note, on.velocity) == (127, 1)


class TestCommandLine:
    def test_stems_prints_the_files(self, extract, monkeypatch, tmp_path, capsys):
        source = tmp_path / "song.wav"
        source.write_bytes(b"RIFF")
        monkeypatch.setattr(extract, "separate", lambda src, out: make_stems(out))
        assert extract.main(["stems", "--source", str(source), "--out", str(tmp_path / "out")]) == 0
        files = json.loads(capsys.readouterr().out)["files"]
        assert files == {label: str(tmp_path / "out" / f"{label}.wav") for label in STEMS}

    def test_missing_source(self, extract, tmp_path, capsys):
        assert extract.main(["stems", "--source", str(tmp_path / "nope.wav"), "--out", str(tmp_path)]) == 1
        assert "The source audio is missing" in capsys.readouterr().err

    @pytest.mark.parametrize("bpm", ["0", "1000"])
    def test_tempo_out_of_range(self, extract, tmp_path, capsys, bpm):
        source = tmp_path / "song.wav"
        source.write_bytes(b"RIFF")
        assert extract.main(["midi", "--source", str(source), "--out", str(tmp_path), "--bpm", bpm]) == 1
        assert "Tempo out of range" in capsys.readouterr().err


class TestTranscribe:
    def test_amplitude_becomes_a_midi_velocity(self, extract, monkeypatch, tmp_path):
        import sys
        import types

        inference = types.ModuleType("basic_pitch.inference")
        inference.predict = lambda path: (None, None, [(0.0, 0.5, 60.0, 0.5, []), (0.5, 1.0, 64.0, 1.0, [])])
        monkeypatch.setitem(sys.modules, "basic_pitch", types.ModuleType("basic_pitch"))
        monkeypatch.setitem(sys.modules, "basic_pitch.inference", inference)
        assert extract.transcribe(tmp_path / "x.wav") == [(0.0, 0.5, 60, 64), (0.5, 1.0, 64, 127)]
