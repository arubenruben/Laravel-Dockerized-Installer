"""The dev stack catches every email in Mailpit; the stacks that are deployed never do."""

import io
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DEPLOY = ["docker-compose.stage.yml", "docker-compose.prod.yml"]


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\nMAIL_MAILER=log\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return TestClient(app)


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


@pytest.mark.parametrize("db", ["sqlite", "postgres"])
@pytest.mark.parametrize("queue", ["sync", "database", "redis"])
def test_the_dev_stack_sends_every_email_to_mailpit(client, db, queue):
    services = yaml.safe_load(_files(client, db=db, queue=queue)["docker-compose.yml"])["services"]

    for name in {"app", "worker", "scheduler"} & services.keys():
        environment = services[name]["environment"]
        assert (environment["MAIL_MAILER"], environment["MAIL_HOST"], environment["MAIL_PORT"]) == ("smtp", "mailpit", 1025)
        # Laravel reads the text "null" as no value, so credentials in .env are not used.
        assert (environment["MAIL_USERNAME"], environment["MAIL_PASSWORD"]) == ("null", "null")
    for name in {"app", "worker"} & services.keys():
        assert services[name]["depends_on"]["mailpit"] == {"condition": "service_started"}


def test_only_this_machine_can_read_the_emails(client):
    mailpit = yaml.safe_load(_files(client)["docker-compose.yml"])["services"]["mailpit"]

    assert mailpit["ports"] == ["127.0.0.1:${MAILPIT_PORT:-8025}:8025"]  # and not SMTP, 1025
    assert "volumes" not in mailpit
    assert not mailpit["image"].endswith((":latest", "/mailpit"))


@pytest.mark.parametrize("db", ["sqlite", "postgres"])
@pytest.mark.parametrize("queue", ["sync", "redis"])
def test_without_mailpit_the_kits_own_mailer_is_used(client, db, queue):
    files = _files(client, mailpit="false", db=db, queue=queue)
    dev = files["docker-compose.yml"]

    assert "mailpit" not in dev.lower() and "MAIL_" not in dev
    assert "MAIL_MAILER=log" in files[".env"]
    yaml.safe_load(dev)


@pytest.mark.parametrize("stack", DEPLOY)
def test_the_deployed_stacks_never_mention_it(client, stack):
    assert "mailpit" not in _files(client)[stack].lower()


@pytest.mark.parametrize("mailpit", ["true", "false"])
def test_the_readme_gives_the_address_only_when_it_is_there(client, mailpit):
    assert ("http://localhost:8025" in _files(client, mailpit=mailpit)["README.md"]) == (mailpit == "true")
