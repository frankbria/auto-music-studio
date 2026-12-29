"""Root pytest configuration and shared fixtures for the acemusic test suite."""

import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv

# Load .env.local for integration tests (ACEMUSIC_BASE_URL, ACESTEP_LOCAL_URL, etc.)
load_dotenv(Path(__file__).parent.parent / ".env.local", override=False)

# Strip the caller's color-forcing env vars (#520). Rich honours these even when
# writing to CliRunner's non-tty buffer, injecting ANSI escapes that break the
# substring assertions in the CLI tests. This must run at conftest import time:
# acemusic.cli builds its Console at module import, which latches the setting,
# so an autouse fixture would already be too late.
for _color_var in ("FORCE_COLOR", "CLICOLOR_FORCE"):
    os.environ.pop(_color_var, None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _server_healthy(url: str, timeout: float = 3.0) -> bool:
    """Return True if the ACE-Step server is responding at /health."""
    try:
        resp = httpx.get(f"{url}/health", timeout=timeout)
        return resp.status_code == 200
    except Exception:
        return False


def _server_auth_ok(url: str, api_key: str, timeout: float = 3.0) -> bool:
    """Return True if /v1/stats accepts the given API key (or no key if empty)."""
    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        resp = httpx.get(f"{url}/v1/stats", headers=headers, timeout=timeout)
        return resp.status_code == 200
    except Exception:
        return False


def _queue_size(url: str, api_key: str, timeout: float = 3.0) -> int:
    """Return the number of queued jobs on the server, or -1 on failure."""
    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        resp = httpx.get(f"{url}/v1/stats", headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp.json().get("data", {}).get("queue_size", 0)
    except Exception:
        return -1


# ---------------------------------------------------------------------------
# Session-scoped server lifecycle
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def ace_server():
    """Ensure an ACE-Step server is running for integration tests.

    Resolution order:
    1. If already healthy on ACESTEP_LOCAL_URL → use as-is, don't stop on teardown.
    2. If ACESTEP_API_CMD is set → start the server, wait until healthy, stop on teardown.
    3. Otherwise → skip the test.

    Environment variables (loaded from .env.local):
        ACESTEP_LOCAL_URL      Server URL (default: http://localhost:8001)
        ACESTEP_API_CMD        Path to the acestep-api binary
        ACESTEP_START_TIMEOUT  Seconds to wait for healthy (default: 300)
    """
    url = os.environ.get("ACESTEP_LOCAL_URL", "http://localhost:8001")

    api_key = os.environ.get("ACEMUSIC_API_KEY", "")

    # Case 1: already running and our key works
    if _server_healthy(url):
        if not _server_auth_ok(url, api_key):
            pytest.skip(
                f"ACE-Step server at {url} is running but rejects ACEMUSIC_API_KEY. "
                "Update ACEMUSIC_API_KEY in .env.local to match the server's key, "
                "or stop the server so the fixture can start a fresh one."
            )
        queued = _queue_size(url, api_key)
        if queued > 0:
            pytest.skip(
                f"ACE-Step server at {url} has {queued} queued job(s) from a previous run. "
                "Stop the server to let the fixture start a clean one: "
                f"kill $(lsof -ti:{url.split(':')[-1]})"
            )
        yield url
        return

    # Case 2: start it
    cmd = os.environ.get("ACESTEP_API_CMD")
    if not cmd:
        pytest.skip(
            f"ACE-Step server not running at {url} and ACESTEP_API_CMD is not set. "
            "Set ACESTEP_API_CMD in .env.local to enable auto-start."
        )

    timeout = int(os.environ.get("ACESTEP_START_TIMEOUT", "300"))
    # Start with the same key acemusic uses so auth aligns.
    # Do NOT pass --api-key: ACE-Step reads ACESTEP_API_KEY at module import
    # (before main() runs), so the --api-key flag has no effect on _api_key.
    # Instead, set ACESTEP_API_KEY in the subprocess env directly.
    # If api_key is empty we strip it entirely so _api_key stays None (auth disabled).
    #
    # The server inherits the full environment (including ACESTEP_INIT_LLM) via the
    # copy below. On < 16GB GPUs set ACESTEP_INIT_LLM=false in .env.local so the
    # auto-started server runs DiT-only; otherwise the LLM auto-enables and every
    # generation fails with "Insufficient KV cache" (see model-deployment.md 2.4.1).
    server_env = os.environ.copy()
    if api_key:
        server_env["ACESTEP_API_KEY"] = api_key
    else:
        server_env.pop("ACESTEP_API_KEY", None)
    cmd_args = [cmd]
    proc = subprocess.Popen(
        cmd_args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=server_env,
    )
    print(f"\n[ace_server] Starting ACE-Step server (pid={proc.pid}), waiting up to {timeout}s…")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"ACE-Step server process exited unexpectedly (rc={proc.returncode})")
        if _server_healthy(url):
            print(f"[ace_server] Server healthy at {url}")
            break
        time.sleep(3)
    else:
        proc.terminate()
        proc.wait(timeout=10)
        pytest.fail(f"ACE-Step server did not become healthy within {timeout}s at {url}")

    yield url

    print(f"\n[ace_server] Stopping ACE-Step server (pid {proc.pid})")
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


# ---------------------------------------------------------------------------
# Per-test integration URL (depends on the session server)
# ---------------------------------------------------------------------------


@pytest.fixture
def integration_url(ace_server, monkeypatch) -> str:
    """Return the ACE-Step server URL, guaranteed healthy.

    Sets ACEMUSIC_BASE_URL via monkeypatch so load_config() routes requests to
    the local server. Tests should also pass env={"ACEMUSIC_BASE_URL": integration_url}
    to runner.invoke() as a second layer of isolation.
    """
    monkeypatch.setenv("ACEMUSIC_BASE_URL", ace_server)
    return ace_server


# ---------------------------------------------------------------------------
# General fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def app_config():
    """Minimal application configuration fixture."""
    return {}


# ---------------------------------------------------------------------------
# MongoDB fixtures (US-8.2) — local-only, isolated throwaway database
# ---------------------------------------------------------------------------

LOCAL_MONGO_HOSTS = ("localhost", "127.0.0.1", "::1", "mongo", "mongodb")


def _mongo_test_url() -> str:
    """Local MongoDB URL for tests. Overridable only with another LOCAL url."""
    return os.environ.get("ACEMUSIC_TEST_MONGODB_URL", "mongodb://localhost:27017")


def mongodb_uri_hosts(url: str) -> list[str]:
    """Return every host listed in a MongoDB URI (handles replica-set lists)."""
    from pymongo.uri_parser import parse_uri

    try:
        nodelist = parse_uri(url, warn=True)["nodelist"]
        return [host for host, _port in nodelist]
    except Exception:
        from urllib.parse import urlparse

        return [urlparse(url).hostname]


def _assert_local(url: str) -> None:
    """Hard guard: tests must never run against a remote/Atlas cluster.

    Rejects ``mongodb+srv://`` (SRV resolves to a remote cluster) and requires
    *every* host in a multi-host/replica-set URI to be local — checking only the
    first host would let ``mongodb://localhost,prod.example.com/`` slip through
    and have teardown drop a remote database.
    """
    if url.startswith("mongodb+srv://"):
        raise RuntimeError(
            "Refusing to run integration tests against a mongodb+srv:// (SRV/Atlas) URL. "
            "Set ACEMUSIC_TEST_MONGODB_URL to a local mongodb:// URL."
        )
    remote = [h for h in mongodb_uri_hosts(url) if h not in LOCAL_MONGO_HOSTS]
    if remote:
        raise RuntimeError(
            f"Refusing to run integration tests against non-local MongoDB host(s) {remote!r}. "
            "Tests only run against a local MongoDB; set ACEMUSIC_TEST_MONGODB_URL to a local URL."
        )


async def _mongo_available(url: str) -> bool:
    from pymongo import AsyncMongoClient

    try:
        client = AsyncMongoClient(url, serverSelectionTimeoutMS=2000)
        await client.admin.command("ping")
        await client.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def _test_db_name():
    """One database per session (#599): Beanie builds its collections and indexes once, not per test.

    Dropped at session end; ``mongo_settings`` empties it between tests.
    """
    import uuid

    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    name = f"acemusic_test_{uuid.uuid4().hex[:8]}"
    yield name
    url = _mongo_test_url()
    _assert_local(url)
    client = MongoClient(url, serverSelectionTimeoutMS=2000)
    try:
        client.drop_database(name)
    except PyMongoError:
        pass
    finally:
        client.close()


@pytest.fixture(autouse=True)
def _paid_extras_available(monkeypatch):
    """The stems, MIDI, cover-art and mastering suites run on doubles, without the libraries or provider keys.

    The "coming soon" refusals for a deployment that lacks them have their own tests (test_paid_extras_availability.py).
    """
    from acemusic.api.services import availability

    monkeypatch.setattr(availability, "stems_available", lambda settings=None: True)
    monkeypatch.setattr(availability, "midi_available", lambda settings=None: True)
    monkeypatch.setattr(availability, "artwork_available", lambda settings: True)
    monkeypatch.setattr(availability, "mastering_available", lambda settings, service: True)


@pytest.fixture
async def mongo_settings(_test_db_name):
    """ApiSettings pointed at the session's isolated local test database.

    ``_env_file=None`` ensures a real ``.env`` (which may hold an Atlas URL) is
    never read here, so tests cannot touch the production cluster.

    Teardown deletes every document, so no test sees another's rows. It lives here rather
    than in ``mongo_db`` because some tests reach the database only through the app's own
    lifespan.
    """
    from pymongo import AsyncMongoClient
    from pymongo.errors import ServerSelectionTimeoutError

    from acemusic.api.settings import ApiSettings

    url = _mongo_test_url()
    _assert_local(url)
    # #341: suites drive one user through many requests a minute; the limits have their own tests.
    yield ApiSettings(
        _env_file=None,
        mongodb_url=url,
        mongodb_db_name=_test_db_name,
        rate_limit_reads_per_minute=100_000,
        rate_limit_writes_per_minute=100_000,
        rate_limit_generations_per_minute=100_000,
        # The editing tools' and voices' own suites exercise them; the "coming soon" refusal has its own tests.
        editing_tools_enabled=True,
    )
    client = AsyncMongoClient(url, serverSelectionTimeoutMS=2000)
    try:
        db = client[_test_db_name]
        for collection in await db.list_collection_names():
            if not collection.startswith("system."):
                await db[collection].delete_many({})
    except ServerSelectionTimeoutError:
        pass  # no server, so nothing was written; any other failure must not leave rows for the next test
    finally:
        await client.close()


@pytest.fixture
async def mongo_db(mongo_settings):
    """Initialize the DB/Beanie against the isolated test database.

    Yields the ``acemusic.api.database`` module and closes the client on teardown.
    Skips if no local MongoDB is reachable.
    """
    from acemusic.api import database

    if not await _mongo_available(mongo_settings.mongodb_url):
        pytest.skip(f"local MongoDB not available at {mongo_settings.mongodb_url}")

    client = await database.init_db(mongo_settings)
    try:
        yield database
    finally:
        await database.close_db(client)


# ---------------------------------------------------------------------------
# Audio test helpers (shared across audio-related test modules)
# ---------------------------------------------------------------------------


@pytest.fixture
def write_tone():
    """Return a callable that writes a stereo sine-wave WAV to a path.

    Signature: write_tone(path, frequency=440.0, duration_s=1.0,
                          sample_rate=44100, amplitude=0.3)
    """
    import numpy as np
    import soundfile as sf

    def _writer(
        path,
        frequency: float = 440.0,
        duration_s: float = 1.0,
        sample_rate: int = 44100,
        amplitude: float = 0.3,
    ):
        t = np.linspace(0, duration_s, int(sample_rate * duration_s), endpoint=False)
        mono = (amplitude * np.sin(2 * np.pi * frequency * t)).astype(np.float32)
        stereo = np.column_stack([mono, mono])
        sf.write(str(path), stereo, sample_rate)

    return _writer


# ---------------------------------------------------------------------------
# Test users (#423) — the tier a test needs is stated, not inherited
# ---------------------------------------------------------------------------


@pytest.fixture
async def free_user(mongo_db):
    """What a real signup gets. Reach for this unless the endpoint under test is Pro-gated."""
    from tests.users import make_user

    return await make_user("free@example.com")


@pytest.fixture
async def pro_user(mongo_db):
    """A subscriber. Use it only for behaviour *behind* a gate; the gate itself is tested as free."""
    from acemusic.api.services.tiers import PRO
    from tests.users import make_user

    return await make_user("pro@example.com", tier=PRO)
