"""The security headers middleware, and secure session cookies in staging/production."""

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
MIDDLEWARE = "app/Http/Middleware/SecurityHeaders.php"
TEST = "tests/Feature/SecurityHeadersTest.php"
CONFIG = "config/security.php"

# ``bootstrap/app.php`` as the kits ship it: the Inertia ones import middleware, Livewire doesn't.
BOOTSTRAP = """<?php

%suse Illuminate\\Foundation\\Application;
use Illuminate\\Foundation\\Configuration\\Middleware;

return Application::configure(basePath: dirname(__DIR__))
    ->withMiddleware(function (Middleware $middleware): void {
        //
    })->create();
"""
INERTIA = BOOTSTRAP % (
    "use App\\Http\\Middleware\\HandleAppearance;\nuse App\\Http\\Middleware\\HandleInertiaRequests;\n"
)
LIVEWIRE = BOOTSTRAP % ""


@pytest.fixture
def client(monkeypatch):
    client = TestClient(app)
    client.commands = []

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            (project / "bootstrap").mkdir(parents=True)
            (project / "bootstrap" / "app.php").write_text(INERTIA)
            (project / ".env.example").write_text("APP_KEY=\n")
            client.project = project
        client.commands.append((cmd, (client.project / TEST).is_file()))

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return client


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", "db": "sqlite", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.removeprefix("demo/"): archive.read(name).decode() for name in archive.namelist()}


def _patched(tmp_path, bootstrap: str) -> str:
    (tmp_path / "bootstrap").mkdir()
    app_php = tmp_path / "bootstrap" / "app.php"
    app_php.write_text(bootstrap)
    installer_service._configure_security_headers(tmp_path)
    return app_php.read_text()


@pytest.mark.parametrize("bootstrap", [INERTIA, LIVEWIRE], ids=["inertia", "livewire"])
def test_the_middleware_is_registered_for_every_response(tmp_path, bootstrap):
    patched = _patched(tmp_path, bootstrap)

    assert patched.count("$middleware->prepend(SecurityHeaders::class);") == 1
    imports = [line for line in patched.splitlines() if line.startswith("use ")]
    assert "use App\\Http\\Middleware\\SecurityHeaders;" in imports
    assert imports == sorted(imports, key=str.lower)


def test_patching_twice_changes_nothing(tmp_path):
    once = _patched(tmp_path, INERTIA)
    installer_service._configure_security_headers(tmp_path)

    assert (tmp_path / "bootstrap" / "app.php").read_text() == once


def test_a_bootstrap_file_it_cannot_patch_is_an_error(tmp_path):
    with pytest.raises(RuntimeError, match="withMiddleware"):
        _patched(tmp_path, "<?php\n\nuse Foo\\Bar;\n\nreturn new Bar;\n")
    assert not (tmp_path / MIDDLEWARE).exists()


@pytest.mark.skipif(shutil.which("php") is None, reason="php is not installed")
def test_the_generated_php_is_valid(tmp_path):
    _patched(tmp_path, LIVEWIRE)

    for path in ("bootstrap/app.php", MIDDLEWARE, TEST, CONFIG):
        result = subprocess.run(["php", "-l", str(tmp_path / path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout


def test_every_project_has_them(client):
    files = _files(client)

    assert MIDDLEWARE in files and TEST in files and CONFIG in files
    assert "\n## Security headers\n" in files["README.md"]


def test_the_test_exists_before_the_pest_conversion(client):
    _files(client, testing_framework="pest")

    assert [there for cmd, there in client.commands if "--drift" in cmd] == [True]


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_the_headers_are_off_until_a_deploy_switches_them_on(client, stack):
    files = _files(client)

    assert yaml.safe_load(files[stack])["x-app-environment"]["SECURITY_HEADERS"] == "${SECURITY_HEADERS:-false}"
    # env() only works in config files once the configuration is cached.
    assert "env('SECURITY_HEADERS', false)" in files[CONFIG]
    assert "config()->boolean('security.headers')" in files[MIDDLEWARE] and "env(" not in files[MIDDLEWARE]


@pytest.mark.parametrize("stack", DEPLOY_STACKS)
def test_deployed_session_cookies_are_secure_by_default(client, stack):
    files = _files(client)

    environment = yaml.safe_load(files[stack])["x-app-environment"]
    assert environment["SESSION_SECURE_COOKIE"] == "${SESSION_SECURE_COOKIE:-true}"
    # Development is served over plain http.
    assert "SESSION_SECURE_COOKIE" not in files["docker-compose.yml"]
