"""Unit tests for AceStepClient — actual ACE-Step 1.5 API contract."""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from acemusic.client import AceStepClient, AceStepError
from acemusic.engine_request import VOCAL_HINT


def test_acestep_error_defaults_flags_false():
    """A plain API/HTTP error carries no transport flags so callers don't mistake
    it for a connection failure (the fallback logic keys off is_connection)."""
    err = AceStepError("boom")
    assert err.is_connection is False
    assert err.is_timeout is False


def test_acestep_error_carries_transport_flags():
    """Transport failures fold is_timeout/is_connection into the base error
    (replacing the former AceStepConnectionError subclass)."""
    err = AceStepError("slow", is_timeout=True, is_connection=True)
    assert err.is_connection is True
    assert err.is_timeout is True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_response(status_code: int, json_data: dict | None = None, content: bytes = b"") -> MagicMock:
    """Build a mock httpx.Response."""
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    resp.text = str(json_data)
    resp.content = content
    resp.raise_for_status.return_value = None
    return resp


def _make_error_response(status_code: int, text: str = "error") -> MagicMock:
    """Build a mock httpx.Response that raises HTTPStatusError on raise_for_status."""
    resp = _make_response(status_code)
    resp.text = text
    resp.raise_for_status.side_effect = httpx.HTTPStatusError("err", request=MagicMock(), response=resp)
    return resp


def _wrapped(data: dict | list) -> dict:
    """Wrap a payload in the ACE-Step API response envelope."""
    return {"data": data, "code": 200, "error": None, "timestamp": 1700000000000}


# ---------------------------------------------------------------------------
# submit_task
# ---------------------------------------------------------------------------


class TestSubmitTask:
    """Tests for AceStepClient.submit_task() against the real ACE-Step envelope.

    These songs have no lyrics, so the client would first ask ACE-Step to write them
    (TestWriteLyrics covers that); here that step is stubbed so each test sees only
    the /release_task call.
    """

    @pytest.fixture(autouse=True)
    def _stub_write_lyrics(self):
        with patch.object(AceStepClient, "_write_lyrics", return_value="[Verse]\nla"):
            yield

    def test_returns_task_id_from_wrapped_response(self):
        """Unwraps data envelope and returns task_id."""
        resp = _make_response(200, _wrapped({"task_id": "abc-123", "status": "queued"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            assert client.submit_task("upbeat pop") == "abc-123"

    def test_sends_the_model_by_its_ace_step_folder_name(self):
        """ACE-Step runs its primary model for a name it doesn't know, so "xl-base" must go as its checkpoint folder."""
        resp = _make_response(200, _wrapped({"task_id": "abc-123"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("upbeat pop", model="xl-base")
        assert mock_post.call_args.kwargs["json"]["model"] == "acestep-v15-xl-base"

    def test_accepts_id_field_as_fallback(self):
        """Falls back to 'id' key if 'task_id' absent inside data envelope."""
        resp = _make_response(200, _wrapped({"id": "xyz-456"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            assert client.submit_task("jazz") == "xyz-456"

    def test_raises_acestep_error_on_missing_task_id(self):
        """Raises AceStepError when neither task_id nor id appears in data."""
        resp = _make_response(200, _wrapped({"status": "queued"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            with pytest.raises(AceStepError, match="No task_id"):
                client.submit_task("ambient")

    def test_raises_acestep_error_on_http_error(self):
        """Raises AceStepError wrapping an HTTP status error."""
        resp = _make_error_response(503)
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            with pytest.raises(AceStepError, match="Submit failed"):
                client.submit_task("folk")

    def test_raises_acestep_error_on_request_error(self):
        """Raises AceStepError when the server is unreachable."""
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", side_effect=httpx.ConnectError("refused")):
            with pytest.raises(AceStepError, match="Submit failed"):
                client.submit_task("rock")

    def test_connect_error_sets_is_connection_not_timeout(self):
        """A refused connection is a transport failure but not a timeout."""
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", side_effect=httpx.ConnectError("refused")):
            with pytest.raises(AceStepError) as exc:
                client.submit_task("rock")
        assert exc.value.is_connection is True
        assert exc.value.is_timeout is False

    def test_read_timeout_sets_is_timeout(self):
        """A read timeout is a transport failure flagged as a timeout."""
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", side_effect=httpx.ReadTimeout("slow")):
            with pytest.raises(AceStepError) as exc:
                client.submit_task("rock")
        assert exc.value.is_connection is True
        assert exc.value.is_timeout is True

    def test_http_status_error_is_not_a_connection_failure(self):
        """An HTTP-status error responded, so it must not be flagged transport."""
        resp = _make_error_response(503)
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            with pytest.raises(AceStepError) as exc:
                client.submit_task("folk")
        assert exc.value.is_connection is False

    def test_sends_batch_size_not_num_clips(self):
        """Payload uses 'batch_size' (ACE-Step field name), not 'num_clips'."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", num_clips=3)
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("batch_size") == 3
        assert "num_clips" not in payload

    def test_sends_audio_format_not_format(self):
        """Payload uses 'audio_format' (ACE-Step field name), not 'format'."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", format="mp3")
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("audio_format") == "mp3"
        assert "format" not in payload

    def test_includes_audio_duration_when_provided(self):
        """Includes audio_duration in the POST payload when a value is given."""
        resp = _make_response(200, _wrapped({"task_id": "dur-123"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", audio_duration=30.0)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["audio_duration"] == 30.0

    def test_sends_the_default_length_when_none(self):
        """A song with no length gets the 120 s default, so ACE-Step can't pick up to 600 s."""
        resp = _make_response(200, _wrapped({"task_id": "no-dur"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", audio_duration=None)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["audio_duration"] == 120.0

    def test_includes_inference_steps_when_provided(self):
        """Includes inference_steps in the POST payload when provided."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", inference_steps=8)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["inference_steps"] == 8

    def test_omits_inference_steps_when_none(self):
        """Omits inference_steps from the POST payload when None."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", inference_steps=None)
        payload = mock_post.call_args.kwargs["json"]
        assert "inference_steps" not in payload

    def test_sends_weirdness_as_lm_temperature(self):
        """ACE-Step has no weirdness field: it goes as the LM temperature (75 -> 1.15)."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", weirdness=75)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["lm_temperature"] == 1.15
        assert "weirdness" not in payload

    def test_omits_weirdness_when_none(self):
        """Omits weirdness from the POST payload when None."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", weirdness=None)
        payload = mock_post.call_args.kwargs["json"]
        assert "weirdness" not in payload

    def test_drops_style_influence(self):
        """ACE-Step's turbo model has no equivalent of style_influence, so it isn't sent."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", style_influence=80)
        payload = mock_post.call_args.kwargs["json"]
        assert "style_influence" not in payload

    def test_omits_style_influence_when_none(self):
        """Omits style_influence from the POST payload when None."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", style_influence=None)
        payload = mock_post.call_args.kwargs["json"]
        assert "style_influence" not in payload

    def test_includes_thinking_true_when_set(self):
        """Includes thinking=True in the POST payload when enabled."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", thinking=True)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["thinking"] is True

    def test_a_song_is_made_with_thinking_even_when_false_is_passed(self):
        """Every song is made with thinking on (the owner's decision, 25 Dec)."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", thinking=False)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["thinking"] is True

    def test_an_edit_of_existing_audio_gets_no_thinking(self):
        """ACE-Step skips the language model for repaint/cover, so thinking isn't sent for them."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", task_type="repaint", src_audio_path="/tmp/src.wav")
        payload = mock_post.call_args.kwargs["json"]
        assert "thinking" not in payload


# ---------------------------------------------------------------------------
# query_result
# ---------------------------------------------------------------------------


def _query_response(status_int: int, clips: list[dict] | None = None) -> dict:
    """Build a wrapped /query_result response with integer status and result JSON string."""
    result_str = json.dumps(clips or [])
    return _wrapped([{"task_id": "t1", "status": status_int, "result": result_str}])


class TestQueryResult:
    """Tests for AceStepClient.query_result() — POST-based, integer status, wrapped response."""

    def test_uses_post_not_get(self):
        """query_result sends a POST request, not GET."""
        resp = _make_response(200, _query_response(0))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.query_result("t1")
        mock_post.assert_called_once()
        assert "/query_result" in mock_post.call_args.args[0]

    def test_sends_task_id_list(self):
        """Payload contains task_id_list array."""
        resp = _make_response(200, _query_response(0))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.query_result("my-task")
        payload = mock_post.call_args.kwargs["json"]
        assert payload == {"task_id_list": ["my-task"]}

    def test_status_0_maps_to_pending(self):
        """Integer status 0 (queued/running) maps to 'pending'."""
        resp = _make_response(200, _query_response(0))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            result = client.query_result("t1")
        assert result["status"] == "pending"

    def test_status_1_maps_to_completed(self):
        """Integer status 1 (succeeded) maps to 'completed'."""
        clips = [{"file": "/v1/audio?path=clip1.wav"}, {"file": "/v1/audio?path=clip2.wav"}]
        resp = _make_response(200, _query_response(1, clips))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            result = client.query_result("t1")
        assert result["status"] == "completed"

    def test_status_2_maps_to_failed(self):
        """Integer status 2 (failed) maps to 'failed'."""
        resp = _make_response(200, _query_response(2))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            result = client.query_result("t1")
        assert result["status"] == "failed"

    def test_audio_urls_built_from_result_json(self):
        """Parses result JSON string and prepends base_url to relative /v1/audio paths."""
        clips = [{"file": "/v1/audio?path=clip1.wav"}, {"file": "/v1/audio?path=clip2.wav"}]
        resp = _make_response(200, _query_response(1, clips))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            result = client.query_result("t1")
        assert result["audio_urls"] == [
            "http://localhost:8001/v1/audio?path=clip1.wav",
            "http://localhost:8001/v1/audio?path=clip2.wav",
        ]

    def test_audio_urls_empty_when_pending(self):
        """audio_urls is empty when status is still pending."""
        resp = _make_response(200, _query_response(0))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            result = client.query_result("t1")
        assert result["audio_urls"] == []

    def test_raises_acestep_error_on_http_error(self):
        """Raises AceStepError on a non-2xx response."""
        resp = _make_error_response(500)
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp):
            with pytest.raises(AceStepError, match="Query failed"):
                client.query_result("t1")

    def test_raises_acestep_error_on_request_error(self):
        """Raises AceStepError when the connection fails."""
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", side_effect=httpx.TimeoutException("timeout")):
            with pytest.raises(AceStepError, match="Query failed"):
                client.query_result("t1")


# ---------------------------------------------------------------------------
# get_stats
# ---------------------------------------------------------------------------


class TestGetStats:
    """Tests for AceStepClient.get_stats() — wrapped response, normalized field names."""

    def test_returns_active_jobs_from_jobs_running(self):
        """Maps data.jobs.running to active_jobs."""
        data = {"jobs": {"total": 10, "running": 3, "queued": 1, "succeeded": 5, "failed": 1}, "avg_job_seconds": 8.5}
        resp = _make_response(200, _wrapped(data))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.get", return_value=resp):
            stats = client.get_stats()
        assert stats["active_jobs"] == 3

    def test_returns_avg_job_time_from_avg_job_seconds(self):
        """Maps data.avg_job_seconds to avg_job_time."""
        data = {"jobs": {}, "avg_job_seconds": 12.3}
        resp = _make_response(200, _wrapped(data))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.get", return_value=resp):
            stats = client.get_stats()
        assert stats["avg_job_time"] == pytest.approx(12.3)

    def test_returns_empty_models_when_absent_from_stats(self):
        """models key is empty list when /v1/stats has no models field."""
        data = {"jobs": {"running": 0}, "avg_job_seconds": 5.0}
        resp = _make_response(200, _wrapped(data))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.get", return_value=resp):
            stats = client.get_stats()
        assert stats["models"] == []


# ---------------------------------------------------------------------------
# download_audio (unchanged contract)
# ---------------------------------------------------------------------------


class TestDownloadAudio:
    """Tests for AceStepClient.download_audio()."""

    def test_returns_bytes(self):
        """Returns raw bytes from a successful audio download."""
        resp = _make_response(200, content=b"audio-data")
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.get", return_value=resp):
            data = client.download_audio("http://localhost:8001/v1/audio?path=clip.wav")
        assert data == b"audio-data"

    def test_raises_acestep_error_on_http_error(self):
        """Raises AceStepError when the audio URL returns a non-2xx response."""
        resp = _make_error_response(404)
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.get", return_value=resp):
            with pytest.raises(AceStepError, match="Download failed"):
                client.download_audio("http://localhost:8001/v1/audio?path=missing.wav")

    def test_raises_acestep_error_on_request_error(self):
        """Raises AceStepError when the download connection fails."""
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.get", side_effect=httpx.ConnectError("refused")):
            with pytest.raises(AceStepError, match="Download failed"):
                client.download_audio("http://localhost:8001/v1/audio?path=clip.wav")


# ---------------------------------------------------------------------------
# submit_task — repaint/extend parameters (US-6.1)
# ---------------------------------------------------------------------------


class TestWriteLyrics:
    """A song with vocals and no lyrics: lyrics from /v1/create_sample first, length kept."""

    def test_lyrics_are_written_then_sent_with_the_songs_own_length(self):
        sample = _make_response(200, _wrapped({"lyrics": "[Verse]\nhello", "duration": 500}))
        release = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", side_effect=[sample, release]) as mock_post:
            assert client.submit_task("a love song", audio_duration=90, weirdness=0) == "t1"
        sample_call, release_call = mock_post.call_args_list
        assert sample_call.args[0].endswith("/v1/create_sample")
        assert sample_call.kwargs["json"] == {"query": "a love song", "instrumental": False, "temperature": 0.7}
        sent = release_call.kwargs["json"]
        assert sent["lyrics"] == "[Verse]\nhello"
        assert sent["audio_duration"] == 90
        assert "write_lyrics" not in sent

    def test_no_lyrics_back_raises_instead_of_an_instrumental(self):
        sample = _make_response(200, {"data": None, "code": 500, "error": "Failed to create sample"})
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=sample) as mock_post:
            with pytest.raises(AceStepError, match="could not write lyrics: Failed to create sample"):
                client.submit_task("a love song")
        assert mock_post.call_count == 2  # one retry, and no song was started
        assert all(call.args[0].endswith("/v1/create_sample") for call in mock_post.call_args_list)

    _TAGS_ONLY = "[Piano Intro]\n\n[Instrumental Section]\n\n[Outro]"

    def test_tag_only_lyrics_are_asked_for_once_more_with_a_vocal_hint(self):
        tags = _make_response(200, _wrapped({"lyrics": self._TAGS_ONLY}))
        sung = _make_response(200, _wrapped({"lyrics": "[Verse]\nsoft light on the water"}))
        release = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", side_effect=[tags, sung, release]) as mock_post:
            assert client.submit_task("soft piano") == "t1"
        first, retry, release_call = mock_post.call_args_list
        assert first.kwargs["json"]["query"] == "soft piano"
        assert retry.kwargs["json"]["query"] == f"soft piano. {VOCAL_HINT}"
        assert release_call.kwargs["json"]["lyrics"] == "[Verse]\nsoft light on the water"

    def test_tag_only_lyrics_twice_raise_and_say_why(self):
        tags = _make_response(200, _wrapped({"lyrics": self._TAGS_ONLY}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=tags) as mock_post:
            with pytest.raises(AceStepError, match="only section tags"):
                client.submit_task("soft piano")
        assert mock_post.call_count == 2

    def test_given_lyrics_or_instrumental_skip_the_step(self):
        release = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        for kwargs in ({"lyrics": "la"}, {"instrumental": True}):
            with patch("acemusic.client.httpx.post", return_value=release) as mock_post:
                client.submit_task("x", **kwargs)
            assert mock_post.call_count == 1
            assert mock_post.call_args.args[0].endswith("/release_task")


class TestSubmitTaskRepaint:
    """Tests for the repaint/continuation parameters used by extend (US-6.1)."""

    @pytest.fixture(autouse=True)
    def _stub_write_lyrics(self):
        # The default-task tests here are lyric-less songs; see TestSubmitTask.
        with patch.object(AceStepClient, "_write_lyrics", return_value="[Verse]\nla"):
            yield

    def test_omits_task_type_when_default(self):
        """task_type is omitted from the payload when at its default value."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop")
        payload = mock_post.call_args.kwargs["json"]
        assert "task_type" not in payload

    def test_includes_task_type_when_repaint(self):
        """task_type='repaint' appears in the payload."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", task_type="repaint", src_audio_path="/tmp/src.wav")
        payload = mock_post.call_args.kwargs["json"]
        assert payload["task_type"] == "repaint"

    def test_includes_src_audio_path(self):
        """src_audio_path appears in the payload when provided."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop", task_type="repaint", src_audio_path="/tmp/src.wav")
        payload = mock_post.call_args.kwargs["json"]
        assert payload["src_audio_path"] == "/tmp/src.wav"

    def test_omits_src_audio_path_when_none(self):
        """src_audio_path is omitted from the payload when None."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop")
        payload = mock_post.call_args.kwargs["json"]
        assert "src_audio_path" not in payload

    def test_includes_repainting_start_and_end(self):
        """repainting_start/repainting_end appear in the payload when provided."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task(
                "pop",
                task_type="repaint",
                src_audio_path="/tmp/src.wav",
                repainting_start=30.0,
                repainting_end=90.0,
            )
        payload = mock_post.call_args.kwargs["json"]
        assert payload["repainting_start"] == 30.0
        assert payload["repainting_end"] == 90.0

    def test_omits_repainting_params_when_none(self):
        """repainting_start/repainting_end are omitted when not provided."""
        resp = _make_response(200, _wrapped({"task_id": "t1"}))
        client = AceStepClient("http://localhost:8001")
        with patch("acemusic.client.httpx.post", return_value=resp) as mock_post:
            client.submit_task("pop")
        payload = mock_post.call_args.kwargs["json"]
        assert "repainting_start" not in payload
        assert "repainting_end" not in payload

    def test_repaint_without_src_audio_raises_value_error(self):
        """task_type='repaint' without src_audio_path raises a clear ValueError."""
        client = AceStepClient("http://localhost:8001")
        with pytest.raises(ValueError, match="src_audio_path is required"):
            client.submit_task("pop", task_type="repaint")
