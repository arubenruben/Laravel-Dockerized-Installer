"""Staging and production log to the container output, and Docker keeps a limited amount of it."""

import io
import logging
import shutil
import subprocess
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DEPLOY_STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
REQUIRED = {
    "APP_KEY": "base64:abc", "APP_URL": "https://app.example.com", "DB_PASSWORD": "x",
    "DB_ROOT_PASSWORD": "x", "REDIS_PASSWORD": "x",
    "MAIL_HOST": "smtp.example.com",
    "MAIL_PORT": "587",
    "MAIL_USERNAME": "mail-user",
    "MAIL_PASSWORD": "mail-secret",
    "MAIL_FROM_ADDRESS": "app@example.com",
}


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


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_laravel_logs_to_stderr_in_every_service_that_runs_it(client, stack):
    services = yaml.safe_load(_files(client, db="sqlite")[stack])["services"]

    for name in ("app", "worker", "scheduler"):
        assert services[name]["environment"]["LOG_CHANNEL"] == "${LOG_CHANNEL:-stderr}"
        # Staging also logs `debug`: that is the level Laravel writes its emails at.
        level = "info" if "prod" in stack else "debug"
        assert services[name]["environment"]["LOG_LEVEL"] == f"${{LOG_LEVEL:-{level}}}"


def test_development_keeps_laravels_log_file(client):
    assert "LOG_CHANNEL" not in _files(client, db="sqlite")["docker-compose.yml"]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
@pytest.mark.parametrize(
    "env, size, files",
    [({}, "10m", "5"), ({"CONTAINER_LOG_MAX_SIZE": "1m", "CONTAINER_LOG_MAX_FILES": "2"}, "1m", "2")],
)
@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_every_deployed_service_rotates_its_log(client, tmp_path, stack, env, size, files):
    (tmp_path / stack).write_text(_files(client, db="mysql", queue="redis")[stack])
    result = subprocess.run(
        ["docker", "compose", "-f", stack, "config"],
        cwd=tmp_path, env={**installer_service.os.environ, **REQUIRED, **env}, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    services = yaml.safe_load(result.stdout)["services"]
    assert set(services) == {"app", "worker", "scheduler", "db", "redis"}
    for name, service in services.items():
        assert service["logging"] == {"driver": "json-file", "options": {"max-size": size, "max-file": files}}, name


# ── Scheduled commands: Laravel runs them with ``> /dev/null 2>&1`` ──────────


def test_the_log_of_a_command_with_discarded_output_reaches_the_container(client, tmp_path):
    (tmp_path / "entrypoint.sh").write_text(_files(client, db="sqlite")["docker/prod.entrypoint.sh"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, content in {"su-exec": 'shift\nexec "$@"\n', "php": "", "find": "", "chown": ""}.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + content)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "public").mkdir()
    scheduler = """sh -c 'echo "error via $LOG_STDERR_STREAM" >&3; echo discarded >&2' > /dev/null 2>&1"""

    result = subprocess.run(
        ["sh", "entrypoint.sh", "sh", "-c", scheduler],
        cwd=tmp_path, env={"PATH": f"{bin_dir}:/bin:/usr/bin"}, capture_output=True, text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == "error via php://fd/3\n"


def _logging_config(tmp_path, content: str) -> str:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "logging.php").write_text(content)
    installer_service._configure_stderr_log_stream(tmp_path)
    return (tmp_path / "config" / "logging.php").read_text()


def test_the_stderr_channel_takes_its_stream_from_the_environment(tmp_path, caplog):
    patched = _logging_config(tmp_path, "'handler_with' => [\n    'stream' => 'php://stderr',\n],\n")

    assert patched == "'handler_with' => [\n    'stream' => env('LOG_STDERR_STREAM', 'php://stderr'),\n],\n"
    assert _logging_config(tmp_path, patched) == patched
    assert not caplog.records


def test_an_unknown_logging_config_is_logged(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        assert _logging_config(tmp_path, "<?php return [];\n") == "<?php return [];\n"

    assert "config/logging.php" in caplog.text


def test_nginx_logs_to_the_container_output_without_the_healthcheck(client):
    vhost = _files(client, db="sqlite")["docker/nginx.conf"]

    assert "    access_log /dev/stdout main if=$log_request;\n" in vhost
    assert "    error_log /dev/stderr warn;\n" in vhost
    # Only a successful healthcheck is left out: a failing /up is worth a line.
    log_request = vhost.split('map "$request_uri $status" $log_request {')[1].split("}")[0]
    assert log_request.split() == ['"/up', '200"', "0;", "default", "1;"]


def test_php_fpm_does_not_log_the_same_requests_again(client):
    files = _files(client, db="sqlite")

    assert "\naccess.log = /dev/null\n" in files["docker/php/fpm.conf"]
    assert "COPY docker/php/fpm.conf /usr/local/etc/php-fpm.d/zzz-app.conf\n" in files["Dockerfile"]


@pytest.mark.parametrize(
    "params, services",
    [({"queue": "redis"}, "app worker scheduler"), ({"queue": "sync", "scheduler": "false"}, "app")],
)
def test_the_readme_shows_how_to_follow_the_logs(client, params, services):
    section = _files(client, db="sqlite", **params)["README.md"].split("\n## Logs\n")[1].split("\n## ")[0]

    assert f"docker-compose.prod.yml logs -f {services}\n```" in section
