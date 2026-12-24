"""
The Laravel version list against a GitHub that fails, recovers, or asks for a token.

Only ``/v1/release`` needs the list: the API has to start, and stay up, without it.
"""

import asyncio
import io
import json
import os
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from main import app
from services import github_service, installer_service

REAL_CLIENT = httpx.AsyncClient


class GitHub:
    """Answers for api.github.com; ``status`` (``None`` for unreachable) can change between requests."""

    def __init__(self):
        self.status: int | None = 200
        self.versions = ["v12.1.0", "v12.0.0"]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status is None:
            raise httpx.ConnectError("unreachable", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "nope"})
        page = int(request.url.params["page"])
        return httpx.Response(200, json=[{"tag_name": v} for v in self.versions[(page - 1) * 100 : page * 100]])


@pytest.fixture
def github(monkeypatch, tmp_path):
    fake = GitHub()
    monkeypatch.setattr(
        github_service.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(fake), **kw)
    )
    monkeypatch.setattr(github_service, "_CACHE_FILE", str(tmp_path / "versions.json"))
    monkeypatch.setattr(github_service, "_version_enum", None)
    monkeypatch.setattr(app, "openapi_schema", None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return fake


def _available() -> list[str]:
    enum = github_service.get_version_enum()
    return [] if enum is None else [entry.value for entry in enum]


def _wait_for(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _release(client: TestClient, version: str = "v12.0.0") -> httpx.Response:
    return client.get("/v1/release", params={"version": version, "db": "mysql"})


# ── The API without GitHub ───────────────────────────────────────────────────


@pytest.mark.parametrize("status", [None, 403, 429, 500])
def test_the_api_starts_and_generates_projects_while_github_fails(github, monkeypatch, status):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    github.status = status

    with TestClient(app) as client:
        _wait_for(lambda: github.requests)
        assert client.get("/health").json() == {"status": "healthy"}
        assert client.get("/v2/new-inertia", params={"app_name": "demo"}).status_code == 200
        assert _release(client).status_code == 503


def test_the_release_endpoint_recovers_without_a_restart(github, monkeypatch):
    async def fake_download(version: str) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            zf.writestr("laravel-12.0.0/composer.json", "{}")
        return buffer.getvalue()

    def version_schema() -> dict:
        spec = client.get("/openapi.json").json()
        return spec["paths"]["/v1/release"]["get"]["parameters"][0]["schema"]

    monkeypatch.setattr(github_service, "download_release_zip", fake_download)
    monkeypatch.setattr(github_service, "RETRY_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(github_service, "RETRY_MAX_SECONDS", 0.01)
    github.status = None

    with TestClient(app) as client:
        assert _release(client).status_code == 503
        assert "enum" not in version_schema()

        github.status = 200
        _wait_for(_available)

        assert _release(client).status_code == 200
        # The schema was already built without the list, so it has to be rebuilt.
        assert version_schema()["enum"] == github.versions


# ── The background refresh ───────────────────────────────────────────────────


def _delays(monkeypatch, count: int) -> list[float]:
    """Runs the refresher until it has slept ``count`` times, without waiting."""
    delays: list[float] = []

    async def fake_sleep(seconds):
        delays.append(seconds)
        if len(delays) == count:
            raise asyncio.CancelledError

    monkeypatch.setattr(github_service.asyncio, "sleep", fake_sleep)
    github_service.load_cached_versions()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(github_service.keep_versions_fresh(on_update=lambda: None))
    return delays


def test_failures_back_off_up_to_a_maximum(github, monkeypatch):
    github.status = 500
    delays = _delays(monkeypatch, 10)

    assert delays[:3] == [30, 60, 120]
    assert delays[-1] == github_service.RETRY_MAX_SECONDS == max(delays)


def test_a_fetched_list_is_refreshed_periodically(github, monkeypatch):
    assert _delays(monkeypatch, 2) == [github_service.CACHE_TTL_SECONDS] * 2
    assert len(github.requests) == 2


def _write_cache(age: float, content: str = '["v11.0.0"]') -> None:
    with open(github_service._CACHE_FILE, "w") as f:
        f.write(content)
    written = time.time() - age
    os.utime(github_service._CACHE_FILE, (written, written))


def test_a_recent_cache_is_used_without_asking_github(github, monkeypatch):
    _write_cache(age=3600)

    (delay,) = _delays(monkeypatch, 1)

    assert _available() == ["v11.0.0"] and not github.requests
    assert delay == pytest.approx(github_service.CACHE_TTL_SECONDS - 3600, abs=5)


def test_a_cache_older_than_the_ttl_is_fetched_again(github, monkeypatch):
    _write_cache(age=github_service.CACHE_TTL_SECONDS + 1)

    _delays(monkeypatch, 1)

    assert _available() == github.versions
    with open(github_service._CACHE_FILE) as f:
        assert json.load(f) == github.versions


def test_an_old_cache_is_kept_while_github_fails(github, monkeypatch):
    _write_cache(age=github_service.CACHE_TTL_SECONDS + 1)
    github.status = None

    _delays(monkeypatch, 3)

    assert _available() == ["v11.0.0"]


@pytest.mark.parametrize("content", ["", "{not json", '{"a": 1}', "[1, 2]", "[]"])
def test_a_damaged_cache_is_fetched_again(github, monkeypatch, content):
    _write_cache(age=0, content=content)

    _delays(monkeypatch, 1)

    assert _available() == github.versions


def test_an_empty_answer_does_not_replace_the_list(github, monkeypatch):
    _write_cache(age=github_service.CACHE_TTL_SECONDS + 1)
    github.versions = []

    _delays(monkeypatch, 1)

    assert _available() == ["v11.0.0"]


def test_every_page_is_read(github):
    github.versions = [f"v1.0.{n}" for n in range(250)]

    asyncio.run(github_service.refresh_versions())

    assert _available() == github.versions
    assert len(github.requests) == 3


# ── Authentication ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("token, expected", [("secret", "Bearer secret"), ("", None), (None, None)])
def test_the_token_is_sent_only_when_set(github, monkeypatch, token, expected):
    if token is not None:
        monkeypatch.setenv("GITHUB_TOKEN", token)

    asyncio.run(github_service.refresh_versions())

    assert github.requests[0].headers.get("Authorization") == expected
