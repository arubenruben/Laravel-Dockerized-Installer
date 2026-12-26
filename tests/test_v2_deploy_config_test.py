"""The test that generated projects get, which keeps their Docker files and config in step."""

import io
import re
import shutil
import subprocess
import zipfile

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service

TEST = "tests/Feature/Deploy/DeployConfigTest.php"
CONFIG = """<?php

return [
    'url' => env('APP_URL', 'http://localhost'),
    'from' => env('MAIL_FROM_NAME', env( "APP_NAME", 'Laravel')),
    'store' => env('CACHE_STORE', 'database'),
    // 'stream' => env('POSTMARK_MESSAGE_STREAM_ID'),
    'getenv' => getenv('NOT_LARAVELS'),
];
"""


@pytest.fixture
def client(monkeypatch):
    client = TestClient(app)
    client.commands = []

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            client.project = installer_service.Path(cwd) / cmd[3]
            (client.project / "config").mkdir(parents=True)
            (client.project / "config" / "app.php").write_text(CONFIG)
            (client.project / ".env.example").write_text("APP_KEY=\n")
        elif "install:features" in cmd:
            (client.project / "config" / "late.php").write_text("<?php return [env('ADDED_BY_CHISEL')];")
        client.commands.append((cmd, (client.project / TEST).is_file()))

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return client


def _files(client, path="/v2/new-inertia", **params) -> dict[str, str]:
    response = client.get(path, params={"app_name": "demo", "db": "sqlite", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.removeprefix("demo/"): archive.read(name).decode() for name in archive.namelist()}


def _accepted(test: str) -> list[str]:
    return re.findall(r"'([A-Z0-9_]+)'", test.split("$defaultsAccepted = [")[1].split("];")[0])


@pytest.mark.parametrize("db", ["sqlite", "postgres", "mariadb", "mysql"])
def test_the_list_holds_what_config_reads_and_the_stacks_do_not_pass(client, db):
    # Not APP_URL, MAIL_FROM_NAME or APP_NAME, which are passed, and nothing that is commented out.
    assert _accepted(_files(client, db=db)[TEST]) == ["ADDED_BY_CHISEL", "CACHE_STORE"]


@pytest.mark.parametrize(
    "params, retry_after, uses_horizon",
    [
        ({"queue": "sync"}, None, False),
        ({"queue": "database"}, "DB_QUEUE_RETRY_AFTER", False),
        ({"queue": "redis"}, "REDIS_QUEUE_RETRY_AFTER", False),
        ({"queue": "redis", "horizon": "true"}, "REDIS_QUEUE_RETRY_AFTER", True),
    ],
)
def test_the_timeouts_follow_the_queue(client, monkeypatch, params, retry_after, uses_horizon):
    monkeypatch.setattr(installer_service, "_configure_horizon_queues", lambda project_dir, queues: None)
    test = _files(client, **params)[TEST]

    assert ("test_a_running_job_is_not_handed_to_a_second_worker" in test) == (retry_after is not None)
    assert retry_after is None or f"/^  {retry_after}: " in test
    assert ("config('horizon.defaults')" in test) == uses_horizon
    assert ("--timeout=" in test) == (retry_after is not None and not uses_horizon)


def test_it_exists_before_the_pest_conversion(client):
    _files(client, testing_framework="pest")

    assert [there for cmd, there in client.commands if "--drift" in cmd] == [True]


def test_v1_projects_have_no_deploy_files_to_test(client):
    assert TEST not in _files(client, "/v1/new-inertia")


@pytest.mark.skipif(shutil.which("php") is None, reason="php is not installed")
@pytest.mark.parametrize("queue", ["sync", "database", "redis"])
def test_it_is_valid_php(client, tmp_path, queue):
    (tmp_path / "test.php").write_text(_files(client, queue=queue)[TEST])
    result = subprocess.run(["php", "-l", str(tmp_path / "test.php")], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout


def test_its_placeholder_advice_is_what_compose_expects(client):
    # PHP turns this into `NEW_SETTING: ${NEW_SETTING:-default}`. Not `:-}`, which passes an empty
    # text: Laravel's env() then returns that instead of the default in config/.
    files = _files(client)
    assert "Add `{$variable}: \\${{$variable}:-default}` to " in files[TEST]
    assert "`NEW_SETTING: ${NEW_SETTING:-10}`" in files["README.md"]
