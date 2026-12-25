"""
``php_version``: only releases with the fixes for CVE-2026-109618 and CVE-2026-109619 are
accepted, on every endpoint, and the default is a pinned, fixed release.
"""

import configparser
import io
import re
import zipfile
from enum import Enum
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import github_service, installer_service
from services.php_versions import DEFAULT_PHP_VERSION, MINIMUM_PHP_RELEASES, php_version_error

REPO = Path(__file__).parent.parent
INERTIA = ["/v1/new-inertia", "/v2/new-inertia"]
RELEASE = "/v1/release"


@pytest.fixture
def client(monkeypatch):
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")
        elif cmd[:3] == ["php", "artisan", "key:generate"]:
            (Path(cwd) / ".env").write_text("APP_KEY=base64:test\n")

    async def fake_download(version: str) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            zf.writestr("laravel-framework-12.0.0/composer.json", "{}")
        return buffer.getvalue()

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    monkeypatch.setattr(github_service, "get_version_enum", lambda: Enum("LaravelVersion", {"latest": "v12.0.0"}))
    monkeypatch.setattr(github_service, "download_release_zip", fake_download)
    return TestClient(app)


def _get(client: TestClient, path: str, **params):
    extra = {"version": "v12.0.0", "db": "mysql"} if path == RELEASE else {"app_name": "demo"}
    return client.get(path, params={**extra, **params})


def _files(response) -> dict[str, str]:
    """The archive's files, keyed by their path inside the project directory."""
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


# ── Validation ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [RELEASE, *INERTIA])
@pytest.mark.parametrize(
    "version, minimum",
    [("8.4.26", "8.4.27"), ("8.4.0", "8.4.27"), ("8.3.35", "8.3.36"), ("8.5.11", "8.5.12")],
)
def test_a_vulnerable_patch_release_is_rejected_naming_the_minimum(client, path, version, minimum):
    response = _get(client, path, php_version=version)

    assert response.status_code == 422
    assert f"{minimum}." in response.json()["detail"]


@pytest.mark.parametrize("path, minimum", [(RELEASE, "8.2.35"), *((path, "8.3.36") for path in INERTIA)])
@pytest.mark.parametrize("version", ["8.1", "8.1.99", "8.0", "7.4"])
def test_a_branch_that_never_got_the_fix_is_rejected_naming_the_minimum(client, path, minimum, version):
    response = _get(client, path, php_version=version)

    assert response.status_code == 422
    assert f"The minimum is {minimum}." in response.json()["detail"]


def test_the_release_endpoint_says_why_an_old_laravel_can_not_be_generated(client):
    detail = _get(client, RELEASE, php_version="8.1").json()["detail"]

    assert "only runs on an unfixed PHP branch" in detail


@pytest.mark.parametrize("version", ["8.2", "8.2.35"])
def test_the_starter_kits_need_a_newer_branch_than_the_releases_do(client, version):
    assert _get(client, RELEASE, php_version=version).status_code == 200
    for path in INERTIA:
        response = _get(client, path, php_version=version)
        assert response.status_code == 422
        assert "8.3.36" in response.json()["detail"]


@pytest.mark.parametrize("path", [RELEASE, *INERTIA])
@pytest.mark.parametrize("version", ["8", "8.4.27.1", "8.4-fpm", "latest", "8.4.27\nRUN x"])
def test_anything_but_a_branch_or_a_release_is_rejected(client, path, version):
    assert _get(client, path, php_version=version).status_code == 422


def test_patch_numbers_are_compared_as_numbers():
    assert php_version_error("8.4.100") is None
    assert php_version_error("8.4.3") is not None


def test_a_branch_newer_than_the_table_is_accepted():
    assert php_version_error("8.6") is None
    assert php_version_error("9.0.0") is None


# ── Generated files ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [RELEASE, *INERTIA])
@pytest.mark.parametrize("version", [None, "8.4", "8.4.27", "8.5.12"])
def test_the_images_use_the_version_verbatim_and_default_to_a_pinned_release(client, path, version):
    files = _files(_get(client, path, **({"php_version": version} if version else {})))
    expected = version or "8.4.27"

    sapi = "fpm" if path == "/v2/new-inertia" else "cli"
    assert files["Dockerfile"].startswith(f"FROM php:{expected}-{sapi}-alpine\n")
    if path in INERTIA:
        vite = yaml.safe_load(files["docker-compose.yml"])["services"]["vite"]
        if vite["image"].startswith("php:"):
            assert vite["image"] == f"php:{expected}-cli-alpine"


def test_the_default_is_the_minimum_of_its_branch():
    assert DEFAULT_PHP_VERSION == "8.4.27"
    assert php_version_error(DEFAULT_PHP_VERSION) is None


def test_the_php_settings_limit_what_a_request_can_leave_behind(client):
    ini = _files(_get(client, "/v2/new-inertia"))["docker/php/app.ini"]
    parser = configparser.ConfigParser(comment_prefixes=(";",))
    parser.read_string("[php]\n" + ini)
    settings = parser["php"]

    assert settings["session.upload_progress.enabled"] == "0"
    assert int(settings["max_input_nesting_level"]) < 64
    assert int(settings["max_input_vars"]) > 0
    assert "CVE-2026-109619" in ini


def test_no_template_sets_php_ini_values_per_request():
    # Per-request INI is a confirmed way to exploit CVE-2026-109619.
    for template in installer_service.SCAFFOLD_DIR.iterdir():
        text = template.read_text()
        assert not re.search(r"PHP_(ADMIN_)?VALUE", text), template.name


@pytest.mark.parametrize("path", [RELEASE, *INERTIA])
def test_the_generated_readme_explains_security_updates(client, path):
    readme = _files(_get(client, path))["README.md"]
    section = readme.split("\n## Security updates\n")[1].split("\n## ")[0]

    assert "build --pull" in section
    assert "exec app php -v" in section


# ── The installer's own image and README ─────────────────────────────────────


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "api/Dockerfile"])
def test_the_api_image_refuses_to_build_on_an_unpatched_php(dockerfile):
    text = (REPO / dockerfile).read_text()

    assert f'version_compare(PHP_VERSION, "{MINIMUM_PHP_RELEASES["8.4"]}", "<")' in text


def test_the_api_image_is_rebuilt_without_cache_on_a_schedule_and_on_demand():
    workflow = yaml.safe_load((REPO / ".github/workflows/docker-publish.yml").read_text())
    triggers = workflow[True]  # YAML 1.1 reads the key ``on`` as a boolean
    build = next(s for s in workflow["jobs"]["build-and-push"]["steps"] if s["name"] == "Build and push")

    assert triggers["schedule"][0]["cron"]
    assert "workflow_dispatch" in triggers
    for event in ("schedule", "workflow_dispatch"):
        assert f"github.event_name == '{event}'" in build["with"]["no-cache"]


def test_the_installer_readme_lists_the_same_minimums():
    section = (REPO / "README.md").read_text().split("\n## Security\n")[1].split("\n## ")[0]

    assert re.findall(r"^\| (8\.\d).*\| `([\d.]+)` \|$", section, re.MULTILINE) == list(MINIMUM_PHP_RELEASES.items())
