"""
What the entrypoints have in common: the dev ones, ``docker/dev.entrypoint.sh`` (v2) and
``entrypoint.sh`` (v1), and ``docker/prod.entrypoint.sh``.

The scripts really run, with stand-ins for ``php``, ``composer`` and the servers.
"""

import io
import subprocess
import zipfile

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service

ENTRYPOINTS = [("v1", "entrypoint.sh"), ("v2", "docker/dev.entrypoint.sh")]
ALL_ENTRYPOINTS = [*ENTRYPOINTS, ("v2", "docker/prod.entrypoint.sh")]
DBS = ["sqlite", "postgres", "mariadb", "mysql"]
SERVER_DBS = ["postgres", "mariadb", "mysql"]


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


# ── Waiting for the database, then migrating once ────────────────────────────

# ``php -r`` is the connection check: it fails until it has run CONNECT_AFTER times.
FAKE_PHP = """#!/bin/sh
if [ "$1" = "-r" ]; then
    echo check >> "$LOG"
    if [ "$(grep -c check "$LOG")" -lt "$CONNECT_AFTER" ]; then
        echo "SQLSTATE[HY000] [2002] Connection refused"
        exit 1
    fi
elif [ "$2" = "migrate" ]; then
    echo migrate >> "$LOG"
    [ -z "$MIGRATION_ERROR" ] || { echo "$MIGRATION_ERROR"; exit 1; }
elif [ "$2" = "serve" ]; then
    echo serve >> "$LOG"
fi
"""


def _boot(client, tmp_path, version, path, db, *, connect_after=1, migration_error=""):
    """Runs the entrypoint; returns its result and the checks, migrations and servers it started."""
    script = tmp_path / "entrypoint.sh"
    script.write_text(_read(client, version, path, db=db))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "php": FAKE_PHP,
        "su-exec": '#!/bin/sh\nshift\nexec "$@"\n',
        "nginx": '#!/bin/sh\necho serve >> "$LOG"\n',
        **{name: "#!/bin/sh\n" for name in ("composer", "sleep", "find", "chown", "php-fpm")},
    }
    for name, content in stubs.items():
        (bin_dir / name).write_text(content)
        (bin_dir / name).chmod(0o755)
    project = tmp_path / "app"
    (project / "public").mkdir(parents=True)
    (project / "public" / "hot").touch()
    log = tmp_path / "log"
    log.touch()
    result = subprocess.run(
        ["sh", str(script)],
        cwd=project,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}:/bin:/usr/bin",
            "LOG": str(log),
            "CONNECT_AFTER": str(connect_after),
            "MIGRATION_ERROR": migration_error,
        },
    )
    return result, log.read_text().split()


@pytest.mark.parametrize("db", SERVER_DBS)
@pytest.mark.parametrize("version, path", ALL_ENTRYPOINTS)
def test_a_late_database_is_waited_for_then_migrated(client, tmp_path, version, path, db):
    result, events = _boot(client, tmp_path, version, path, db, connect_after=7)

    assert result.returncode == 0, result.stderr
    assert events == ["check"] * 7 + ["migrate", "serve"]


@pytest.mark.parametrize("db", DBS)
@pytest.mark.parametrize("version, path", ALL_ENTRYPOINTS)
def test_a_broken_migration_runs_once_and_its_error_ends_the_log(client, tmp_path, version, path, db):
    result, events = _boot(client, tmp_path, version, path, db, migration_error="no such table: the_real_mistake")

    assert result.returncode != 0
    assert events.count("migrate") == 1 and "serve" not in events
    assert result.stdout.rstrip().endswith("no such table: the_real_mistake")
    assert "connect to the database" not in result.stdout


@pytest.mark.parametrize("db", SERVER_DBS)
@pytest.mark.parametrize("version, path", ALL_ENTRYPOINTS)
def test_an_unreachable_database_is_reported_with_the_connection_error(client, tmp_path, version, path, db):
    result, events = _boot(client, tmp_path, version, path, db, connect_after=1000)

    assert result.returncode != 0
    assert events == ["check"] * 30
    # Each retry says why, so a wrong password shows at once and not after the last attempt.
    assert result.stdout.count("Not ready yet (SQLSTATE[HY000] [2002] Connection refused), retrying") == 29
    assert result.stdout.rstrip().endswith("SQLSTATE[HY000] [2002] Connection refused")


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("db", DBS)
def test_the_readme_says_to_read_the_first_failure(client, version, db):
    readme = _read(client, version, "README.md", db=db)

    assert "**first** failure in `docker compose logs app`" in readme
