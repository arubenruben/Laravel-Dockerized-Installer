"""
Whom a generated project believes: ``X-Forwarded-*`` only from the addresses in
``config/trustedproxy.php``, and never the request's ``Host`` for the links it generates.

The patches run on the files the starter kits ship; ``php -l`` lints the result, and the config
file is evaluated, when ``php`` is installed.
"""

import io
import json
import shutil
import subprocess
import zipfile
from ipaddress import ip_address, ip_network

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

APP_PHP = """<?php

use Illuminate\\Foundation\\Application;
use Illuminate\\Foundation\\Configuration\\Middleware;
use Illuminate\\Http\\Request;

return Application::configure(basePath: dirname(__DIR__))
    ->withMiddleware(function (Middleware $middleware): void {
        $middleware->encryptCookies(except: ['appearance']);
    })->create();
"""

APP_SERVICE_PROVIDER = """<?php

namespace App\\Providers;

use Carbon\\CarbonImmutable;
use Illuminate\\Support\\ServiceProvider;

class AppServiceProvider extends ServiceProvider
{
    public function register(): void
    {
        //
    }

    public function boot(): void
    {
        $this->configureDefaults();
    }
}
"""

STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]

needs_php = pytest.mark.skipif(shutil.which("php") is None, reason="php is not installed")


def _write_project(project_dir):
    for path, content in {
        "bootstrap/app.php": APP_PHP,
        "app/Providers/AppServiceProvider.php": APP_SERVICE_PROVIDER,
    }.items():
        file = project_dir / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)


def _patch(project_dir):
    installer_service._configure_trusted_proxies(project_dir)
    installer_service._configure_root_url(project_dir)
    installer_service._configure_force_https_scheme(project_dir)


def _php_files(project_dir) -> dict[str, str]:
    return {str(path.relative_to(project_dir)): path.read_text() for path in project_dir.rglob("*.php")}


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")
            _write_project(project)
        elif cmd[:3] == ["php", "artisan", "key:generate"]:
            (installer_service.Path(cwd) / ".env").write_text("APP_KEY=base64:test\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return TestClient(app)


# ── The patches ──────────────────────────────────────────────────────────────


def test_no_sender_is_trusted_in_the_code_itself(tmp_path):
    _write_project(tmp_path)
    _patch(tmp_path)
    call = (tmp_path / "bootstrap/app.php").read_text().split("$middleware->trustProxies(")[1].split(");")[0]

    # `at:` would win over config/trustedproxy.php.
    assert "at:" not in call and "*" not in call
    for header in ("FOR", "HOST", "PORT", "PROTO"):
        assert f"SymfonyRequest::HEADER_X_FORWARDED_{header}" in call


def test_links_are_built_from_app_url_except_locally(tmp_path):
    _write_project(tmp_path)
    _patch(tmp_path)
    provider = (tmp_path / "app/Providers/AppServiceProvider.php").read_text()

    assert "! $this->app->environment('local')" in provider
    assert "URL::forceRootUrl($root);" in provider
    assert provider.count("use Illuminate\\Support\\Facades\\URL;") == 1
    boot = provider.split("public function boot(): void")[1]
    assert boot.index("forceScheme") < boot.index("forceRootUrl") < boot.index("configureDefaults")


def test_the_patches_are_idempotent(tmp_path):
    _write_project(tmp_path)
    _patch(tmp_path)
    once = _php_files(tmp_path)
    _patch(tmp_path)

    assert _php_files(tmp_path) == once


@pytest.mark.parametrize("removed", ["    public function boot(): void\n", "use Carbon\\CarbonImmutable;\nuse Illuminate\\Support\\ServiceProvider;\n"])
def test_a_provider_that_can_not_be_patched_fails_the_generation(tmp_path, removed):
    _write_project(tmp_path)
    provider = tmp_path / "app/Providers/AppServiceProvider.php"
    assert removed in provider.read_text()
    provider.write_text(provider.read_text().replace(removed, ""))

    with pytest.raises(RuntimeError, match="AppServiceProvider.php"):
        installer_service._configure_root_url(tmp_path)


def test_an_existing_trusted_proxy_config_is_kept(tmp_path):
    _write_project(tmp_path)
    config = tmp_path / "config" / "trustedproxy.php"
    config.parent.mkdir()
    config.write_text("<?php return ['proxies' => '192.0.2.1'];\n")

    installer_service._configure_trusted_proxies(tmp_path)

    assert "192.0.2.1" in config.read_text()


@needs_php
def test_the_patched_files_are_valid_php(tmp_path):
    _write_project(tmp_path)
    _patch(tmp_path)

    for path in tmp_path.rglob("*.php"):
        result = subprocess.run(["php", "-l", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


# ── The addresses ────────────────────────────────────────────────────────────


def _trusted(project_dir, value: str | None) -> list[str]:
    """What ``config/trustedproxy.php`` returns with ``TRUSTED_PROXIES`` set to ``value``."""
    stub = f"function env($key) {{ return $key === 'TRUSTED_PROXIES' ? {json.dumps(value)} : null; }}"
    code = f"{stub} echo json_encode((require 'config/trustedproxy.php')['proxies']);"
    result = subprocess.run(["php", "-r", code], cwd=project_dir, capture_output=True, text=True, check=True)
    return json.loads(result.stdout).split(",")


@needs_php
@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_by_default_only_private_and_loopback_senders_are_trusted(tmp_path, value):
    # Compose passes an empty string when the variable is not set on the host.
    _write_project(tmp_path)
    _patch(tmp_path)
    networks = [ip_network(entry) for entry in _trusted(tmp_path, value)]

    def is_trusted(address: str) -> bool:
        return any(ip_address(address) in network for network in networks if network.version == ip_address(address).version)

    for proxy in ("172.18.0.1", "10.0.0.5", "192.168.1.10", "127.0.0.1", "::1", "fd00::2"):
        assert is_trusted(proxy), proxy
    for client_address in ("203.0.113.7", "8.8.8.8", "172.32.0.1", "2001:db8::1"):
        assert not is_trusted(client_address), client_address


@needs_php
def test_the_environment_replaces_the_default_addresses(tmp_path):
    _write_project(tmp_path)
    _patch(tmp_path)

    assert _trusted(tmp_path, "203.0.113.7,198.51.100.0/24") == ["203.0.113.7", "198.51.100.0/24"]


# ── The generated project ────────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_both_endpoints_generate_the_patched_files(client, version):
    response = client.get(f"/{version}/new-inertia", params={"app_name": "demo", "db": "sqlite"})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))

    assert "env('TRUSTED_PROXIES')" in archive.read("demo/config/trustedproxy.php").decode()
    assert "at: '*'" not in archive.read("demo/bootstrap/app.php").decode()
    assert "URL::forceRootUrl" in archive.read("demo/app/Providers/AppServiceProvider.php").decode()


@pytest.mark.parametrize("stack", STACKS)
@pytest.mark.parametrize("proxy_network", [None, "proxy-net"])
def test_the_deployed_stacks_pass_the_variable_and_the_readme_explains_it(client, stack, proxy_network):
    params = {"app_name": "demo", "db": "sqlite"} | ({"proxy_network": proxy_network} if proxy_network else {})
    archive = zipfile.ZipFile(io.BytesIO(client.get("/v2/new-inertia", params=params).content))
    environment = yaml.safe_load(archive.read(f"demo/{stack}"))["x-app-environment"]
    section = archive.read("demo/README.md").decode().split("\n## Reverse proxy and TLS\n")[1].split("\n## ")[0]

    assert environment["TRUSTED_PROXIES"] == "${TRUSTED_PROXIES:-}"
    assert "`TRUSTED_PROXIES`" in section and "config/trustedproxy.php" in section
    assert "from any sender" not in section
    assert "**If your users are on a private network**" in section
