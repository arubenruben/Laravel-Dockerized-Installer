"""The repository's own GitHub Actions: nothing is published without a green test run."""

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"


def _workflow(name: str) -> dict:
    workflow = yaml.safe_load((WORKFLOWS / name).read_text())
    return {**workflow, "on": workflow.get("on", workflow.get(True))}  # YAML 1.1 reads the key `on` as a boolean


def test_everything_that_publishes_waits_for_the_tests():
    jobs = _workflow("docker-publish.yml")["jobs"]

    assert jobs["test"]["uses"] == "./.github/workflows/tests.yml"
    assert {name for name, job in jobs.items() if job.get("needs") == "test"} == {"build-and-push", "sync-space"}
    assert "if" not in jobs["build-and-push"]  # e.g. `always()` would publish after a red run


def test_no_other_workflow_publishes():
    for path in WORKFLOWS.glob("*.yml"):
        if path.name != "docker-publish.yml":
            text = path.read_text()
            assert "secrets." not in text and "packages: write" not in text and "push: true" not in text, path.name


def test_only_the_main_branch_reaches_the_space():
    condition = _workflow("docker-publish.yml")["jobs"]["sync-space"]["if"]

    assert "refs/heads/master" in condition and "refs/heads/main" in condition
    assert "develop" not in condition and "pull_request" not in condition


def test_every_pull_request_runs_the_tests_once():
    publish, tests = _workflow("docker-publish.yml")["on"], _workflow("tests.yml")["on"]

    assert "workflow_call" in tests
    # The branches that docker-publish.yml covers are the ones that tests.yml leaves to it.
    assert publish["pull_request"]["branches"] == tests["pull_request"]["branches-ignore"]


def test_no_workflow_runs_on_a_schedule():
    for path in WORKFLOWS.glob("*.yml"):
        assert "schedule" not in _workflow(path.name)["on"], path.name


def test_the_smoke_test_runs_when_the_templates_change_and_by_hand():
    smoke = _workflow("smoke.yml")

    assert "workflow_dispatch" in smoke["on"]
    assert {"api/scaffold/**", "api/services/installer_service.py", "api/Dockerfile"} <= set(smoke["on"]["pull_request"]["paths"])
    for path in smoke["on"]["pull_request"]["paths"]:
        assert (REPO / path.removesuffix("/**")).exists(), path


def test_the_smoke_test_covers_every_kit_and_database():
    matrix = _workflow("smoke.yml")["jobs"]["smoke"]["strategy"]["matrix"]["include"]
    queries = [dict(pair.split("=") for pair in entry["query"].split("&")) for entry in matrix]

    assert {query["starter_kit"] for query in queries} == {"react", "vue", "livewire"}
    assert {query["db"] for query in queries} == {"mysql", "postgres", "sqlite"}
    assert {query["queue"] for query in queries} == {"redis", "database", "sync"}


@pytest.mark.parametrize("ecosystem", ["github-actions", "pip", "docker"])
def test_dependabot_groups_its_updates_and_waits(ecosystem):
    updates = yaml.safe_load((REPO / ".github/dependabot.yml").read_text())["updates"]
    (update,) = [update for update in updates if update["package-ecosystem"] == ecosystem]

    assert update["schedule"]["interval"] == "weekly"
    assert update["cooldown"]["default-days"] == 5
    assert [group["patterns"] for group in update["groups"].values()] == [["*"]]
    for directory in update.get("directories", [update.get("directory")]):
        assert (REPO / directory.strip("/")).is_dir()
