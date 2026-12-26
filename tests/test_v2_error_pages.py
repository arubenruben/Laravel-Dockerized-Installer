"""``error_pages=true``: errors as pages of the app, and a page for maintenance mode.

What the pages do is tested in the generated project, by the test that comes with them.
"""

import io
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from main import app
from services import installer_service

PROVIDER = """<?php

namespace App\\Providers;

use Illuminate\\Support\\Facades\\URL;
use Illuminate\\Support\\ServiceProvider;

class AppServiceProvider extends ServiceProvider
{
    public function boot(): void
    {
        //
    }
}
"""
TEST = "tests/Feature/ErrorPagesTest.php"
PAGES = {
    "react": {"resources/js/pages/errors/Show.tsx", "app/Exceptions/ErrorPage.php"},
    "vue": {"resources/js/pages/errors/Show.vue", "app/Exceptions/ErrorPage.php"},
    "livewire": {f"resources/views/errors/{status}.blade.php" for status in (403, 404, 500)}
    | {"resources/views/components/error-page.blade.php"},
}
PAGES["livewire-class-components"] = PAGES["livewire"]
ALL = set().union(*PAGES.values()) | {TEST, "resources/views/errors/503.blade.php"}


@pytest.fixture
def client(monkeypatch):
    client = TestClient(app)
    client.commands = []
    client.provider = PROVIDER

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        if cmd[:2] == ["composer", "create-project"]:
            client.project = installer_service.Path(cwd) / cmd[3]
            for path, content in {
                ".env.example": "APP_KEY=\n",
                "routes/web.php": "<?php\n\nrequire __DIR__.'/settings.php';\n",
                "app/Providers/AppServiceProvider.php": client.provider,
            }.items():
                (client.project / path).parent.mkdir(parents=True, exist_ok=True)
                (client.project / path).write_text(content)
        client.commands.append((cmd, (client.project / TEST).is_file()))

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    return client


def _files(client, **params) -> dict[str, str]:
    response = client.get("/v2/new-inertia", params={"app_name": "demo", **params})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return {name.split("/", 1)[1]: archive.read(name).decode() for name in archive.namelist()}


@pytest.mark.parametrize("kit", PAGES)
def test_each_kit_gets_its_own_pages(client, kit):
    files = _files(client, starter_kit=kit, error_pages="true")

    assert files.keys() & ALL == PAGES[kit] | {TEST, "resources/views/errors/503.blade.php"}
    assert files["routes/web.php"].endswith("\nRoute::fallback(fn () => abort(404));\n")


@pytest.mark.parametrize("kit", ["react", "vue"])
def test_inertia_is_told_about_the_page(client, kit):
    provider = _files(client, starter_kit=kit, error_pages="true")["app/Providers/AppServiceProvider.php"]

    assert "Inertia::handleExceptionsUsing(new ErrorPage);" in provider.split("function boot(): void\n    {\n")[1]
    imports = re.findall(r"^use (.+);$", provider, re.MULTILINE)
    assert {"App\\Exceptions\\ErrorPage", "Inertia\\Inertia"} <= set(imports)
    assert imports == sorted(imports, key=str.lower)


def test_a_provider_that_cannot_be_patched_is_an_error(client):
    client.provider = PROVIDER.replace("boot()", "start()")

    assert client.get("/v2/new-inertia", params={"error_pages": "true"}).status_code == 500


@pytest.mark.parametrize("kit", PAGES)
def test_nothing_is_added_unless_asked_for(client, kit):
    files = _files(client, starter_kit=kit)

    assert not files.keys() & ALL
    assert "fallback" not in files["routes/web.php"]
    assert "ErrorPage" not in files["app/Providers/AppServiceProvider.php"]
    assert "aintenance mode" not in files["README.md"] and "## Error pages" not in files["README.md"]


def test_they_are_there_before_the_formatters_and_the_pest_conversion_run(client):
    _files(client, testing_framework="pest", error_pages="true")
    there = {key: written for cmd, written in client.commands for key in ("install:features", "--drift") if key in cmd}

    assert there == {"install:features": True, "--drift": True}


def test_the_maintenance_page_needs_no_other_file(client):
    page = _files(client, error_pages="true")["resources/views/errors/503.blade.php"]

    assert not re.search(r"@vite|@fonts|<script|<link|<img|url\(", page)


@pytest.mark.parametrize("kit", PAGES)
def test_the_readme_explains_both(client, kit):
    readme = _files(client, starter_kit=kit, error_pages="true")["README.md"]
    section = readme.split("\n## Error pages\n")[1].split("\n## ")[0]

    assert any(path in section for path in PAGES[kit])
    assert 'php artisan down --render="errors::503"' in readme.split("\n### Maintenance mode\n")[1].split("\n### ")[0]
