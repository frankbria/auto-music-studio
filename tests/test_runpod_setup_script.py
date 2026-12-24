"""Tests for the standalone RunPod Network Volume setup script (US-11.5).

The script lives at ``scripts/runpod-setup.py`` (outside the ``acemusic`` package,
and the hyphen makes it non-importable by name), so it is loaded here via
``importlib`` from its file path. RunPod's management REST API is mocked with
respx — no real RunPod account, pod, or GPU is ever touched.
"""

import importlib.util
import json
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
    def test_provisions_volume_then_terminates_pod_without_deleting_volume(self, capsys):
        # Volume absent -> created; pod provisions, runs, exits; pod is terminated.
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([])))
        respx.post(VOLUMES_URL).mock(
            return_value=httpx.Response(201, json={"id": "vol-new", "name": "ace-step-models"})
        )
        create_pod = respx.post(PODS_URL).mock(
            return_value=httpx.Response(201, json={"id": "pod-1", "status": "PROVISIONING"})
        )
        get_pod_route = respx.get(f"{PODS_URL}/pod-1").mock(
            side_effect=[
                httpx.Response(200, json={"id": "pod-1", "status": "RUNNING"}),
                httpx.Response(200, json={"id": "pod-1", "status": "EXITED"}),
            ]
        )
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))
        # A volume-DELETE would violate "volume persists after the pod stops".
        volume_delete = respx.delete(f"{VOLUMES_URL}/vol-new").mock(return_value=httpx.Response(204))

        rc = _run(_client())

        assert rc == 0
        assert json.loads(create_pod.calls.last.request.content)["mounts"]["network"][0]["volumeId"] == "vol-new"
        assert get_pod_route.call_count == 2
        assert terminate_route.called
        # AC2: the volume is never deleted.
        assert not volume_delete.called
        out = capsys.readouterr().out
        assert "ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID=vol-new" in out

    @respx.mock
    def test_pod_error_status_fails_and_terminates_pod(self, capsys):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"id": "pod-1", "status": "ERROR"}))
        terminate_route = respx.delete(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(204))

        rc = _run(_client())

        assert rc == 1
        assert terminate_route.called
        captured = capsys.readouterr()
        assert "ERROR" in captured.err
        assert "ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID" not in captured.out

    @respx.mock
    def test_timeout_terminates_pod_and_fails(self):
        respx.get(VOLUMES_URL).mock(return_value=httpx.Response(200, json=_page([EXISTING_VOLUME])))
        respx.post(PODS_URL).mock(return_value=httpx.Response(201, json={"id": "pod-1"}))
        # Pod never reaches a terminal status -> wait times out.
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
        respx.get(f"{PODS_URL}/pod-1").mock(return_value=httpx.Response(200, json={"status": "EXITED"}))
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


class TestDownloadScript:
    """The one-shot download must leave the models on the volume, not the pod's own disk."""

    def test_links_ace_steps_checkpoints_onto_the_volume_before_starting(self):
        script = rp.build_download_script()
        link = script.index("ln -s /workspace/models/checkpoints checkpoints")
        assert link < script.index("uv run acestep-api")

    def test_names_each_model_by_its_ace_step_directory_in_slot_order(self):
        script = rp.build_download_script(["turbo", "base"])
        assert "export ACESTEP_CONFIG_PATH=acestep-v15-turbo;" in script
        assert "export ACESTEP_CONFIG_PATH2=acestep-v15-base;" in script
        assert "ACESTEP_CONFIG_PATH3" not in script

    def test_probes_readiness_without_curl(self):
        # The worker image installs git only; curl may be absent, which would fail every run after 30 minutes.
        assert "curl" not in rp.build_download_script()
        assert "urllib.request.urlopen('http://localhost:8001/v1/stats'" in rp.build_download_script()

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
