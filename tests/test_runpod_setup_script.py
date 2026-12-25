"""Tests for the standalone RunPod Network Volume setup script (US-11.5).

The script lives at ``scripts/runpod-setup.py`` (outside the ``acemusic`` package,
and the hyphen makes it non-importable by name), so it is loaded here via
``importlib`` from its file path. RunPod's management REST API is mocked with
respx — no real RunPod account, pod, or GPU is ever touched.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import respx

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "runpod-setup.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("runpod_setup", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rp = _load_script()

REST_BASE = "https://api.runpod.io/v2"
VOLUMES_URL = f"{REST_BASE}/network-volumes"
PODS_URL = f"{REST_BASE}/pods"

EXISTING_VOLUME = {"id": "vol-existing", "name": "ace-step-models", "size": 100, "dataCenter": "EU-RO-1"}


def _page(volumes, next_cursor=None):
    """A v2 list envelope: ``{"networkVolumes": [...], "pagination": {...}}``."""
    return {
        "networkVolumes": volumes,
        "pagination": {"nextCursor": next_cursor, "hasNextPage": next_cursor is not None},
    }


def _sse(*lines: str) -> str:
    """A v2 pod-log SSE body: one ``id:`` and JSON ``data:`` event per container line."""
    events = []
    for i, line in enumerate(lines):
        data = json.dumps({"ts": f"2026-12-24T15:40:{i:02d}Z", "source": "container", "line": line})
        events.append(f"id: 2026-12-24T15:40:{i:02d}Z/{i:012d}\ndata: {data}\n\n")
    return "".join(events)


def _log_response(*lines: str) -> httpx.Response:
    return httpx.Response(200, text=_sse(*lines), headers={"Content-Type": "text/event-stream"})


def _client() -> "rp.RunPodRestClient":
    return rp.RunPodRestClient(api_key="rp-key", base_url=REST_BASE)


def _run(client, **overrides):
    kwargs = dict(
        volume_name="ace-step-models",
        size_gb=100,
        region="EU-RO-1",
        image="frankbria18/ace-step:latest",
        gpu_type="NVIDIA GeForce RTX 4090",
        download_cmd=["bash", "-lc", "echo hi"],
        timeout=60.0,
        poll_interval=0.0,
        dry_run=False,
        assume_yes=True,
    )
    kwargs.update(overrides)
    return rp.run_setup(client, **kwargs)


class TestDefaults:
    def test_default_base_url_is_rest_v2(self):
        # REST v1 (rest.runpod.io/v1) was retired 2026-11-15 (#774).
        assert rp.DEFAULT_REST_BASE_URL == "https://api.runpod.io/v2"
        assert _client().base_url == REST_BASE


class TestCostEstimate:
    def test_scales_with_size(self):
        small = rp.estimate_storage_cost_usd_per_month(50)
        large = rp.estimate_storage_cost_usd_per_month(100)
        assert large > small > 0
        # Linear in size at the published per-GB rate.
        assert large == pytest.approx(small * 2)

    def test_uses_each_tiers_rate_and_the_higher_one_when_unknown(self):
        # Catalogue prices read 24 Dec 2026: standard 0.09, high-performance 0.14 USD/GB/month.
        assert rp.estimate_storage_cost_usd_per_month(30, "STANDARD") == pytest.approx(2.70)
        assert rp.estimate_storage_cost_usd_per_month(30, "HIGH_PERFORMANCE") == pytest.approx(4.20)
        assert rp.estimate_storage_cost_usd_per_month(30) == pytest.approx(4.20)


class TestListVolumes:
    @respx.mock
    def test_follows_cursor_pagination(self):
        other = {"id": "vol-other", "name": "scratch", "size": 20, "dataCenter": "US-KS-2"}
        route = respx.get(VOLUMES_URL).mock(
            side_effect=[
                httpx.Response(200, json=_page([other], next_cursor="c-2")),
                httpx.Response(200, json=_page([EXISTING_VOLUME])),
            ]
        )

        volumes = _client().list_network_volumes()

        assert [v["id"] for v in volumes] == ["vol-other", "vol-existing"]
        assert route.call_count == 2
        assert "cursor" not in route.calls[0].request.url.params
        assert route.calls[1].request.url.params["cursor"] == "c-2"

    @respx.mock
    def test_repeated_cursor_raises_instead_of_looping(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME], next_cursor="same")))
        with pytest.raises(rp.RunPodRestError, match="repeated a pagination cursor"):
            _client().list_network_volumes()

    @respx.mock
    def test_problem_json_error_surfaces_detail(self):
        problem = {"title": "Forbidden", "status": 403, "detail": "missing scope volumes:read"}
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(403, json=problem))
        with pytest.raises(rp.RunPodRestError, match="missing scope volumes:read"):
            _client().list_network_volumes()

    @respx.mock
    def test_rejects_non_envelope_body(self):
        # A bare array is the retired v1 shape; v2 always wraps the list.
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=[EXISTING_VOLUME]))
        with pytest.raises(rp.RunPodRestError):
            _client().list_network_volumes()


class TestEnsureVolumeIdempotency:
    @respx.mock
    def test_reuses_existing_volume_without_creating(self):
        list_route = respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        create_route = respx.post(VOLUMES_URL).mock(return_value=httpx.Response(201, json={}))

        volume, created = rp.ensure_volume(_client(), name="ace-step-models", size_gb=100, data_center_id="EU-RO-1")

        assert created is False
        assert volume["id"] == "vol-existing"
        assert list_route.called
        # Idempotency: re-running must NOT POST a duplicate volume.
        assert not create_route.called

    @respx.mock
    def test_creates_volume_when_absent(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([])))
        created_volume = {"id": "vol-new", "name": "ace-step-models", "size": 100, "dataCenter": "EU-RO-1"}
        create_route = respx.post(VOLUMES_URL).mock(return_value=httpx.Response(201, json=created_volume))

        volume, created = rp.ensure_volume(_client(), name="ace-step-models", size_gb=100, data_center_id="EU-RO-1")

        assert created is True
        assert volume["id"] == "vol-new"
        assert create_route.called
        sent = create_route.calls.last.request
        assert sent.headers["Authorization"] == "Bearer rp-key"
        body = json.loads(sent.content)
        # v2 renamed dataCenterId -> dataCenter and rejects unknown fields with 422.
        assert body == {"name": "ace-step-models", "size": 100, "dataCenter": "EU-RO-1"}

    @respx.mock
    def test_sends_the_volume_type_when_given(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([])))
        create_route = respx.post(VOLUMES_URL).mock(return_value=httpx.Response(201, json={"id": "vol-new"}))

        rp.ensure_volume(_client(), name="w", size_gb=30, data_center_id="US-KS-2", volume_type="STANDARD")

        assert json.loads(create_route.calls.last.request.content) == {
            "name": "w",
            "size": 30,
            "dataCenter": "US-KS-2",
            "type": "STANDARD",
        }

    @respx.mock
    def test_a_same_named_volume_in_another_data_center_is_not_reused(self):
        # A pod can only mount a volume in its own data center, so reusing this one would fail at pod creation.
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        create_route = respx.post(VOLUMES_URL).mock(return_value=httpx.Response(201, json={"id": "vol-ks"}))

        volume, created = rp.ensure_volume(_client(), name="ace-step-models", size_gb=30, data_center_id="US-KS-2")

        assert created is True
        assert volume["id"] == "vol-ks"
        assert create_route.called

    @respx.mock
    def test_an_existing_volume_of_another_tier_is_refused_not_reused(self):
        high = dict(EXISTING_VOLUME, type="HIGH_PERFORMANCE")
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([high])))
        create_route = respx.post(VOLUMES_URL).mock(return_value=httpx.Response(201, json={}))

        with pytest.raises(rp.RunPodRestError, match="tier can't be changed"):
            rp.ensure_volume(
                _client(), name="ace-step-models", size_gb=30, data_center_id="EU-RO-1", volume_type="STANDARD"
            )
        assert not create_route.called


class TestPodPayload:
    def test_v2_shape_with_volume_image_and_download_command(self):
        payload = rp.build_download_pod_payload(
            volume_id="vol-1",
            image="frankbria18/ace-step:latest",
            gpu_type="NVIDIA GeForce RTX 4090",
            download_cmd=["bash", "-lc", "echo hi"],
            name="ace-step-weights-download",
            data_center_id="EU-RO-1",
            container_disk_gb=80,
        )
        assert payload == {
            "name": "ace-step-weights-download",
            "image": "frankbria18/ace-step:latest",
            "gpu": {"id": "NVIDIA GeForce RTX 4090", "count": 1},
            # The pod must be pinned to the volume's data center to be able to attach it.
            "dataCenterIds": ["EU-RO-1"],
            "disk": 80,
            # Volume must mount where the image expects model weights (HF_HOME lives here);
            # v2 has no default network-mount path, so it must be explicit.
            "mounts": {"network": [{"volumeId": "vol-1", "path": "/workspace"}]},
            "cmd": ["bash", "-lc", "echo hi"],
        }

    def test_no_retired_v1_fields(self):
        payload = rp.build_download_pod_payload(
            volume_id="vol-1",
            image="img",
            gpu_type="gpu",
            download_cmd=["true"],
            name="n",
            data_center_id="EU-RO-1",
        )
        for v1_field in (
            "imageName",
            "gpuTypeIds",
            "gpuCount",
            "networkVolumeId",
            "volumeMountPath",
            "containerDiskInGb",
            "dockerStartCmd",
        ):
            assert v1_field not in payload


class TestPodFinishedDetection:
    @pytest.mark.parametrize("status", ["EXITED", "TERMINATED", "ERROR", "exited"])
    def test_terminal_statuses_are_finished(self, status):
        assert rp.pod_is_finished({"status": status}) is True

    @pytest.mark.parametrize("status", ["PROVISIONING", "STARTING", "RUNNING"])
    def test_non_terminal_statuses_are_not_finished(self, status):
        assert rp.pod_is_finished({"status": status}) is False

    def test_v1_desired_status_is_not_read(self):
        assert rp.pod_is_finished({"desiredStatus": "EXITED"}) is False


class TestDryRun:
    @respx.mock
    def test_dry_run_makes_no_api_calls_and_does_not_prompt(self, capsys, monkeypatch):
        # Any prompt or network call in dry-run is a bug; make them fail loudly.
        monkeypatch.setattr("builtins.input", lambda *a, **k: pytest.fail("dry-run must not prompt"))
        list_route = respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        create_route = respx.post(VOLUMES_URL).mock(return_value=httpx.Response(201, json={}))
        pod_route = respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={}))

        rc = _run(_client(), timeout=60.0, poll_interval=5.0, dry_run=True)

        assert rc == 0
        assert not list_route.called
        assert not create_route.called
        assert not pod_route.called
        out = capsys.readouterr().out
        # The cost estimate is shown before any resource creation.
        assert "cost" in out.lower()


class TestFullLifecycle:
    @respx.mock
    def test_provisions_volume_then_terminates_pod_on_the_ready_line(self, capsys):
        # Volume absent -> created; the pod's log reaches the ready line while the pod is still RUNNING (RunPod
        # restarts the finished container); the pod is terminated without waiting for EXITED.
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([])))
        respx.post(VOLUMES_URL).mock(
            return_value=httpx.Response(201, json={"id": "vol-new", "name": "ace-step-models"})
        )
        create_pod = respx.post(PODS_URL).mock(
            return_value=httpx.Response(201, json={"id": "pod-1", "status": "PROVISIONING"})
        )
        respx.get(f"{PODS_URL}/pod-1/logs").mock(
            return_value=_log_response(
                "Downloading main model...", "weights check: vae/... 337431388 bytes", "ACE_STEP_WEIGHTS_READY"
            )
        )
        get_pod_route = respx.get(f"{PODS_URL}/pod-1").mock(
            return_value=httpx.Response(200, json={"id": "pod-1", "status": "RUNNING"})
        )
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))
        # A volume-DELETE would violate "volume persists after the pod stops".
        volume_delete = respx.delete(f"{VOLUMES_URL}/vol-new").mock(return_value=httpx.Response(204))

        rc = _run(_client())

        assert rc == 0
        assert json.loads(create_pod.calls.last.request.content)["mounts"]["network"][0]["volumeId"] == "vol-new"
        assert not get_pod_route.called
        assert terminate_route.called
        # AC2: the volume is never deleted.
        assert not volume_delete.called
        out = capsys.readouterr().out
        assert "ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID=vol-new" in out

    @respx.mock
    def test_the_failure_line_fails_and_terminates_pod(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        respx.get(f"{PODS_URL}/pod-1/logs").mock(
            return_value=_log_response("ACE_STEP_WEIGHTS_FAILED: missing or too small: vae/x (-1 bytes)")
        )
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))

        rc = _run(_client())

        assert rc == 1
        assert terminate_route.called
        captured = capsys.readouterr()
        assert "missing or too small: vae/x" in captured.err
        assert "ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID" not in captured.out

    @respx.mock
    def test_pod_error_status_fails_and_terminates_pod(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        respx.get(f"{PODS_URL}/pod-1/logs").mock(return_value=_log_response("starting"))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"id": "pod-1", "status": "ERROR"}))
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))

        rc = _run(_client())

        assert rc == 1
        assert terminate_route.called
        captured = capsys.readouterr()
        assert "ERROR" in captured.err
        assert "ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID" not in captured.out

    @respx.mock
    def test_a_pod_that_exits_without_the_ready_line_fails(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        respx.get(f"{PODS_URL}/pod-1/logs").mock(return_value=_log_response("starting"))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "EXITED"}))
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))

        rc = _run(_client())

        assert rc == 1
        assert terminate_route.called
        assert "without printing ACE_STEP_WEIGHTS_READY" in capsys.readouterr().err

    @respx.mock
    def test_timeout_terminates_pod_and_fails(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "RUNNING"}))
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))

        rc = _run(_client(), timeout=0.0)  # immediate timeout

        assert rc == 1
        # Even on timeout the temporary pod is cleaned up.
        assert terminate_route.called

    @respx.mock
    def test_pod_create_422_fails_without_cleanup_call(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        problem = {
            "title": "Unprocessable Entity",
            "status": 422,
            "detail": "validation failed",
            "errors": ["$: additional properties 'bogus' not allowed"],
        }
        respx.post(PODS_URL).mock(return_value=httpx.Response(422, json=problem))
        terminate_route = respx.delete(url__regex=rf"{PODS_URL}/.*").mock(return_value=httpx.Response(204))

        with pytest.raises(rp.RunPodRestError, match="additional properties"):
            _run(_client())
        # No pod id was ever returned, so there is nothing to terminate.
        assert not terminate_route.called

    @respx.mock
    def test_terminate_failure_is_a_warning_not_a_crash(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        respx.get(f"{PODS_URL}/pod-1/logs").mock(return_value=_log_response("ACE_STEP_WEIGHTS_READY"))
        respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(500, json={"title": "boom", "status": 500}))

        rc = _run(_client())

        assert rc == 0
        assert "failed to terminate pod pod-1" in capsys.readouterr().err


class TestMain:
    @respx.mock
    def test_api_error_exits_1_with_message_not_traceback(self, capsys, monkeypatch):
        monkeypatch.setenv("RUNPOD_API_KEY", "rp-key")
        problem = {"title": "Unauthorized", "status": 401, "detail": "invalid api key"}
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(401, json=problem))

        rc = rp.main(["--yes"])

        assert rc == 1
        assert "invalid api key" in capsys.readouterr().err

    def test_missing_key_exits_2(self, monkeypatch):
        monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
        assert rp.main(["--yes"]) == 2


class TestCliParsing:
    def test_defaults(self):
        args = rp.parse_args([])
        assert args.size == 100
        assert args.volume_name == "ace-step-models"
        assert args.dry_run is False

    def test_overrides(self):
        args = rp.parse_args(["--size", "250", "--region", "US-OR-1", "--volume-name", "weights", "--dry-run"])
        assert args.size == 250
        assert args.region == "US-OR-1"
        assert args.volume_name == "weights"
        assert args.dry_run is True

    def test_container_disk_flag(self):
        assert rp.parse_args([]).container_disk == 50
        assert rp.parse_args(["--container-disk", "120"]).container_disk == 120

    def test_models_default_to_turbo(self):
        assert rp.parse_args([]).models == "turbo"

    def test_the_wait_is_capped_well_below_an_hour_by_default(self):
        # The pod bills until terminated; a bad run must not bill a full hour again.
        assert rp.parse_args([]).timeout == 1800.0

    def test_volume_type(self):
        assert rp.parse_args([]).volume_type is None
        assert rp.parse_args(["--volume-type", "STANDARD"]).volume_type == "STANDARD"
        with pytest.raises(SystemExit):
            rp.parse_args(["--volume-type", "FAST"])


class TestDownloadScript:
    """The one-shot download must leave the models on the volume, not the pod's own disk."""

    MAIN_DOWNLOAD = "uv run acestep-download --dir /workspace/models/checkpoints;"

    def test_links_ace_steps_checkpoints_onto_the_volume_before_downloading(self):
        script = rp.build_download_script()
        link = script.index("ln -s /workspace/models/checkpoints checkpoints")
        assert link < script.index(self.MAIN_DOWNLOAD)

    def test_names_each_model_by_its_ace_step_directory_in_slot_order(self):
        script = rp.build_download_script(["turbo", "base"])
        assert "export ACESTEP_CONFIG_PATH=acestep-v15-turbo;" in script
        assert "export ACESTEP_CONFIG_PATH2=acestep-v15-base;" in script
        assert "ACESTEP_CONFIG_PATH3" not in script

    def test_downloads_with_ace_steps_own_downloader_not_the_lazy_server(self):
        # 24 Dec 2026: acestep-api loads models on the first request, so its health check passed with no weights.
        script = rp.build_download_script()
        assert self.MAIN_DOWNLOAD in script
        assert "acestep-api" not in script
        assert "/v1/stats" not in script

    def test_turbo_alone_needs_only_the_main_download(self):
        # The main repo holds the turbo DiT; a separate turbo download would be a wasted second copy.
        assert "--model" not in rp.build_download_script(["turbo"])

    def test_each_other_model_is_downloaded_after_the_main_one(self):
        script = rp.build_download_script(["turbo", "sft"])
        extra = "uv run acestep-download --model acestep-v15-sft --skip-main --dir /workspace/models/checkpoints"
        assert script.index(self.MAIN_DOWNLOAD) < script.index(extra)

    def test_never_forces_a_download_so_a_restarted_container_downloads_nothing_twice(self):
        # RunPod restarts the container after it exits; ACE-Step's downloader skips what is on the volume unless forced.
        assert "--force" not in rp.build_download_script(["turbo", "base"])

    def test_a_failed_download_prints_the_failure_line_and_stops(self):
        script = rp.build_download_script(["turbo", "base"])
        assert 'then echo "ACE_STEP_WEIGHTS_FAILED: download of the main model failed"; exit 1; fi;' in script
        assert 'then echo "ACE_STEP_WEIGHTS_FAILED: download of acestep-v15-base failed"; exit 1; fi;' in script

    def test_prints_ready_only_after_the_weights_check_as_the_last_step(self):
        script = rp.build_download_script()
        check = script.index('python -c "')
        assert script.index(self.MAIN_DOWNLOAD) < check
        assert script.rstrip().endswith("echo ACE_STEP_WEIGHTS_READY")
        # set -e: a failing check (exit 1) stops the script before the ready line.
        assert script.startswith("set -e;")
        assert script.count("ACE_STEP_WEIGHTS_READY") == 1
        assert rp.build_weights_check(["turbo"]) in script

    @pytest.mark.parametrize(
        "models", [[], ["turbo", "base", "sft", "xl-base"], ["turbo", "huge"], ["xl-turbo"], ["turbo", "xl-base"]]
    )
    def test_refuses_an_impossible_model_list(self, models):
        with pytest.raises(ValueError):
            rp.build_download_script(models)

    def test_the_cli_refuses_an_unknown_model_before_calling_runpod(self, monkeypatch, capsys):
        monkeypatch.setenv("RUNPOD_API_KEY", "rp-key")
        assert rp.main(["--models", "turbo,huge", "--yes"]) == 2
        assert "Unknown model" in capsys.readouterr().err

    def test_the_cli_refuses_xl_before_starting_a_paid_pod(self, monkeypatch, capsys):
        # Codex, #851: ACE-Step's download map has no XL entries, so the pod could only fail after its whole wait.
        monkeypatch.setenv("RUNPOD_API_KEY", "rp-key")
        with respx.mock(assert_all_called=False) as router:
            route = router.route(host="api.runpod.io")
            assert rp.main(["--models", "turbo,xl-turbo", "--yes"]) == 2
            assert not route.called
        assert "download map has no XL entries" in capsys.readouterr().err


class TestWeightsCheck:
    """The check the pod runs before the ready line, run here for real against sparse files of chosen sizes."""

    TURBO_FILES = {
        "vae/diffusion_pytorch_model.safetensors": 337_431_388,
        "Qwen3-Embedding-0.6B/model.safetensors": 1_191_586_416,
        "acestep-5Hz-lm-1.7B/model.safetensors": 3_708_521_528,
        "acestep-v15-turbo/model.safetensors": 4_787_825_604,
    }

    @staticmethod
    def _lay_out(root: Path, files: dict[str, int]) -> None:
        for rel, size in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as f:
                f.truncate(size)  # sparse: no disk used

    @staticmethod
    def _check(models, root: Path) -> subprocess.CompletedProcess:
        code = rp.build_weights_check(models, str(root))
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)

    def test_expects_the_main_files_and_each_models_dit(self):
        assert set(rp.expected_weight_files(["turbo"])) == set(self.TURBO_FILES)
        assert "acestep-v15-base/model.safetensors" in rp.expected_weight_files(["turbo", "base"])

    def test_floors_sit_just_below_the_real_sizes(self):
        floors = rp.expected_weight_files(["turbo"])
        for rel, real in self.TURBO_FILES.items():
            assert 0.9 * real < floors[rel] < real

    def test_passes_when_every_file_is_full_size(self, tmp_path):
        self._lay_out(tmp_path, self.TURBO_FILES)
        result = self._check(["turbo"], tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ACE_STEP_WEIGHTS_FAILED" not in result.stdout
        assert "weights check: acestep-v15-turbo/model.safetensors 4787825604 bytes" in result.stdout

    def test_a_cut_off_file_fails_with_the_failure_line(self, tmp_path):
        self._lay_out(tmp_path, dict(self.TURBO_FILES, **{"acestep-5Hz-lm-1.7B/model.safetensors": 1_000_000}))
        result = self._check(["turbo"], tmp_path)
        assert result.returncode == 1
        failure = [line for line in result.stdout.splitlines() if line.startswith("ACE_STEP_WEIGHTS_FAILED")]
        assert len(failure) == 1
        assert "acestep-5Hz-lm-1.7B/model.safetensors (1000000 bytes" in failure[0]
        assert rp.classify_log_line(failure[0]) == "failed"

    def test_a_missing_file_fails(self, tmp_path):
        files = dict(self.TURBO_FILES)
        del files["vae/diffusion_pytorch_model.safetensors"]
        self._lay_out(tmp_path, files)
        result = self._check(["turbo"], tmp_path)
        assert result.returncode == 1
        assert "vae/diffusion_pytorch_model.safetensors (-1 bytes" in result.stdout

    def test_an_empty_volume_fails(self, tmp_path):
        # The 24 Dec 2026 run: nothing was downloaded, yet READY was printed.
        result = self._check(["turbo"], tmp_path)
        assert result.returncode == 1
        assert "ACE_STEP_WEIGHTS_FAILED" in result.stdout

    def test_a_second_model_must_be_there_too(self, tmp_path):
        self._lay_out(tmp_path, self.TURBO_FILES)
        result = self._check(["turbo", "base"], tmp_path)
        assert result.returncode == 1
        assert "acestep-v15-base/model.safetensors" in result.stdout

    @pytest.mark.parametrize("full", [True, False])
    def test_the_commands_last_steps_run_through_bash(self, tmp_path, monkeypatch, full):
        # The real command's tail (the check, then the ready line), quoting and `set -e` included: READY comes out
        # only when the check passes.
        monkeypatch.setattr(rp, "VOLUME_CHECKPOINTS_DIR", str(tmp_path))
        if full:
            self._lay_out(tmp_path, self.TURBO_FILES)
        script = rp.build_download_script(["turbo"])
        tail = script[script.index('python -c "') :].replace("python -c", f"{sys.executable} -c", 1)
        result = subprocess.run(["bash", "-c", f"set -e; {tail}"], capture_output=True, text=True, timeout=30)
        lines = result.stdout.splitlines()
        if full:
            assert result.returncode == 0, result.stdout + result.stderr
            assert lines[-1] == "ACE_STEP_WEIGHTS_READY"
        else:
            assert result.returncode == 1
            assert "ACE_STEP_WEIGHTS_READY" not in lines
            assert rp.classify_log_line(lines[-1]) == "failed"

    def test_uses_no_double_quotes_so_it_fits_the_shell_command(self):
        assert '"' not in rp.build_weights_check(["turbo", "base"])


class TestClassifyLogLine:
    @pytest.mark.parametrize("line", ["ACE_STEP_WEIGHTS_READY", "  ACE_STEP_WEIGHTS_READY  "])
    def test_ready(self, line):
        assert rp.classify_log_line(line) == "ready"

    def test_failed(self):
        assert rp.classify_log_line("ACE_STEP_WEIGHTS_FAILED: download of the main model failed") == "failed"

    @pytest.mark.parametrize("line", ["+ echo ACE_STEP_WEIGHTS_READY", "Downloading...", ""])
    def test_other_lines_are_not_an_outcome(self, line):
        assert rp.classify_log_line(line) is None


class _Clock:
    """A fake monotonic clock that advances ``step`` seconds per read."""

    def __init__(self, step: float = 1.0) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


class TestWaitForDownload:
    LOGS_URL = f"{PODS_URL}/pod-1/logs"

    def _wait(self, timeout=100.0, clock=None):
        return rp.wait_for_download(
            _client(), "pod-1", timeout=timeout, poll_interval=0.0, sleep=lambda s: None, clock=clock or _Clock()
        )

    @respx.mock
    def test_ends_on_the_ready_line_even_while_the_pod_runs_on(self):
        respx.get(self.LOGS_URL).mock(return_value=_log_response("Downloading", "ACE_STEP_WEIGHTS_READY"))
        status = respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "RUNNING"}))

        assert self._wait() == ("ready", "ACE_STEP_WEIGHTS_READY")
        assert not status.called

    @respx.mock
    def test_ends_on_the_failure_line(self):
        respx.get(self.LOGS_URL).mock(return_value=_log_response("ACE_STEP_WEIGHTS_FAILED: download of x failed"))
        assert self._wait() == ("failed", "ACE_STEP_WEIGHTS_FAILED: download of x failed")

    @respx.mock
    def test_reads_the_container_log_and_resumes_after_the_last_line_seen(self):
        logs = respx.get(self.LOGS_URL).mock(
            side_effect=[_log_response("Downloading main model"), _log_response("ACE_STEP_WEIGHTS_READY")]
        )
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "RUNNING"}))

        assert self._wait()[0] == "ready"
        first, second = logs.calls[0].request, logs.calls[1].request
        assert first.url.params["source"] == "container"
        assert "Last-Event-ID" not in first.headers
        assert second.headers["Last-Event-ID"] == "2026-12-24T15:40:00Z/000000000000"
        assert second.headers["Authorization"] == "Bearer rp-key"

    @respx.mock
    def test_times_out_when_neither_line_comes(self):
        respx.get(self.LOGS_URL).mock(return_value=_log_response("still downloading"))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "RUNNING"}))

        assert self._wait(timeout=10.0) == ("timeout", "")

    @respx.mock
    def test_a_log_that_never_stops_still_times_out(self):
        # A chatty download must not hold the wait past its deadline.
        respx.get(self.LOGS_URL).mock(return_value=_log_response(*[f"progress {i}" for i in range(50)]))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "RUNNING"}))

        assert self._wait(timeout=10.0) == ("timeout", "")

    @respx.mock
    def test_an_unreadable_log_falls_back_to_status_checks(self, capsys):
        respx.get(self.LOGS_URL).mock(return_value=httpx.Response(404, json={"title": "Not Found", "status": 404}))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "ERROR"}))

        assert self._wait() == ("failed", "pod status ERROR")
        assert "pod log not readable yet" in capsys.readouterr().out

    @respx.mock
    def test_a_pod_that_stopped_is_read_once_more_before_giving_up(self):
        respx.get(self.LOGS_URL).mock(side_effect=[_log_response("working"), _log_response("ACE_STEP_WEIGHTS_READY")])
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "EXITED"}))

        assert self._wait()[0] == "ready"

    @respx.mock
    def test_a_pod_that_stopped_without_either_line_has_ended(self):
        respx.get(self.LOGS_URL).mock(return_value=_log_response("working"))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "EXITED"}))

        assert self._wait() == ("ended", "EXITED")


CATALOG_GPUS_URL = f"{REST_BASE}/catalog/gpus"
CATALOG_CPUS_URL = f"{REST_BASE}/catalog/cpus"
OUT_OF_STOCK = {
    "title": "Bad Request",
    "status": 400,
    "detail": "There are no longer any instances available with the requested specifications.",
}


def _gpu(gpu_id, price, stock="HIGH", center="EU-RO-1"):
    return {
        "id": gpu_id,
        "price": {"secure": price, "community": price},
        "dataCenters": [{"id": center, "availability": stock}],
    }


def _cpu(cpu_id, per_vcpu, stock="HIGH", center="EU-RO-1", vcpu=(2, 32), disk_per_vcpu=10):
    return {
        "id": cpu_id,
        "vcpu": {"min": vcpu[0], "max": vcpu[1]},
        "maxContainerDiskGbPerVcpu": disk_per_vcpu,
        "price": {"securePerVcpu": per_vcpu},
        "dataCenters": [{"id": center, "availability": stock}],
    }


class TestDownloadPodOptions:
    def test_cheapest_first_across_cpu_and_gpu_types(self):
        options = rp.download_pod_options(
            [_gpu("NVIDIA GeForce RTX 4090", 0.69), _gpu("NVIDIA RTX A4000", 0.25)],
            [_cpu("cpu3c", 0.04)],
            "EU-RO-1",
            50,
        )
        # The CPU flavor needs 8 vCPUs for 50 GB of disk at 10 GB each (a power of two): 0.32/hour.
        assert [(o["label"], round(o["usd_per_hour"], 2)) for o in options] == [
            ("GPU NVIDIA RTX A4000", 0.25),
            ("CPU cpu3c x8", 0.32),
            ("GPU NVIDIA GeForce RTX 4090", 0.69),
        ]
        assert options[1]["compute"] == {"cpu": {"id": "cpu3c", "vcpuCount": 8}}
        assert options[0]["compute"] == {"gpu": {"id": "NVIDIA RTX A4000", "count": 1}}

    @pytest.mark.parametrize("stock", ["NONE", "none", "", None])
    def test_a_type_with_no_stock_there_is_left_out(self, stock):
        assert (
            rp.download_pod_options([_gpu("g", 0.2, stock=stock)], [_cpu("c", 0.04, stock=stock)], "EU-RO-1", 50) == []
        )

    def test_a_type_free_only_in_another_data_center_is_left_out(self):
        options = rp.download_pod_options([_gpu("g", 0.2, center="US-KS-2")], [], "EU-RO-1", 50)
        assert options == []

    def test_a_cpu_flavor_that_cannot_hold_the_disk_is_left_out(self):
        assert rp.download_pod_options([], [_cpu("c", 0.04, vcpu=(2, 4))], "EU-RO-1", 50) == []

    def test_the_cpu_body_has_no_gpu(self):
        payload = rp.build_download_pod_payload(
            volume_id="v",
            image="img",
            gpu_type="ignored",
            download_cmd=["bash"],
            name="n",
            data_center_id="CA-MTL-1",
            compute={"cpu": {"id": "cpu3c", "vcpuCount": 8}},
        )
        assert payload["cpu"] == {"id": "cpu3c", "vcpuCount": 8}
        assert "gpu" not in payload


class TestAnyPod:
    def _catalog(self, gpus, cpus):
        respx.get(CATALOG_GPUS_URL).mock(return_value=httpx.Response(200, json={"gpus": gpus}))
        respx.get(CATALOG_CPUS_URL).mock(return_value=httpx.Response(200, json={"cpus": cpus}))

    def _ready_pod(self, pod_id="pod-1"):
        respx.get(f"{PODS_URL}/{pod_id}/logs").mock(return_value=_log_response("ACE_STEP_WEIGHTS_READY"))
        respx.get(f"{PODS_URL}/{pod_id}").mock(
            return_value=httpx.Response(200, json={"id": pod_id, "status": "RUNNING"})
        )
        return respx.delete(f"{PODS_URL}/{pod_id}").mock(return_value=httpx.Response(204))

    @respx.mock
    def test_moves_to_the_next_cheapest_type_when_one_has_just_gone(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        self._catalog([_gpu("NVIDIA RTX A4000", 0.25)], [_cpu("cpu3c", 0.04)])
        create = respx.post(PODS_URL).mock(
            side_effect=[httpx.Response(400, json=OUT_OF_STOCK), httpx.Response(201, json={"id": "pod-1"})]
        )
        terminate = self._ready_pod()

        rc = _run(_client(), any_pod=True, max_cost_usd=0.10, timeout=900.0)

        assert rc == 0
        bodies = [json.loads(c.request.content) for c in create.calls]
        assert bodies[0]["gpu"] == {"id": "NVIDIA RTX A4000", "count": 1}
        assert bodies[1]["cpu"] == {"id": "cpu3c", "vcpuCount": 8} and "gpu" not in bodies[1]
        assert terminate.called
        assert "Download pod type: CPU cpu3c x8" in capsys.readouterr().out

    @respx.mock
    def test_never_tries_a_type_whose_price_for_the_timeout_passes_the_cap(self, capsys):
        # 0.10 USD over 900 s allows 0.40/hour: the 4090 at 0.69 is never tried, so nothing is created.
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        self._catalog([_gpu("NVIDIA GeForce RTX 4090", 0.69)], [])
        create = respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))

        rc = _run(_client(), any_pod=True, max_cost_usd=0.10, timeout=900.0)

        assert rc == 1
        assert not create.called
        assert "no pod type is free" in capsys.readouterr().err

    @respx.mock
    def test_another_refusal_stops_instead_of_trying_more_types(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        self._catalog([_gpu("a", 0.2), _gpu("b", 0.3)], [])
        create = respx.post(PODS_URL).mock(
            return_value=httpx.Response(422, json={"title": "Unprocessable Entity", "status": 422, "detail": "bad"})
        )

        with pytest.raises(rp.RunPodRestError, match="422"):
            _run(_client(), any_pod=True, max_cost_usd=0.10, timeout=900.0)
        assert create.call_count == 1

    @respx.mock
    def test_out_of_stock_on_the_last_type_fails(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        self._catalog([_gpu("a", 0.2)], [])
        respx.post(PODS_URL).mock(return_value=httpx.Response(400, json=OUT_OF_STOCK))

        with pytest.raises(rp.RunPodRestError, match="instances available"):
            _run(_client(), any_pod=True, max_cost_usd=0.10, timeout=900.0)

    def test_needs_a_cost_cap(self, capsys):
        # Refused before any call: there is no mock, so a call would fail the test.
        assert _run(_client(), any_pod=True, max_cost_usd=None) == 2
        assert "--max-cost-usd" in capsys.readouterr().err

    def test_the_cli_flags(self):
        args = rp.parse_args(["--any-pod", "--max-cost-usd", "0.10"])
        assert args.any_pod is True and args.max_cost_usd == 0.10
        assert rp.parse_args([]).any_pod is False


class _ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _SlowPodClient:
    """A pod that runs on with a quiet log; each call spends the time it is allowed, as a stalled network would."""

    def __init__(self, clock: _ManualClock, status_error_at_deadline: bool = False) -> None:
        self.clock = clock
        self.status_timeouts: list[float] = []
        self.log_timeouts: list[tuple[float, float]] = []
        self.status_error_at_deadline = status_error_at_deadline

    def pod_log_lines(self, pod_id, last_event_id=None, read_timeout=30.0, request_timeout=None):
        self.log_timeouts.append((read_timeout, request_timeout))
        self.clock.now += read_timeout  # quiet until the read timeout
        return iter(())

    def get_pod(self, pod_id, timeout=None):
        self.status_timeouts.append(timeout)
        self.clock.now += timeout  # answers only at its limit
        if self.status_error_at_deadline:
            raise rp.RunPodRestError("RunPod API GET /pods/pod-1 failed: ReadTimeout")
        return {"status": "RUNNING"}


class TestWaitIsAHardLimit:
    """The cost cap is priced on --timeout, so nothing in the wait may run past it."""

    def _wait(self, client, clock, timeout, poll_interval, sleeps):
        def sleep(seconds):
            sleeps.append(seconds)
            clock.now += seconds

        return rp.wait_for_download(
            client, "pod-1", timeout=timeout, poll_interval=poll_interval, sleep=sleep, clock=clock
        )

    def test_no_read_check_or_sleep_runs_past_the_deadline(self):
        clock = _ManualClock()
        client = _SlowPodClient(clock)
        sleeps: list[float] = []

        # The thread's example: a 5 s limit with the default 15 s polling.
        assert self._wait(client, clock, timeout=5.0, poll_interval=15.0, sleeps=sleeps) == ("timeout", "")
        assert clock.now <= 5.0
        assert all(s >= 0 for s in sleeps)

    def test_each_call_gets_at_most_the_time_left(self):
        clock = _ManualClock()
        client = _SlowPodClient(clock)
        clock.now = 0.0

        self._wait(client, clock, timeout=40.0, poll_interval=15.0, sleeps=[])
        # Log read first (read timeout 30, the cap), then a status check with the 10 s left.
        assert client.log_timeouts[0] == (30.0, 40.0)
        assert client.status_timeouts[0] == pytest.approx(10.0)
        assert clock.now <= 40.0

    def test_a_status_check_cut_off_at_the_deadline_is_a_timeout(self):
        clock = _ManualClock()
        client = _SlowPodClient(clock, status_error_at_deadline=True)

        assert self._wait(client, clock, timeout=40.0, poll_interval=15.0, sleeps=[]) == ("timeout", "")

    def test_a_status_error_before_the_deadline_is_still_raised(self):
        clock = _ManualClock()

        class Refusing(_SlowPodClient):
            def get_pod(self, pod_id, timeout=None):
                raise rp.RunPodRestError("RunPod API GET /pods/pod-1 failed: HTTP 500: boom")

        with pytest.raises(rp.RunPodRestError, match="500"):
            self._wait(Refusing(clock), clock, timeout=40.0, poll_interval=15.0, sleeps=[])

    @respx.mock
    def test_the_status_request_carries_the_time_left_as_its_timeout(self, monkeypatch):
        seen = {}
        real = httpx.request

        def spy(method, url, **kwargs):
            seen["timeout"] = kwargs.get("timeout")
            return real(method, url, **kwargs)

        monkeypatch.setattr(rp.httpx, "request", spy)
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "RUNNING"}))
        _client().get_pod("pod-1", timeout=7.5)
        assert seen["timeout"] == 7.5
        _client().get_pod("pod-1")
        assert seen["timeout"] == 30.0
