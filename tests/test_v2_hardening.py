"""Container hardening: no privilege escalation, a private dev database, no version banners."""

import io
import shutil
import subprocess
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DEPLOY_STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
PORTS = {"postgres": 5432, "mariadb": 3306, "mysql": 3306}


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir(parents=True)
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return TestClient(app)


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.removeprefix("demo/"): archive.read(name).decode() for name in archive.namelist()}


@pytest.mark.parametrize("params", [{"db": "mysql", "queue": "redis"}, {"db": "postgres"}, {"db": "sqlite", "queue": "sync"}])
@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_no_deployed_service_can_gain_privileges(client, stack, params):
    services = yaml.safe_load(_files(client, **params)[stack])["services"]

    for name, service in services.items():
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert service["restart"] == "unless-stopped", name
        assert "image" in service, name
        # Root keeps what it needs to prepare the files and switch to another user.
        needed = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SETGID", "SETUID"}
        assert service["cap_drop"] == ["ALL"], name
        assert set(service["cap_add"]) == needed | ({"NET_BIND_SERVICE"} if name == "app" else set()), name


@pytest.mark.parametrize("db, port", PORTS.items())
def test_the_dev_database_listens_on_this_machine_only(client, db, port):
    files = _files(client, db=db)

    ports = yaml.safe_load(files["docker-compose.yml"])["services"]["db"]["ports"]
    assert ports == [f"127.0.0.1:${{DB_HOST_PORT:-{port}}}:{port}"]
    section = files["README.md"].split("\n### The database from your machine\n")[1].split("\n## ")[0]
    assert f"port {port}" in section and "DB_HOST_PORT" in section


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
@pytest.mark.parametrize("db, port", PORTS.items())
def test_the_dev_database_port_can_be_changed(client, tmp_path, db, port):
    (tmp_path / "docker-compose.yml").write_text(_files(client, db=db)["docker-compose.yml"])
    result = subprocess.run(
        ["docker", "compose", "config"],
        cwd=tmp_path, env={**installer_service.os.environ, "DB_HOST_PORT": "15000"}, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    published = yaml.safe_load(result.stdout)["services"]["db"]["ports"][0]
    assert (published["host_ip"], published["published"], published["target"]) == ("127.0.0.1", "15000", port)


def test_responses_do_not_tell_which_versions_run(client):
    files = _files(client, db="sqlite")

    assert "\n    server_tokens off;\n" in files["docker/nginx.conf"]
    assert "\nexpose_php = Off\n" in files["docker/php/app.ini"]
