"""The `db` option: SQLite unless another database is chosen, and what MariaDB gets."""

import io
import re
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DBS = ["sqlite", "postgres", "mariadb", "mysql"]
DEPLOY_STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]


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


def test_every_route_offers_the_same_databases_and_defaults_to_sqlite(client):
    found = 0
    for path, operations in client.get("/openapi.json").json()["paths"].items():
        for parameter in operations.get("get", {}).get("parameters", []):
            if parameter["name"] == "db":
                found += 1
                assert parameter["schema"]["enum"] == DBS, path
                assert parameter["schema"]["default"] == "sqlite" and not parameter["required"], path
    assert found


def test_a_project_without_a_choice_has_no_database_server(client):
    files = _files(client)

    for stack in ["docker-compose.yml", *DEPLOY_STACKS]:
        assert "db" not in yaml.safe_load(files[stack])["services"], stack
    assert "DB_CONNECTION=sqlite" in files[".env"]
    assert "pdo_sqlite" in files["Dockerfile"]


@pytest.mark.parametrize("db", ["sqlite", "postgres", "mariadb"])
def test_mysql_is_only_there_when_it_is_chosen(client, db):
    files = _files(client, db=db, queue="redis")

    for name, text in files.items():
        assert "image: mysql" not in text and "DB_CONNECTION=mysql" not in text, name
        assert "MYSQL_" not in text and not re.search(r"\bDB_ROOT_PASSWORD", text), name


def test_mariadb_uses_its_own_driver_and_image(client):
    files = _files(client, db="mariadb")

    assert "DB_CONNECTION=mariadb" in files[".env"]
    assert "pdo_mysql" in files["Dockerfile"]  # PHP's driver for both
    for stack in ["docker-compose.yml", *DEPLOY_STACKS]:
        compose = yaml.safe_load(files[stack])
        assert compose["x-app-environment"]["DB_CONNECTION"] == "mariadb"
        db = compose["services"]["db"]
        assert db["image"].startswith("mariadb:")
        # `mariadb-admin ping` already answers while the image is still creating the database.
        assert db["healthcheck"]["test"][:2] == ["CMD", "healthcheck.sh"]
        assert db["environment"]["MARIADB_AUTO_UPGRADE"] == "1"


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_a_mariadb_deploy_asks_for_no_root_password(client, stack):
    environment = yaml.safe_load(_files(client, db="mariadb")[stack])["services"]["db"]["environment"]

    assert environment["MARIADB_PASSWORD"] == "${DB_PASSWORD:?DB_PASSWORD must be set}"
    assert environment["MARIADB_RANDOM_ROOT_PASSWORD"] == "1"
    assert "MARIADB_ROOT_PASSWORD" not in environment
