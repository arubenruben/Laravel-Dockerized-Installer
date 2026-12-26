"""How many projects are generated at once, per client and hour, and for how long."""

import asyncio
import io
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from dto.router import v2
from main import app
from services import generation_limits, installer_service
from services.generation_limits import GenerationLimiter

PATH = "/v2/new-inertia"


@pytest.fixture
def limits(monkeypatch):
    """Set the limits for one test, with a generator that does nothing."""

    async def build(context, templates=None):
        return io.BytesIO(b"zip")

    monkeypatch.setattr(v2, "build_inertia_project_zip", build)

    def set_limits(*, concurrent=2, per_hour=5):
        monkeypatch.setattr(generation_limits, "limiter", GenerationLimiter(concurrent=concurrent, per_hour=per_hour))

    return set_limits


# ── At once ──────────────────────────────────────────────────────────────────


def test_a_request_past_the_concurrent_limit_is_told_to_come_back(limits, monkeypatch):
    limits(concurrent=1)
    started, finish = threading.Event(), threading.Event()

    async def slow_build(context, templates=None):
        started.set()
        await asyncio.to_thread(finish.wait, 10)
        return io.BytesIO(b"zip")

    monkeypatch.setattr(v2, "build_inertia_project_zip", slow_build)
    with TestClient(app) as client:
        answers = []
        first = threading.Thread(target=lambda: answers.append(client.get(PATH)))
        first.start()
        assert started.wait(10)

        busy = client.get(PATH)
        assert busy.status_code == 503
        assert int(busy.headers["retry-after"]) > 0
        # Everything else keeps working meanwhile.
        assert client.get("/health").status_code == 200

        finish.set()
        first.join(10)
        assert answers[0].status_code == 200
        assert client.get("/v2/new-inertia").status_code == 200


def test_a_failed_generation_gives_its_place_back(limits, monkeypatch):
    limits(concurrent=1)

    failures = [RuntimeError("npm failed")]

    async def build_that_fails_once(context, templates=None):
        if failures:
            raise failures.pop()
        return io.BytesIO(b"zip")

    monkeypatch.setattr(v2, "build_inertia_project_zip", build_that_fails_once)
    client = TestClient(app)

    assert client.get(PATH).status_code == 500
    assert client.get("/v2/new-inertia").status_code == 200


# ── Per client ───────────────────────────────────────────────────────────────


def test_a_client_gets_a_number_of_generations_per_hour(limits, monkeypatch):
    limits(per_hour=2)
    now = time.monotonic()
    monkeypatch.setattr(generation_limits.time, "monotonic", lambda: now)
    client = TestClient(app)

    assert [client.get(PATH).status_code for _ in range(2)] == [200, 200]
    now += 600
    refused = client.get("/v2/new-inertia")
    assert refused.status_code == 429
    assert 3000 <= int(refused.headers["retry-after"]) <= 3001  # an hour after the first one

    for path in ("/health", "/docs", "/openapi.json"):
        assert client.get(path).status_code == 200, path
    assert TestClient(app, client=("203.0.113.9", 1)).get("/v2/new-inertia").status_code == 200

    now += 3001
    assert client.get("/v2/new-inertia").status_code == 200


def test_a_request_that_generates_nothing_does_not_count(limits, monkeypatch):
    limits(per_hour=1)
    client = TestClient(app)

    assert client.get("/v2/new-inertia", params={"php_version": "8.4.1"}).status_code == 422
    monkeypatch.setattr(generation_limits.limiter, "_running", 2)
    assert client.get("/v2/new-inertia").status_code == 503
    monkeypatch.setattr(generation_limits.limiter, "_running", 0)
    assert client.get("/v2/new-inertia").status_code == 200


def test_zero_turns_the_hourly_limit_off(limits):
    limits(per_hour=0)
    client = TestClient(app)

    assert {client.get("/v2/new-inertia").status_code for _ in range(20)} == {200}


@pytest.mark.parametrize(
    "trusted, statuses",
    [
        # Two visitors behind the trusted proxy each have their own limit.
        ("10.0.0.0/8", [200, 200, 429]),
        # The header of anybody else is ignored, so inventing addresses doesn't help.
        ("127.0.0.1", [200, 429, 429]),
    ],
)
def test_only_a_trusted_proxy_can_say_who_the_client_is(limits, trusted, statuses):
    limits(per_hour=1)
    client = TestClient(ProxyHeadersMiddleware(app, trusted_hosts=trusted), client=("10.1.2.3", 1))

    answers = [
        client.get("/v2/new-inertia", headers={"X-Forwarded-For": address}).status_code
        for address in ("203.0.113.1", "203.0.113.2", "198.51.100.7, 203.0.113.2")
    ]
    assert answers == statuses


def test_an_ipv6_client_is_counted_by_its_network(limits):
    limits(per_hour=1)

    statuses = [
        TestClient(app, client=(address, 1)).get("/v2/new-inertia").status_code
        for address in ("2001:db8:1:1::1", "2001:db8:1:1::2", "2001:db8:1:2::1", "::ffff:203.0.113.5", "203.0.113.5")
    ]
    assert statuses == [200, 429, 200, 200, 429]


def test_clients_are_forgotten_after_an_hour(limits, monkeypatch):
    limits(per_hour=1)
    now = time.monotonic()
    monkeypatch.setattr(generation_limits.time, "monotonic", lambda: now)
    TestClient(app, client=("203.0.113.1", 1)).get("/v2/new-inertia")
    now += 3601
    TestClient(app, client=("203.0.113.2", 1)).get("/v2/new-inertia")

    assert list(generation_limits.limiter._started) == ["203.0.113.2"]


# ── Settings ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, value", [(None, 2), ("", 2), ("7", 7)])
def test_a_setting_comes_from_the_environment(monkeypatch, raw, value):
    monkeypatch.delenv("MAX_CONCURRENT_BUILDS", raising=False)
    if raw is not None:
        monkeypatch.setenv("MAX_CONCURRENT_BUILDS", raw)

    assert generation_limits._setting("MAX_CONCURRENT_BUILDS", 2, 1) == value


def test_only_the_space_has_an_hourly_limit_by_default():
    root = Path(__file__).parent.parent
    env = {name: value for name, value in os.environ.items() if name != "GENERATION_RATE_LIMIT"}
    show = "from services.generation_limits import limiter; print(limiter.per_hour, limiter.concurrent)"
    shown = subprocess.run([sys.executable, "-c", show], cwd=root / "api", env=env, capture_output=True, text=True)

    assert shown.stdout.split() == ["0", "2"], shown.stderr
    api, space = (root / "Dockerfile").read_text().split("\nFROM api AS space\n")
    assert "GENERATION_RATE_LIMIT" not in api and "\nENV GENERATION_RATE_LIMIT=5\n" in space


@pytest.mark.parametrize("raw", ["0", "-1", "two", "1.5"])
def test_a_wrong_setting_is_an_error_that_names_it(monkeypatch, raw):
    monkeypatch.setenv("MAX_CONCURRENT_BUILDS", raw)

    with pytest.raises(ValueError, match="MAX_CONCURRENT_BUILDS"):
        generation_limits._setting("MAX_CONCURRENT_BUILDS", 2, 1)


# ── Time ─────────────────────────────────────────────────────────────────────

# Starts a child that would run for a minute, writes down its process id, and waits for it.
PARENT = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open("child.pid", "w").write(str(child.pid))
child.wait()
"""


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(condition) -> bool:
    for _ in range(100):
        if condition():
            return True
        time.sleep(0.1)
    return False


def _wait_until_gone(pid: int) -> bool:
    return _wait_for(lambda: not _is_running(pid))


@pytest.mark.parametrize("timeout, generation_timeout", [(2, 60), (60, 2)], ids=["command timeout", "deadline"])
def test_past_the_time_limit_the_whole_process_tree_is_killed(tmp_path, monkeypatch, timeout, generation_timeout):
    monkeypatch.setattr(installer_service, "GENERATION_TIMEOUT", generation_timeout)

    def build(context, templates):
        installer_service._run([sys.executable, "-c", PARENT], cwd=tmp_path, env=dict(os.environ), timeout=timeout)

    monkeypatch.setattr(installer_service, "_build_inertia_project_zip_sync", build)
    response = TestClient(app).get("/v2/new-inertia")

    assert response.status_code == 500
    assert _wait_until_gone(int((tmp_path / "child.pid").read_text()))


def test_ctrl_c_reaches_the_commands(tmp_path):
    """A terminal sends it to the server's process group, so the commands have to be in there."""
    installer_service._run(
        [sys.executable, "-c", "import os; open('group', 'w').write(str(os.getpgid(0)))"],
        cwd=tmp_path, env=dict(os.environ), timeout=10,
    )
    assert int((tmp_path / "group").read_text()) == os.getpgid(0)


def test_no_command_starts_after_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(installer_service, "_deadline", installer_service.ContextVar("deadline", default=time.monotonic() - 1))

    with pytest.raises(subprocess.TimeoutExpired):
        installer_service._run(["touch", "started"], cwd=tmp_path, env=dict(os.environ), timeout=10)
    assert not (tmp_path / "started").exists()


@pytest.mark.parametrize("check, raises", [(True, True), (False, False)])
def test_a_failing_command_raises_only_when_checked(tmp_path, check, raises):
    command = [sys.executable, "-c", "raise SystemExit(3)"]
    if raises:
        with pytest.raises(subprocess.CalledProcessError):
            installer_service._run(command, cwd=tmp_path, env=dict(os.environ), timeout=10, check=check)
    else:
        installer_service._run(command, cwd=tmp_path, env=dict(os.environ), timeout=10, check=check)


# ── A client that leaves ─────────────────────────────────────────────────────


def test_the_commands_of_a_client_that_left_are_killed_and_its_place_is_free(tmp_path, monkeypatch):
    """With a real server and connection, because the test client never hangs up."""
    limiter = GenerationLimiter(concurrent=1, per_hour=0)
    monkeypatch.setattr(generation_limits, "limiter", limiter)

    def build(context, templates):
        installer_service._run([sys.executable, "-c", PARENT], cwd=tmp_path, env=dict(os.environ), timeout=60)

    monkeypatch.setattr(installer_service, "_build_inertia_project_zip_sync", build)
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    thread.start()
    try:
        with socket.create_connection(listener.getsockname()) as client:
            client.sendall(f"GET {PATH} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            assert _wait_for(lambda: (tmp_path / "child.pid").exists() and (tmp_path / "child.pid").read_text())
            child = int((tmp_path / "child.pid").read_text())
            assert limiter._running == 1 and _is_running(child)

        assert _wait_until_gone(child)
        assert _wait_for(lambda: limiter._running == 0)
    finally:
        server.should_exit = True
        thread.join(10)


def test_no_command_starts_for_a_client_that_left(tmp_path, monkeypatch):
    abandoned = threading.Event()
    abandoned.set()
    monkeypatch.setattr(installer_service, "_abandoned", installer_service.ContextVar("abandoned", default=abandoned))

    with pytest.raises(installer_service.GenerationAbandoned):
        installer_service._run(["touch", "started"], cwd=tmp_path, env=dict(os.environ), timeout=10)
    assert not (tmp_path / "started").exists()


# ── The answer ───────────────────────────────────────────────────────────────


def test_the_download_says_how_large_it_is(limits):
    limits()

    assert TestClient(app).get(PATH).headers["content-length"] == str(len(b"zip"))


@pytest.mark.parametrize("length, status", [(63, 200), (64, 422), (300, 422)])
def test_a_name_that_is_too_long_is_refused_and_not_counted(limits, length, status):
    limits(per_hour=1)
    client = TestClient(app)

    assert client.get(PATH, params={"app_name": "a" * length}).status_code == status
    assert bool(generation_limits.limiter._started) == (status == 200)
