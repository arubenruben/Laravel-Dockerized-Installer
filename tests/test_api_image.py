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


def test_the_api_cannot_change_its_own_code():
    """A generation runs the code of its packages as the API's user."""
    api = DOCKERFILE.split("\nFROM api AS space\n")[0]
    steps, _, after = api.partition("\nUSER user\n")

    assert "COPY api/ api/" in steps and "uv sync" in steps
    assert "--chown" not in DOCKERFILE and "RUN" not in after and "COPY" not in after
    assert "USER" not in DOCKERFILE.split("\nFROM api AS space\n")[1]


def test_nothing_that_was_downloaded_is_piped_into_an_interpreter():
    assert not re.search(r"curl[^&]*\|", DOCKERFILE)


def test_the_container_of_the_api_has_no_privileges():
    service = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["api"]

    assert service["cap_drop"] == ["ALL"] and "cap_add" not in service
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["mem_limit"] and service["healthcheck"]


@pytest.mark.parametrize("path", sorted((REPO / ".github/workflows").glob("*.yml")), ids=lambda path: path.name)
def test_a_workflow_runs_fixed_versions_with_few_rights(path):
    text = path.read_text()

    # A tag can be moved to other code; a commit can't.
    actions = re.findall(r"uses: (.+)", text)
    assert actions and all(re.fullmatch(r"\S+@[0-9a-f]{40} # v[\d.]+", action) for action in actions), actions
    for job in yaml.safe_load(text)["jobs"].values():
        assert job["permissions"]["contents"] == "read"
        checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
        assert checkout["with"]["persist-credentials"] is False
