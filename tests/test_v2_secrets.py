"""Which secret reaches which service of the staging and production stacks."""

import io
import re
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DEPLOY_STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
LARAVEL = {"app", "worker", "scheduler"}
SECRETS = {
    "APP_KEY": LARAVEL,
    "APP_PREVIOUS_KEYS": LARAVEL,
    "DB_PASSWORD": LARAVEL | {"db"},
    "REDIS_PASSWORD": LARAVEL | {"redis"},
    "MAIL_USERNAME": LARAVEL,
    "MAIL_PASSWORD": LARAVEL,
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


def _placeholders(value) -> set[str]:
    return set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", yaml.safe_dump(value)))


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
@pytest.mark.parametrize("db", ["sqlite", "postgres", "mariadb", "mysql"])
@pytest.mark.parametrize("queue", ["redis", "database", "sync"])
def test_a_service_only_gets_the_secrets_it_uses(client, stack, db, queue):
    services = yaml.safe_load(_files(client, db=db, queue=queue)[stack])["services"]
    exists = {
        "DB_PASSWORD": db != "sqlite",
        "REDIS_PASSWORD": queue == "redis",
    }

    for secret, allowed in SECRETS.items():
        receives = {name for name, service in services.items() if secret in _placeholders(service)}
        assert receives == (allowed & set(services) if exists.get(secret, True) else set()), secret


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
@pytest.mark.parametrize("db", ["postgres", "mariadb", "mysql"])
def test_secrets_are_only_ever_environment_variables(client, stack, db):
    compose = yaml.safe_load(_files(client, db=db, queue="redis")[stack])

    for name, service in compose["services"].items():
        # `env_file: stack.env` would hand every secret to every service.
        assert "env_file" not in service, name
        elsewhere = {key: value for key, value in service.items() if key != "environment"}
        assert not _placeholders(elsewhere) & set(SECRETS), name


def test_no_service_asks_for_a_login_password(client):
    files = _files(client, db="mysql", queue="redis", horizon="true")

    asked = set().union(*(_placeholders(yaml.safe_load(files[stack])) for stack in DEPLOY_STACKS))
    assert {name for name in asked if "PASSWORD" in name} == {name for name in SECRETS if "PASSWORD" in name}


@pytest.mark.parametrize(
    "params, secrets",
    [
        ({"db": "mysql", "queue": "redis"}, set(SECRETS) - {"APP_PREVIOUS_KEYS"}),
        ({"db": "postgres"}, {"APP_KEY", "DB_PASSWORD", "MAIL_USERNAME", "MAIL_PASSWORD"}),
        ({"db": "sqlite", "queue": "sync"}, {"APP_KEY", "MAIL_USERNAME", "MAIL_PASSWORD"}),
    ],
)
def test_the_readme_separates_the_secrets_from_the_settings(client, params, secrets):
    section = _files(client, **params)["README.md"].split("\n### Deploying with Portainer\n")[1].split("\n### ")[0]
    listed, settings = (
        set(re.findall(r"`([A-Z_]+)`", next(line for line in section.splitlines() if line.startswith(f"- **{kind}:**"))))
        for kind in ("Secrets", "Settings")
    )

    assert listed == secrets
    assert "APP_URL" in settings and not settings & set(SECRETS)
    assert "`env_file: stack.env`" in section and "`APP_PREVIOUS_KEYS`" in section


@pytest.mark.parametrize("ci_provider, can_paste", [("none", False), ("github", True), ("gitlab", True)])
def test_the_readme_says_how_portainer_takes_the_file_and_the_values(client, ci_provider, can_paste):
    files = _files(client, ci_provider=ci_provider)
    section = files["README.md"].split("\n### Deploying with Portainer\n")[1].split("\n### ")[0]

    # A pasted file comes without the Dockerfile that `build` needs.
    assert ("build" not in yaml.safe_load(files["docker-compose.prod.yml"])["services"]["app"]) == can_paste
    assert ("(or paste the file)" in section) == can_paste
    assert "`'pa$ss'`" in section  # unquoted, Portainer hands `pa` to the containers


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
@pytest.mark.parametrize("db, variable", [("mysql", "MYSQL_RANDOM_ROOT_PASSWORD"), ("mariadb", "MARIADB_RANDOM_ROOT_PASSWORD")])
def test_nobody_has_to_choose_or_keep_the_root_password(client, stack, db, variable):
    files = _files(client, db=db)

    assert yaml.safe_load(files[stack])["services"]["db"]["environment"][variable] == "1"
    assert not [name for name, text in files.items() if re.search(r"\bDB_ROOT_PASSWORD", text)]


@pytest.mark.parametrize(
    "db, command",
    [
        ("mysql", "ALTER USER 'laravel'@'%' IDENTIFIED BY '…'"),
        ("mariadb", "SET PASSWORD = PASSWORD('…')"),  # it refuses ALTER USER from a normal user
        ("postgres", "ALTER USER laravel PASSWORD '…'"),
    ],
)
def test_the_readme_changes_the_password_with_a_command_the_database_accepts(client, db, command):
    assert f"(as `laravel`: `{command}`)" in _files(client, db=db)["README.md"]
