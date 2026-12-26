"""The installer's own project files and image, which the other tests don't build."""

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = (REPO / "Dockerfile").read_text()
PYPROJECT = tomllib.loads((REPO / "pyproject.toml").read_text())


def test_the_python_version_is_the_same_everywhere():
    version = (REPO / ".python-version").read_text().strip()

    assert PYPROJECT["project"]["requires-python"] == f">={version}"
    assert f"\nFROM python:{version}-slim AS api\n" in DOCKERFILE


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_the_lock_file_matches_the_project():
    result = subprocess.run(["uv", "lock", "--check"], cwd=REPO, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_image_installs_the_locked_versions_without_the_tests_tools():
    assert "uv sync --locked --no-dev" in DOCKERFILE
    assert "pytest" not in " ".join(PYPROJECT["project"]["dependencies"])


def test_the_space_gets_the_last_target_and_ghcr_the_api():
    # Hugging Face can't choose a target, so it builds the last one.
    assert re.findall(r"^FROM .* AS (\w+)$", DOCKERFILE, re.M)[-1] == "space"

    workflow = yaml.safe_load((REPO / ".github/workflows/docker-publish.yml").read_text())
    build = next(s for s in workflow["jobs"]["build-and-push"]["steps"] if s["name"] == "Build and push")
    assert build["with"]["target"] == "api" and build["with"]["context"] == "."


def test_only_named_files_reach_the_build():
    rules = [line for line in (REPO / ".dockerignore").read_text().splitlines() if line and not line.startswith("#")]

    assert rules[0] == "*"
    assert {rule[1:] for rule in rules if rule.startswith("!")} == {"pyproject.toml", "uv.lock", "api"}
    assert "api/.env*" in rules
