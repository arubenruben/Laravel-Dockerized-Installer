"""
The ``scheduler`` service, and the housekeeping it runs from ``routes/console.php``.
"""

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
STACKS = ["docker-compose.yml", *DEPLOY_STACKS]

# ``routes/console.php`` as the starter kits ship it.
CONSOLE_PHP = """<?php

use Illuminate\\Foundation\\Inspiring;
use Illuminate\\Support\\Facades\\Artisan;

Artisan::command('inspire', function () {
    $this->comment(Inspiring::quote());
})->purpose('Display an inspiring quote');
"""


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            (project / "routes").mkdir(parents=True)
            (project / "routes" / "console.php").write_text(CONSOLE_PHP)
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    monkeypatch.setattr(installer_service, "_configure_telescope_dev_only", lambda project_dir: None)
    return TestClient(app)


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", "db": "sqlite", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.removeprefix("demo/"): archive.read(name).decode() for name in archive.namelist()}


# ── The service ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("queue", ["sync", "database", "redis"])
def test_every_stack_runs_the_schedule(client, queue):
    files = _files(client, queue=queue)

    for stack in STACKS:
        services = yaml.safe_load(files[stack])["services"]
        scheduler = services["scheduler"]
        assert scheduler["init"] is True and scheduler["stop_signal"] == "SIGTERM"
        assert scheduler["pull_policy"] == "never" and "build" not in scheduler
        assert scheduler["image"] == services["app"]["image"]
        assert scheduler["environment"] == services["app"]["environment"]

    assert "exec php artisan schedule:work" in yaml.safe_load(files["docker-compose.yml"])["services"]["scheduler"]["command"]


@pytest.mark.parametrize("db", ["sqlite", "postgres"])
@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_the_deployed_scheduler_uses_the_entrypoint_and_the_shared_volumes(client, stack, db):
    services = yaml.safe_load(_files(client, db=db)[stack])["services"]
    scheduler = services["scheduler"]

    assert scheduler["command"] == ["sh", "docker/prod.entrypoint.sh", "php", "artisan", "schedule:work"]
    assert scheduler["volumes"] == services["app"]["volumes"]
    assert scheduler["depends_on"]["app"] == {"condition": "service_healthy"}
    assert "ports" not in scheduler
    assert "replicas" not in scheduler["deploy"]


def test_without_it_nothing_is_added(client):
    files = _files(client, scheduler="false")

    assert files["routes/console.php"] == CONSOLE_PHP
    assert "config/retention.php" not in files
    for name in [*STACKS, "README.md"]:
        assert "scheduler" not in files[name].lower(), name


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
@pytest.mark.parametrize("params", [{"queue": "sync"}, {"queue": "sync", "scheduler": "false"}, {"queue": "redis"}])
def test_docker_compose_accepts_the_stacks(client, tmp_path, params):
    files = _files(client, **params)
    required = dict.fromkeys(
        ["APP_KEY", "APP_URL", "REDIS_PASSWORD", "MAIL_HOST", "MAIL_PORT", "MAIL_USERNAME", "MAIL_PASSWORD", "MAIL_FROM_ADDRESS"], "x"
    )
    for stack in STACKS:
        (tmp_path / stack).write_text(files[stack])
        result = subprocess.run(
            ["docker", "compose", "-f", stack, "config", "--services"],
            cwd=tmp_path, env={**installer_service.os.environ, **required}, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
        assert ("scheduler" in result.stdout.split()) == (params.get("scheduler") != "false")


# ── The housekeeping ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "params, commands",
    [
        ({"queue": "sync"}, ["model:prune"]),
        ({"queue": "database"}, ["model:prune", "queue:prune-failed", "queue:prune-batches"]),
        (
            {"queue": "redis", "horizon": "true", "telescope": "true"},
            ["model:prune", "queue:prune-failed", "queue:prune-batches", "horizon:snapshot", "telescope:prune"],
        ),
    ],
)
def test_the_tasks_follow_the_options(client, params, commands):
    console = _files(client, **params)["routes/console.php"]

    assert console.startswith(CONSOLE_PHP.split("Artisan::command")[0].rstrip("\n"))
    assert installer_service.re.findall(r"Schedule::command\('([\w:-]+)'", console) == commands
    assert console.count("->withoutOverlapping();") == len(commands)


def test_telescope_is_only_pruned_where_it_is_installed(client):
    console = _files(client, telescope="true")["routes/console.php"]

    guard = console.index("if (class_exists(PruneCommand::class)) {")
    assert guard < console.index("telescope:prune")
    assert "use Laravel\\Telescope\\Console\\PruneCommand;" in console


def test_the_retention_periods_come_from_the_environment(client):
    files = _files(client, telescope="true")

    assert "env('FAILED_JOBS_RETENTION_DAYS', 30)" in files["config/retention.php"]
    assert "env('TELESCOPE_PRUNE_HOURS', 48)" in files["config/retention.php"]
    for stack in DEPLOY_STACKS:
        environment = yaml.safe_load(files[stack])["x-app-environment"]
        assert environment["FAILED_JOBS_RETENTION_DAYS"] == "${FAILED_JOBS_RETENTION_DAYS:-30}"
    assert "config/retention.php" not in _files(client, queue="sync")


def test_an_existing_schedule_is_left_alone(tmp_path):
    (tmp_path / "routes").mkdir()
    console = tmp_path / "routes" / "console.php"
    console.write_text(CONSOLE_PHP + "\nSchedule::command('report:send')->daily();\n")
    before = console.read_text()

    installer_service._schedule_housekeeping(tmp_path, queue="database", telescope=False, horizon=False)

    assert console.read_text() == before


@pytest.mark.parametrize("queue, listed", [("sync", False), ("database", True)])
def test_the_readme_lists_the_tasks(client, queue, listed):
    section = _files(client, queue=queue)["README.md"].split("\n## Scheduled tasks\n")[1].split("\n## ")[0]

    assert "schedule:list" in section and "`model:prune`" in section
    assert ("queue:prune-failed" in section) == listed
