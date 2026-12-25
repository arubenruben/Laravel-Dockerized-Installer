"""
What the two dev entrypoints have in common: ``docker/dev.entrypoint.sh`` (v2) and
``entrypoint.sh`` (v1).
"""

import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service

ENTRYPOINTS = [("v1", "entrypoint.sh"), ("v2", "docker/dev.entrypoint.sh")]
DBS = ["mysql", "postgres", "sqlite"]


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return TestClient(app)


def _read(client: TestClient, version: str, path: str, **params) -> str:
    response = client.get(f"/{version}/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    return zipfile.ZipFile(io.BytesIO(response.content)).read(f"demo/{path}").decode()


# ── The development server ───────────────────────────────────────────────────


@pytest.mark.parametrize("db", DBS)
@pytest.mark.parametrize("version, path", ENTRYPOINTS)
def test_web_requests_see_the_compose_environment(client, version, path, db):
    # `artisan serve` drops the container's environment without --no-reload.
    last_line = _read(client, version, path, db=db).rstrip().splitlines()[-1]

    assert last_line == "exec php artisan serve --host=0.0.0.0 --port=8000 --no-reload"


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_the_readme_says_which_value_wins(client, version):
    readme = _read(client, version, "README.md")
    section = readme.split("\n### Environment variables in development\n")[1].split("\n## ")[0]

    assert "wins over the same variable in `.env`" in section
