"""What the commands of a generation, and so the packages in it, know about the server."""

import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service


@pytest.fixture
def environments(monkeypatch, tmp_path) -> list[dict[str, str]]:
    """The environment of every command that a generation runs."""
    seen = []

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        seen.append(env)
        assert Path(env["HOME"]).is_dir() and env["TMPDIR"] == env["HOME"]
        if cmd[:2] == ["composer", "create-project"]:
            project = Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    return seen


def test_a_secret_of_the_server_does_not_reach_the_commands(environments, monkeypatch):
    for name in ("HF_TOKEN", "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "SOME_AI_TOOL"):
        monkeypatch.setenv(name, "secret")

    assert TestClient(app).get("/v2/new-inertia").status_code == 200
    assert environments
    for env in environments:
        assert "secret" not in env.values()


@pytest.mark.parametrize(
    "name",
    ["PATH", "LC_ALL", "https_proxy", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "COMPOSER_AUTH", "npm_config_registry"],
)
def test_what_the_commands_need_reaches_them(environments, monkeypatch, tmp_path, name):
    value = str(tmp_path)
    monkeypatch.setenv(name, value)

    assert installer_service._build_env()[name] == value


def test_each_generation_has_a_home_of_its_own(environments):
    client = TestClient(app)
    homes = []
    for _ in range(2):
        environments.clear()
        client.get("/v2/new-inertia", params={"app_name": "home"})
        homes.append({env["HOME"] for env in environments})

    assert all(len(home) == 1 for home in homes) and homes[0] != homes[1]
    assert str(Path.home()) not in homes[0] | homes[1]
    assert not any(Path(home).exists() for home in homes[0] | homes[1])


def test_the_home_of_a_generation_is_not_in_the_archive(environments):
    response = TestClient(app).get("/v2/new-inertia")
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert not any(".home" in name for name in names)


def test_a_command_really_gets_that_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_TOKEN", "secret")

    installer_service._run(
        [sys.executable, "-c", "import os; open('seen', 'w').write(' '.join(os.environ))"],
        cwd=tmp_path, env=installer_service._build_env(), timeout=10,
    )
    assert "HF_TOKEN" not in (tmp_path / "seen").read_text()
