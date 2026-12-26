"""
What the production container does with real requests, crashes and stop signals.

Real nginx and php-fpm, with the generated settings and the privileges of the stack, serve a
stand-in for the Laravel app.
"""

import io
import shutil
import subprocess
import tarfile
import time
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service
from services.php_versions import DEFAULT_PHP_VERSION

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="Docker is not running",
)

ROOT = "/var/www/html"
APP = """<?php
if (isset($_GET['slow'])) { sleep(3); }
echo 'the app';
"""


def _docker(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, timeout=180, **kwargs)


def _tar(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path, content in files.items():
            entry = tarfile.TarInfo(path.lstrip("/"))
            entry.size, entry.mode = len(content.encode()), 0o644
            archive.addfile(entry, io.BytesIO(content.encode()))
    return buffer.getvalue()


@pytest.fixture(scope="module")
def project() -> dict[str, str]:
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            path = installer_service.Path(cwd) / cmd[3]
            path.mkdir()
            (path / ".env.example").write_text("APP_KEY=\n")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installer_service, "_run", fake_run)
        patch.setattr(installer_service, "_build_env", lambda: {})
        response = TestClient(app).get("/v2/new-inertia", params={"app_name": "demo"})
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.removeprefix("demo/"): archive.read(name).decode() for name in archive.namelist()}


@pytest.fixture
def container(project):
    service = yaml.safe_load(project["docker-compose.prod.yml"])["services"]["app"]
    files = {
        "/default.conf": project["docker/nginx.conf"],
        "/usr/local/etc/php/conf.d/zz-app.ini": project["docker/php/app.ini"],
        "/usr/local/etc/php-fpm.d/zzz-app.conf": project["docker/php/fpm.conf"],
        f"{ROOT}/docker/prod.entrypoint.sh": project["docker/prod.entrypoint.sh"],
        f"{ROOT}/artisan": "<?php\n",
        f"{ROOT}/public/index.php": APP,
        f"{ROOT}/storage/app/public/upload.php": "<?php echo 'EXEC' . 'UTED';",
        f"{ROOT}/storage/app/public/upload.txt": "a text file",
    }
    start = (
        "apk add --no-cache -q curl nginx su-exec && ln -s ../storage/app/public public/storage"
        # The package brings a file of the same name.
        " && cp /default.conf /etc/nginx/http.d/default.conf && exec sh docker/prod.entrypoint.sh"
    )
    created = _docker(
        "create", "--workdir", ROOT, "--env", "PHP_FPM_MAX_CHILDREN=10", "--env", "PHP_OPCACHE_VALIDATE_TIMESTAMPS=0",
        *(f"--security-opt={option}" for option in service["security_opt"]),
        *(f"--cap-drop={name}" for name in service["cap_drop"]),
        *(f"--cap-add={name}" for name in service["cap_add"]),
        f"php:{DEFAULT_PHP_VERSION}-fpm-alpine", "sh", "-c", start,
    )
    assert created.returncode == 0, created.stderr
    name = created.stdout.decode().strip()
    try:
        assert _docker("cp", "-", f"{name}:/", input=_tar(files)).returncode == 0
        assert _docker("start", name).returncode == 0
        for _ in range(120):
            if _get(name, "/") == (200, "the app"):
                break
            time.sleep(0.5)
        else:
            pytest.fail(_docker("logs", name).stderr.decode()[-2000:])
        yield name
    finally:
        _docker("rm", "--force", "--volumes", name)


def _get(name: str, path: str) -> tuple[int, str]:
    result = _docker("exec", name, "curl", "-s", "-w", "\n%{http_code}", f"http://localhost{path}")
    body, _, status = result.stdout.decode().rpartition("\n")
    return int(status or 0), body


def _exit_code(name: str) -> int:
    """Waits for the container to stop: Docker only restarts one that does."""
    return int(subprocess.run(["docker", "wait", name], capture_output=True, timeout=20).stdout)


def test_only_laravels_entry_point_runs_as_php(container):
    assert _get(container, "/index.php") == (200, "the app")
    assert _get(container, "/any/page") == (200, "the app")
    assert _get(container, "/storage/upload.txt") == (200, "a text file")

    status, body = _get(container, "/storage/upload.php")
    assert status == 404
    assert "EXEC" not in body  # neither run nor shown
    # Laravel gets this one, as an address that it does not know.
    assert _get(container, "/storage/upload.php/x") == (200, "the app")


def test_the_container_stops_when_php_fpm_ends(container):
    # The oldest one is the main process, which starts the others.
    assert _docker("exec", container, "pkill", "-KILL", "-o", "-f", "php-fpm").returncode == 0

    _exit_code(container)
    assert "php-fpm ended" in _docker("logs", container).stdout.decode()


def test_the_container_stops_when_nginx_ends(container):
    _docker("exec", container, "kill", "-TERM", "1")

    _exit_code(container)


def test_a_running_request_finishes_before_the_container_stops(container):
    request = subprocess.Popen(
        ["docker", "exec", container, "curl", "-s", "http://localhost/?slow=1"], stdout=subprocess.PIPE
    )
    time.sleep(1)

    # The image's own signal, which `docker stop` sends too.
    assert _docker("kill", "--signal=QUIT", container).returncode == 0
    assert request.communicate(timeout=20)[0] == b"the app"
    assert _exit_code(container) == 0
