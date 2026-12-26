"""The production image: what its stages leave behind, and the caches its containers build."""

import io
import re
import subprocess
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DBS = ["sqlite", "postgres", "mariadb", "mysql"]
STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
OPTIMIZE = "su-exec www-data php artisan optimize"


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


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


def _stages(dockerfile: str) -> dict[str, tuple[str, str]]:
    """Each stage by name (the last one is ``""``): its parent, and its instructions without comments."""
    stages = {}
    code = re.sub(r"(?m)^\s*#.*\n", "", dockerfile).replace("\\\n", " ")
    for stage in re.split(r"(?m)^FROM ", code)[1:]:
        head, body = stage.split("\n", 1)
        parent, _, name = head.partition(" AS ")
        stages[name] = (parent, body)
    return stages


@pytest.mark.parametrize("db", DBS)
def test_the_deployed_image_has_no_build_tools(client, db):
    stages = _stages(_files(client, db=db)["Dockerfile"])
    parent, body = stages[""]

    assert parent == "base"
    for tool in ("nodejs", "npm", "git", "composer install"):
        assert tool not in stages["base"][1] + body, tool
    assert "node_modules" not in body and "/usr/bin/composer" not in body
    # The compilers' headers go in the same layer that brings them.
    install = next(line for line in stages["base"][1].splitlines() if "docker-php-ext-install" in line)
    assert "--virtual .build-deps" in install and "apk del --no-network .build-deps" in install
    assert not re.search(r"-dev\b", install.split("--virtual")[0])


def test_dependencies_are_installed_from_the_lock_files_before_the_code_is_copied(client):
    stages = _stages(_files(client)["Dockerfile"])
    vendor, assets = stages["vendor"][1], stages["assets"][1]

    assert "COPY composer.json composer.lock ./" in vendor and "COPY . ." not in vendor
    assert assets.index("COPY package.json package-lock.json") < assets.index("RUN npm ci") < assets.index("COPY . .")


def test_only_the_dev_stack_uses_the_dev_stage(client):
    files = _files(client)

    assert yaml.safe_load(files["docker-compose.yml"])["services"]["app"]["build"]["target"] == "dev"
    for stack in STACKS:
        assert yaml.safe_load(files[stack])["services"]["app"]["build"] == "."


def test_only_development_checks_whether_files_changed(client):
    files = _files(client)
    stages = _stages(files["Dockerfile"])

    assert "opcache.validate_timestamps = ${PHP_OPCACHE_VALIDATE_TIMESTAMPS}" in files["docker/php/app.ini"]
    assert "PHP_OPCACHE_VALIDATE_TIMESTAMPS=0" in stages["base"][1]
    assert "PHP_OPCACHE_VALIDATE_TIMESTAMPS=1" in stages["dev"][1]
    assert "PHP_OPCACHE_VALIDATE_TIMESTAMPS" not in stages[""][1]


def test_the_number_of_php_processes_has_the_same_default_everywhere(client):
    files = _files(client)

    assert "pm.max_children = ${PHP_FPM_MAX_CHILDREN}" in files["docker/php/fpm.conf"]
    assert "PHP_FPM_MAX_CHILDREN=10" in files["Dockerfile"]
    for stack in STACKS:
        environment = yaml.safe_load(files[stack])["services"]["app"]["environment"]
        assert environment["PHP_FPM_MAX_CHILDREN"] == "${PHP_FPM_MAX_CHILDREN:-10}"


@pytest.mark.parametrize("path", ["bootstrap/cache/packages.php", "storage/framework/views/1a2b.php", "storage/framework/sessions/x"])
def test_the_caches_of_the_development_app_stay_out_of_the_image(client, path):
    from test_v2_dockerignore import _is_ignored

    assert _is_ignored(path, _files(client)[".dockerignore"])


def _boot(client, tmp_path, *args: str) -> list[str]:
    """Runs the entrypoint with stand-ins that print their command, and the variables a cache depends on."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("su-exec", "php", "find", "chown", "php-fpm", "nginx"):
        # In a container, the watcher around php-fpm ends together with nginx.
        end = 'kill -9 "$PPID"\n' if name == "php-fpm" else ""
        (bin_dir / name).write_text(f'#!/bin/sh\necho "{name} $*|$APP_CONFIG_CACHE|$LOG_STDERR_STREAM"\n{end}')
        (bin_dir / name).chmod(0o755)
    (tmp_path / "public").mkdir()
    (tmp_path / "entrypoint.sh").write_text(_files(client, db="mysql")["docker/prod.entrypoint.sh"])
    result = subprocess.run(
        ["sh", "entrypoint.sh", *args], cwd=tmp_path, env={"PATH": f"{bin_dir}:/bin:/usr/bin"}, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def test_the_web_container_caches_before_it_serves(client, tmp_path):
    lines = _boot(client, tmp_path)

    assert next(i for i, line in enumerate(lines) if line.startswith("chown") or line.startswith("find")) < lines.index(f"{OPTIMIZE}||")
    assert lines.index(f"{OPTIMIZE}||") < next(i for i, line in enumerate(lines) if line.startswith("php-fpm"))


def test_only_the_main_command_of_a_background_container_logs_to_its_own_descriptor(client, tmp_path):
    lines = _boot(client, tmp_path, "php", "artisan", "schedule:work")
    own = "|bootstrap/cache/config-worker.php|php://fd/3"

    # `docker compose exec` starts a process without that descriptor, which reads the first cache.
    assert lines.index(f"{OPTIMIZE}||") < lines.index(f"su-exec www-data php artisan config:cache{own}")
    assert lines[-1] == f"su-exec www-data php artisan schedule:work{own}"


def test_the_readme_says_how_a_change_takes_effect(client):
    section = _files(client)["README.md"].split("\n### Caches and PHP processes\n")[1].split("\n### ")[0]

    assert "`env()` only in the files in `config/`" in section and "`PHP_FPM_MAX_CHILDREN`" in section
