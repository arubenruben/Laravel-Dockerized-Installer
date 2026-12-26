"""``.env.stage.example`` and ``.env.prod.example``: exactly the variables that the stacks read."""

import io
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
EXAMPLES = {stack: f".env.{stack.split('.')[1]}.example" for stack in DEPLOY_STACKS}
SECRETS = {"APP_KEY", "DB_PASSWORD", "REDIS_PASSWORD", "MAIL_USERNAME", "MAIL_PASSWORD", "APP_PREVIOUS_KEYS", "WORKOS_API_KEY"}
PROJECTS = [
    {"db": "mysql", "queue": "redis", "horizon": "true"},
    {"db": "postgres", "queue": "database", "locale": "pt"},
    {"db": "postgres", "queue": "redis", "app_name": "It's \"my\" app"},
    {"db": "sqlite", "queue": "sync", "scheduler": "false", "proxy_network": "proxy-net"},
    {"auth_provider": "workos"},
]

project = pytest.mark.parametrize("params", PROJECTS)
deploy_stack = pytest.mark.parametrize("stack", DEPLOY_STACKS)
needs_docker = pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")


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
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


def _sections(example: str) -> dict[str, dict[str, str]]:
    """``{"Secrets, required": {"APP_KEY": ""}, …}``, with the commented-out variables too."""
    parts = re.split(r"^# ── (.+?) ─+$", example, flags=re.M)
    return {
        title: dict(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]*)=(.*)$", body, re.M))
        for title, body in zip(parts[1::2], parts[2::2], strict=True)
    }


@project
@deploy_stack
def test_an_example_lists_every_variable_of_its_stack_once(client, stack, params):
    files = _files(client, **params)
    # The line that recognises the development `.env` sets nothing.
    prose = ("#", "x-not-the-development-env:")
    code = "\n".join(line for line in files[stack].splitlines() if not line.lstrip().startswith(prose))
    sections = _sections(files[EXAMPLES[stack]])

    names = [name for section in sections.values() for name in section]
    assert len(names) == len(set(names))
    assert set(names) == set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", code))

    required = {name for title, section in sections.items() if "required" in title for name in section}
    assert required == set(re.findall(r"\$\{([A-Z][A-Z0-9_]*):\?", code))
    # Only the required ones are left for the user to fill in.
    assert set(re.findall(r"^([A-Z][A-Z0-9_]*)=$", files[EXAMPLES[stack]], re.M)) == required


@project
@deploy_stack
def test_an_example_marks_the_secrets(client, stack, params):
    sections = _sections(_files(client, **params)[EXAMPLES[stack]])

    for title, section in sections.items():
        for name in section:
            assert title.startswith("Secrets" if name in SECRETS else "Settings"), name


def _config(tmp_path, stack: str, env: str) -> subprocess.CompletedProcess:
    (tmp_path / "deploy.env").write_text(env)
    return subprocess.run(
        ["docker", "compose", "--env-file", "deploy.env", "-f", stack, "config"],
        cwd=tmp_path, capture_output=True, text=True,
    )


@needs_docker
@project
@deploy_stack
def test_the_defaults_shown_are_the_defaults_used(client, tmp_path, stack, params):
    files = _files(client, **params)
    (tmp_path / stack).write_text(files[stack])
    filled = re.sub(r"^([A-Z][A-Z0-9_]*)=$", r"\1=x", files[EXAMPLES[stack]], flags=re.M)

    as_shipped = _config(tmp_path, stack, filled)
    assert as_shipped.returncode == 0, as_shipped.stderr
    uncommented = _config(tmp_path, stack, re.sub(r"^# ([A-Z][A-Z0-9_]*=)", r"\1", filled, flags=re.M))
    assert uncommented.stdout == as_shipped.stdout


@needs_docker
@deploy_stack
def test_compose_names_each_required_variable_that_is_missing(client, tmp_path, stack):
    files = _files(client, **PROJECTS[0])
    (tmp_path / stack).write_text(files[stack])
    required = set(re.findall(r"^([A-Z][A-Z0-9_]*)=$", files[EXAMPLES[stack]], re.M))
    assert "APP_KEY" in required

    for missing in required:
        result = _config(tmp_path, stack, "".join(f"{name}=x\n" for name in required if name != missing))
        assert result.returncode != 0 and missing in result.stderr, missing


@needs_docker
@deploy_stack
def test_an_image_from_a_registry_is_used_by_every_service_that_runs_the_app(client, tmp_path, stack):
    files = _files(client, queue="database")
    (tmp_path / stack).write_text(files[stack])
    filled = re.sub(r"^([A-Z][A-Z0-9_]*)=$", r"\1=x", files[EXAMPLES[stack]], flags=re.M)

    result = _config(tmp_path, stack, f"{filled}\nAPP_IMAGE=registry.example.com/team/demo\nIMAGE_TAG=1a2b3c4\n")
    assert result.returncode == 0, result.stderr
    services = yaml.safe_load(result.stdout)["services"]
    for name in ("app", "worker", "scheduler"):
        assert services[name]["image"] == "registry.example.com/team/demo:1a2b3c4", name


def test_the_filled_in_files_are_git_ignored_and_the_readme_says_so(client):
    files = _files(client)

    assert {".env.stage", ".env.prod"} <= set(files[".gitignore"].splitlines())
    assert "cp .env.prod.example .env.prod" in files["README.md"]


def test_no_file_uses_the_unsupported_mysql_8_0(client):
    response = client.get("/v2/new-inertia", params={"app_name": "demo", "db": "mysql"})
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    texts = {name: archive.read(name).decode() for name in archive.namelist()}

    assert not [name for name, text in texts.items() if "mysql:8.0" in text]
    assert any("image: mysql:8.4" in text for text in texts.values())


@pytest.mark.parametrize(
    "db, mentioned", [("mysql", "mysqldump"), ("mariadb", "mariadb-dump"), ("postgres", "Debian image"), ("sqlite", None)]
)
def test_the_readme_warns_about_moving_to_another_database_version(client, db, mentioned):
    readme = _files(client, db=db)["README.md"]

    assert ("### Moving to another database version" in readme) == (mentioned is not None)
    assert mentioned is None or mentioned in readme
