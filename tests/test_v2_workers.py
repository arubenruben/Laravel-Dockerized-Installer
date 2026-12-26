"""
Stopping, scaling and pointing the ``worker`` service at queues.
"""

import io
import json
import os
import re
import shutil
import subprocess
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DEPLOY_STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
STACKS = ["docker-compose.yml", *DEPLOY_STACKS]
WORKERS = [{"queue": "database"}, {"queue": "redis"}, {"queue": "redis", "horizon": "true"}]

# The supervisor ``horizon:install`` publishes, cut down to what the patch looks for.
HORIZON_CONFIG = """<?php

return [
    'defaults' => [
        'supervisor-1' => [
            'connection' => 'redis',
            'queue' => ['default'],
        ],
    ],
];
"""


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")
        elif "horizon:install" in cmd:
            (installer_service.Path(cwd) / "config").mkdir(exist_ok=True)
            (installer_service.Path(cwd) / "config" / "horizon.php").write_text(HORIZON_CONFIG)

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return TestClient(app)


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", "db": "sqlite", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.removeprefix("demo/"): archive.read(name).decode() for name in archive.namelist()}


def _worker(files, stack) -> dict:
    return yaml.safe_load(files[stack])["services"]["worker"]


# ── Stopping ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("params", WORKERS)
@pytest.mark.parametrize("stack", STACKS)
def test_the_worker_gets_sigterm_through_an_init_process(client, stack, params):
    worker = _worker(_files(client, **params), stack)

    assert worker["init"] is True
    assert worker["stop_signal"] == "SIGTERM"


@pytest.mark.parametrize("queue, connection", [("database", "DB"), ("redis", "REDIS")])
@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_a_running_job_is_not_handed_to_a_second_worker_by_default(client, stack, queue, connection):
    compose = yaml.safe_load(_files(client, queue=queue)[stack])
    worker = compose["services"]["worker"]
    default = lambda text: int(re.search(r":-(\d+)", text).group(1))  # noqa: E731

    timeout = default(next(part for part in worker["command"] if part.startswith("--timeout=")))
    assert timeout < default(compose["x-app-environment"][f"{connection}_QUEUE_RETRY_AFTER"])
    assert timeout < default(worker["stop_grace_period"])


# ── Scaling ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_plain_workers_scale_with_a_variable_and_horizon_does_not(client, stack):
    assert _worker(_files(client, queue="database"), stack)["deploy"]["replicas"] == "${QUEUE_WORKERS:-1}"
    assert "replicas" not in _worker(_files(client, queue="redis", horizon="true"), stack)["deploy"]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
def test_compose_accepts_several_workers(client, tmp_path):
    (tmp_path / "docker-compose.prod.yml").write_text(_files(client, queue="database")["docker-compose.prod.yml"])
    env = {**os.environ, "APP_KEY": "base64:x", "APP_URL": "https://a.example", "QUEUE_WORKERS": "3"}
    env |= dict.fromkeys(["MAIL_HOST", "MAIL_PORT", "MAIL_USERNAME", "MAIL_PASSWORD", "MAIL_FROM_ADDRESS"], "x")
    result = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.prod.yml", "config", "--format", "json"],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["services"]["worker"]["deploy"]["replicas"] == 3


# ── Queues ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("queue", ["database", "redis"])
def test_the_queues_are_in_the_command_of_every_worker(client, queue):
    files = _files(client, queue=queue, worker_queues="high,default")

    assert "queue:listen --queue=high,default " in _worker(files, "docker-compose.yml")["command"]
    for stack in DEPLOY_STACKS:
        assert "--queue=high,default" in _worker(files, stack)["command"]


def test_a_queue_name_ending_in_a_colon_stays_a_string_in_the_compose_files(client):
    files = _files(client, queue="database", worker_queues="high:")

    for stack in DEPLOY_STACKS:
        assert "--queue=high:" in _worker(files, stack)["command"]


def test_horizon_gets_the_queues_in_its_supervisor(client):
    files = _files(client, queue="redis", horizon="true", worker_queues="high,default")

    assert "'queue' => ['high', 'default']," in files["config/horizon.php"]
    assert "--queue" not in files["docker-compose.prod.yml"]


def test_an_unknown_horizon_config_fails_instead_of_ignoring_the_queues(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "horizon.php").write_text("<?php return [];\n")

    installer_service._configure_horizon_queues(tmp_path, ["default"])
    with pytest.raises(RuntimeError, match="horizon.php"):
        installer_service._configure_horizon_queues(tmp_path, ["high", "default"])


@pytest.mark.parametrize("value", ["", ",", "high,", "a b", "a;rm", "$(id)", "a'b", "a\nb"])
def test_queue_names_that_could_break_out_of_the_command_are_rejected(client, value):
    assert client.get("/v2/new-inertia", params={"worker_queues": value}).status_code == 422


# ── README ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("params", WORKERS)
def test_the_readme_explains_queues_scaling_and_retry_after(client, params):
    readme = _files(client, worker_queues="high,default", **params)["README.md"]
    section = readme.split("\n## Queue\n")[1].split("\n## ")[0]

    assert "`high`, `default`" in section
    assert ("maxProcesses" if "horizon" in params else "QUEUE_WORKERS=3") in section
    assert "_QUEUE_RETRY_AFTER" in section


@pytest.mark.parametrize("db, warned", [("sqlite", True), ("mysql", False), ("postgres", False)])
def test_the_readme_advises_against_several_workers_on_sqlite(client, db, warned):
    readme = _files(client, queue="database", db=db)["README.md"]

    assert ("database is locked" in readme) is warned
