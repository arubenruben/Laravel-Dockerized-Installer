"""
``install_boost=true`` adds ``laravel/boost`` to the generated project, as a dev dependency, and
leaves the server's global Composer directory alone. ``_run`` is replaced by a recorder.
"""

import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service

DISCOVER = ["php", "artisan", "package:discover", "--ansi"]


class Call:
    def __init__(self, cmd, cwd):
        self.cmd = cmd
        self.cwd = str(cwd)


@pytest.fixture
def calls(monkeypatch):
    recorded: list[Call] = []

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        recorded.append(Call(cmd, cwd))
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return recorded


def _generate(version: str, **params) -> zipfile.ZipFile:
    response = TestClient(app).get(f"/{version}/new-inertia", params={"app_name": "demo", "db": "sqlite", **params})
    assert response.status_code == 200, response.text
    return zipfile.ZipFile(io.BytesIO(response.content))


def _index(calls, *prefix) -> int:
    return next(i for i, call in enumerate(calls) if call.cmd[: len(prefix)] == list(prefix))


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_boost_becomes_a_dev_dependency_of_the_project(calls, version):
    _generate(version, install_boost="true")

    create = _index(calls, "composer", "create-project")
    require = _index(calls, "composer", "require", "laravel/boost")
    install_features = _index(calls, "php", "artisan", "install:features")
    assert create < require < install_features
    assert {"--dev", "--no-interaction", "--no-scripts"} <= set(calls[require].cmd)
    assert calls[require].cwd.endswith("/demo")
    assert calls[require + 1].cmd == DISCOVER


def test_boost_comes_after_the_other_optional_packages(calls):
    _generate("v2", install_boost="true", testing_framework="pest", queue="redis", horizon="true")

    packages = [call.cmd[2] for call in calls if call.cmd[:2] == ["composer", "require"]]
    assert packages.index("laravel/boost") > max(
        packages.index(name) for name in ("pestphp/pest", "predis/predis", "laravel/horizon")
    )


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("boost", ["true", "false"])
def test_nothing_is_installed_globally(calls, version, boost):
    _generate(version, install_boost=boost)

    assert not any("global" in call.cmd for call in calls)


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_without_the_option_there_is_no_boost(calls, version):
    readme = _generate(version).read("demo/README.md").decode()

    assert not any("laravel/boost" in call.cmd for call in calls)
    assert "Boost" not in readme


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_the_readme_says_how_to_configure_the_agents(calls, version):
    readme = _generate(version, install_boost="true").read("demo/README.md").decode()
    section = readme.split("\n## Laravel Boost\n")[1].split("\n## ")[0]

    assert "php artisan boost:install" in section
