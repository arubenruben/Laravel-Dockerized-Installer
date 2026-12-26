"""``auth_provider=workos``: kits without ``laravel/chisel``, and the keys their login needs."""

import io
import json
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
KEYS = {"WORKOS_CLIENT_ID", "WORKOS_API_KEY", "WORKOS_REDIRECT_URL"}


@pytest.fixture
def commands():
    return []


@pytest.fixture
def client(monkeypatch, commands):
    """The commands are recorded. The WorkOS kits have no ``install:features``, like the real ones."""

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        commands.append(cmd)
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")
            if "livewire" not in cmd[2]:
                (project / "package.json").write_text(json.dumps({"scripts": {"check:fix": "vp check --fix"}}))
            fake_run.workos = "workos" in cmd[2]
        assert not (fake_run.workos and "install:features" in cmd), "the command does not exist in this kit"

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return TestClient(app)


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


@pytest.mark.parametrize("teams", ["true", "false"])
@pytest.mark.parametrize("kit", ["react", "vue", "livewire"])
def test_a_workos_project_is_generated_and_only_formatted(client, commands, kit, teams):
    _files(client, starter_kit=kit, auth_provider="workos", teams=teams)

    after_npm = [cmd for cmd in commands[next(i for i, c in enumerate(commands) if c[:2] == ["npm", "install"]) + 1 :]]
    formatted = [["composer", "lint"]]
    if kit != "livewire":  # it has no JavaScript to check
        formatted += [["php", "artisan", "wayfinder:generate", "--with-form", "--no-interaction"], ["npm", "run", "check:fix"]]
    assert after_npm == formatted


def test_the_kits_own_login_still_needs_the_features_command(client, commands):
    _files(client)

    assert ["php", "artisan", "install:features"] in [cmd[:3] for cmd in commands]
    assert ["composer", "lint"] not in commands


@pytest.mark.parametrize(
    "params",
    [
        {"auth_provider": "workos", "auth_features": "2fa"},
        {"auth_provider": "workos", "starter_kit": "livewire-class-components"},
        {"teams": "true", "starter_kit": "livewire-class-components"},
    ],
)
def test_options_that_the_kit_does_not_have_are_rejected(client, commands, params):
    assert client.get("/v2/new-inertia", params=params).status_code == 422
    assert not commands


@pytest.mark.parametrize("stack", STACKS)
def test_the_stacks_pass_the_keys_and_require_the_two_without_a_default(client, stack):
    environment = yaml.safe_load(_files(client, auth_provider="workos")[stack])["x-app-environment"]

    assert KEYS <= environment.keys()
    for name in KEYS - {"WORKOS_REDIRECT_URL"}:
        assert environment[name].startswith(f"${{{name}:?")
    assert environment["WORKOS_REDIRECT_URL"] == "${WORKOS_REDIRECT_URL:-${APP_URL}/authenticate}"


def test_the_readme_explains_how_to_connect_workos(client):
    readme = _files(client, auth_provider="workos", app_port="9090")["README.md"]
    section = readme.split("\n## Logging in\n")[1].split("\n## ")[0]

    assert "`http://localhost:9090/authenticate`" in section
    assert "`WORKOS_CLIENT_ID`" in section and "`WORKOS_API_KEY`" in section


def test_other_projects_do_not_mention_workos(client):
    for name, text in _files(client).items():
        assert "workos" not in text.lower(), name
