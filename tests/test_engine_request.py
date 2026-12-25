"""Tests for translating the app's song fields into ACE-Step's /release_task fields."""

from __future__ import annotations

import pytest

from acemusic.engine_request import (
    DEFAULT_LM_TEMPERATURE,
    DEFAULT_SONG_SECONDS,
    INSTRUMENTAL_LYRICS,
    VOCAL_HINT,
    has_sung_words,
    lm_temperature,
    release_task_fields,
    vocal_hint_query,
)


class TestSungWords:
    @pytest.mark.parametrize(
        ("lyrics", "expected"),
        [
            ("[Verse]\nhello", True),
            ("just one line", True),
            ("[Intro]\n(humming)\n[Outro]", False),
            (INSTRUMENTAL_LYRICS, False),
            ("  \n ", False),
            ("", False),
            (None, False),
        ],
    )
    def test_has_sung_words(self, lyrics, expected):
        assert has_sung_words(lyrics) is expected

    @pytest.mark.parametrize(
        ("prompt", "expected"),
        [
            ("soft piano", f"soft piano. {VOCAL_HINT}"),
            ("soft piano.", f"soft piano. {VOCAL_HINT}"),
            ("  ", VOCAL_HINT),
            ("", VOCAL_HINT),
        ],
    )
    def test_vocal_hint_query(self, prompt, expected):
        assert vocal_hint_query(prompt) == expected


class TestStyle:
    def test_style_is_folded_into_the_prompt_and_dropped(self):
        out = release_task_fields({"prompt": "a rainy night", "style": "lofi, jazz", "lyrics": "la la"})
        assert out["prompt"] == "a rainy night, lofi, jazz"
        assert "style" not in out

    def test_style_alone_becomes_the_prompt(self):
        out = release_task_fields({"prompt": "", "style": "synthwave", "lyrics": "la"})
        assert out["prompt"] == "synthwave"

    def test_style_already_in_the_prompt_is_not_repeated(self):
        # The Advanced form already builds its prompt from the styles.
        out = release_task_fields({"prompt": "Synthwave, retro", "style": "synthwave, retro", "lyrics": "la"})
        assert out["prompt"] == "Synthwave, retro"


class TestInstrumentalAndLyrics:
    def test_instrumental_toggle_becomes_instrumental_lyrics(self):
        out = release_task_fields({"prompt": "piano", "instrumental": True})
        assert out["lyrics"] == INSTRUMENTAL_LYRICS
        assert "instrumental" not in out
        assert "write_lyrics" not in out
        assert "use_format" not in out

    def test_instrumental_toggle_wins_over_lyrics(self):
        out = release_task_fields({"prompt": "piano", "instrumental": True, "lyrics": "hello"})
        assert out["lyrics"] == INSTRUMENTAL_LYRICS

    @pytest.mark.parametrize("lyrics", [None, "", "   "])
    def test_vocals_without_lyrics_ask_for_lyrics_first(self, lyrics):
        payload = {"prompt": "a love song", "style": "pop", "instrumental": False}
        if lyrics is not None:
            payload["lyrics"] = lyrics
        out = release_task_fields(payload)
        assert out["write_lyrics"] is True
        assert out["prompt"] == "a love song, pop"
        assert "lyrics" not in out
        assert "use_format" not in out
        # Never ACE-Step's sample mode: it would choose the length itself.
        assert "sample_mode" not in out

    def test_real_lyrics_turn_on_format(self):
        out = release_task_fields({"prompt": "rock", "lyrics": "[Verse]\nhello"})
        assert out["use_format"] is True
        assert out["lyrics"] == "[Verse]\nhello"
        assert "write_lyrics" not in out

    @pytest.mark.parametrize(
        "extra",
        [{"task_type": "repaint"}, {"task_type": "cover"}, {"mode": "sound"}],
    )
    def test_edits_and_sounds_never_get_lyrics_written_or_format(self, extra):
        out = release_task_fields({"prompt": "x", **extra})
        assert "write_lyrics" not in out
        assert "use_format" not in out

    def test_song_mode_counts_as_a_song(self):
        assert release_task_fields({"prompt": "x", "mode": "song"})["write_lyrics"] is True


class TestLength:
    @pytest.mark.parametrize("payload", [{"prompt": "x"}, {"prompt": "x", "audio_duration": None}])
    def test_a_song_without_a_length_gets_the_default(self, payload):
        assert release_task_fields(payload)["audio_duration"] == DEFAULT_SONG_SECONDS == 120.0

    def test_a_songs_own_length_is_kept(self):
        assert release_task_fields({"prompt": "x", "audio_duration": 200})["audio_duration"] == 200

    @pytest.mark.parametrize("extra", [{"mode": "sound"}, {"task_type": "repaint"}])
    def test_sounds_and_edits_get_no_default_length(self, extra):
        assert "audio_duration" not in release_task_fields({"prompt": "x", **extra})


class TestThinking:
    @pytest.mark.parametrize(
        "payload",
        [
            {"prompt": "x"},
            {"prompt": "x", "lyrics": "la la"},
            {"prompt": "x", "instrumental": True},
            {"prompt": "x", "mode": "song"},
            {"prompt": "x", "thinking": False},
        ],
    )
    def test_every_song_is_made_with_thinking(self, payload):
        assert release_task_fields(payload)["thinking"] is True

    @pytest.mark.parametrize("extra", [{"mode": "sound"}, {"task_type": "repaint"}, {"task_type": "cover"}])
    def test_sounds_and_edits_are_left_as_they_were(self, extra):
        assert "thinking" not in release_task_fields({"prompt": "x", **extra})


class TestSeed:
    @pytest.mark.parametrize("seed", [0, 42])
    def test_a_seed_turns_off_random_seeds(self, seed):
        out = release_task_fields({"prompt": "x", "lyrics": "la", "seed": seed})
        assert out["use_random_seed"] is False
        assert out["seed"] == seed

    @pytest.mark.parametrize("seed", [None, -1, True, "7"])
    def test_no_usable_seed_leaves_random_seeds_on(self, seed):
        payload = {"prompt": "x", "lyrics": "la"}
        if seed is not None:
            payload["seed"] = seed
        assert "use_random_seed" not in release_task_fields(payload)


class TestSliders:
    @pytest.mark.parametrize(
        ("weirdness", "temperature"),
        [(0, 0.7), (50, 1.0), (100, 1.3), (-5, 0.7), (150, 1.3), (None, DEFAULT_LM_TEMPERATURE), ("x", 1.0)],
    )
    def test_weirdness_maps_to_lm_temperature(self, weirdness, temperature):
        assert lm_temperature(weirdness) == temperature

    def test_weirdness_and_style_influence_are_replaced(self):
        out = release_task_fields({"prompt": "x", "lyrics": "la", "weirdness": 100, "style_influence": 20})
        assert out["lm_temperature"] == 1.3
        assert "weirdness" not in out
        assert "style_influence" not in out

    def test_default_temperature_without_weirdness(self):
        assert release_task_fields({"prompt": "x", "lyrics": "la"})["lm_temperature"] == 1.0


def test_input_is_not_changed():
    payload = {"prompt": "x", "style": "pop", "instrumental": True, "weirdness": 10}
    snapshot = dict(payload)
    release_task_fields(payload)
    assert payload == snapshot
