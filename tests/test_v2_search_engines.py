"""``HIDE_FROM_SEARCH_ENGINES``: a run-time switch that keeps a deploy out of search results."""

import io
import subprocess
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from services import installer_service

STACKS = ["docker-compose.stage.yml", "docker-compose.prod.yml"]
SNIPPET = "/etc/nginx/snippets/search-engines"


@pytest.fixture
def files(monkeypatch) -> dict[str, str]:
    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    response = TestClient(app).get("/v2/new-inertia", params={"app_name": "demo"})
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


@pytest.mark.parametrize("stack", STACKS)
def test_a_deploy_can_be_found_unless_it_says_otherwise(files, stack):
    environment = yaml.safe_load(files[stack])["services"]["app"]["environment"]

    assert environment["HIDE_FROM_SEARCH_ENGINES"] == "${HIDE_FROM_SEARCH_ENGINES:-false}"


@pytest.mark.parametrize(("value", "header"), [("true", True), ("false", False), ("", False), (None, False)])
def test_only_true_writes_the_header(files, tmp_path, value, header):
    bin_dir, snippets = tmp_path / "bin", tmp_path / "snippets"
    bin_dir.mkdir()
    for name in ("su-exec", "php", "find", "chown", "php-fpm", "nginx"):
        # In a container, the watcher around php-fpm ends together with nginx.
        (bin_dir / name).write_text("#!/bin/sh\n" + ('kill -9 "$PPID"\n' if name == "php-fpm" else ""))
        (bin_dir / name).chmod(0o755)
    (tmp_path / "public").mkdir()
    snippets.mkdir()
    (snippets / "search-engines.conf").write_text("left by the start before a restart")
    script = files["docker/prod.entrypoint.sh"]
    assert SNIPPET in script
    (tmp_path / "entrypoint.sh").write_text(script.replace("/etc/nginx/snippets", str(snippets)))
    env = {"PATH": f"{bin_dir}:/bin:/usr/bin"} | ({} if value is None else {"HIDE_FROM_SEARCH_ENGINES": value})

    subprocess.run(["sh", "entrypoint.sh"], cwd=tmp_path, env=env, check=True, capture_output=True)

    written = [path.read_text() for path in snippets.iterdir()]
    assert written == (['add_header X-Robots-Tag "noindex, nofollow" always;\n'] if header else [])


def test_no_location_drops_the_header(files):
    server, *locations = files["docker/nginx.conf"].split("\n    location ")

    assert f"include {SNIPPET}*.conf;" in server
    assert not any("add_header" in location for location in locations)
