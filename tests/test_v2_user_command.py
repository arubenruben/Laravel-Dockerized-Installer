"""``users:create``: the way into a project that has no registration page.

What the command does is tested in the generated project, by the test that comes with it.
"""

import io
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service

COMMAND = "app/Console/Commands/CreateUser.php"
TEST = "tests/Feature/Console/CreateUserTest.php"


@pytest.fixture
def client(monkeypatch):
    client = TestClient(app)
    client.commands = []

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            client.project = installer_service.Path(cwd) / cmd[3]
            client.project.mkdir()
            (client.project / ".env.example").write_text("APP_KEY=\n")
        client.commands.append((cmd, (client.project / TEST).is_file()))

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return client


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


@pytest.mark.parametrize("features", [[], ["2fa", "email-verification"]])
def test_a_project_without_registration_gets_the_command(client, features):
    files = _files(client, auth_features=features)

    assert COMMAND in files and TEST in files
    assert "users:create" in files["README.md"].split("\n## Logging in\n")[1].split("\n## ")[0]


@pytest.mark.parametrize("params", [{"auth_features": ["registration", "2fa"]}, {"auth_provider": "workos"}])
def test_other_projects_do_not(client, params):
    files = _files(client, **params)

    assert COMMAND not in files and TEST not in files
    assert not [name for name, text in files.items() if "users:create" in text]


@pytest.mark.parametrize("teams", ["true", "false"])
def test_only_a_project_with_teams_creates_one(client, teams):
    files = _files(client, teams=teams)

    assert ("CreateTeam::class" in files[COMMAND]) == (teams == "true")
    assert ("currentTeam" in files[TEST]) == (teams == "true")
    assert "\n\n\n" not in files[COMMAND] + files[TEST]


def test_it_is_written_after_chisel_and_before_the_pest_conversion(client):
    _files(client, testing_framework="pest")
    written = {key: there for cmd, there in client.commands for key in ("install:features", "--drift") if key in cmd}

    assert written == {"install:features": False, "--drift": True}


def test_no_file_has_a_variable_for_the_password_of_an_account(client):
    for name, text in _files(client).items():
        assert not re.search(r"\b(SUPER_)?(ADMIN|USER)_PASSWORD", text), name
