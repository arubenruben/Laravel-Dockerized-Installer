"""
The patches to the starter kits' ``vite.config``: fonts come from npm instead of a CDN, and the
dev server advertises an address the browser can reach.
"""

import logging

import pytest

from services import installer_service

# The parts the patches touch, as the react / vue kits (.ts) and the Livewire ones (.js) ship them.
KIT_CONFIG = """import tailwindcss from '@tailwindcss/vite';
import laravel from 'laravel-vite-plugin';
import { bunny } from 'laravel-vite-plugin/fonts';
import { defineConfig, lazyPlugins } from 'vite-plus';

export default defineConfig({
    plugins: lazyPlugins(() => [
        laravel({
            input: ['resources/css/app.css', 'resources/js/app.ts'],
            refresh: true,
            fonts: [
                bunny('Instrument Sans', {
                    weights: [400, 500, 600],
                }),
            ],
        }),
        tailwindcss(),
    ]),
    server: {
        watch: {
            ignored: ['**/vendor/**'],
        },
    },
});
"""
NAMES = ["vite.config.ts", "vite.config.js"]


def _write(project_dir, name="vite.config.ts", content=KIT_CONFIG):
    path = project_dir / name
    path.write_text(content)
    return path


# ── Fonts ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", NAMES)
def test_the_font_comes_from_an_npm_package_with_the_same_options(tmp_path, caplog, name):
    path = _write(tmp_path, name)

    assert installer_service._use_npm_fonts(tmp_path) == ["@fontsource/instrument-sans"]

    assert path.read_text() == KIT_CONFIG.replace("bunny", "fontsource")
    assert not caplog.records


def test_every_font_is_replaced(tmp_path):
    path = _write(tmp_path, content=KIT_CONFIG.replace("            ],\n", "                bunny(\"JetBrains Mono\"),\n            ],\n", 1))

    assert installer_service._use_npm_fonts(tmp_path) == ["@fontsource/instrument-sans", "@fontsource/jetbrains-mono"]
    assert "bunny" not in path.read_text()


@pytest.mark.parametrize(
    "content",
    [
        KIT_CONFIG.replace("bunny", "google"),
        KIT_CONFIG.replace("{ bunny }", "{ bunny, local }"),
        KIT_CONFIG.replace("bunny('Instrument Sans', {", "bunny(FONT, {"),
    ],
    ids=["another provider", "another import", "another call"],
)
def test_a_remote_font_the_patch_does_not_know_is_logged(tmp_path, caplog, content):
    _write(tmp_path, content=content)

    with caplog.at_level(logging.WARNING):
        installer_service._use_npm_fonts(tmp_path)

    assert "remote font provider" in caplog.text


# ── Dev server ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", NAMES)
def test_the_address_goes_into_the_server_block_the_kit_ships(tmp_path, name):
    path = _write(tmp_path, name)

    installer_service._configure_vite_dev_server(tmp_path)

    patched = path.read_text()
    server = patched.split("    server: {\n")[1]
    assert patched.count("server: {") == 1
    assert server.startswith("        host: '0.0.0.0',\n        hmr: {\n            host: 'localhost',\n        },\n        watch: {")


def test_a_server_block_is_added_when_there_is_none(tmp_path):
    start = KIT_CONFIG.index("    server: {")
    path = _write(tmp_path, content=KIT_CONFIG[:start] + "});\n")

    installer_service._configure_vite_dev_server(tmp_path)

    patched = path.read_text()
    assert "defineConfig({\n    server: {\n        host: '0.0.0.0',\n" in patched
    assert patched.count("{") == patched.count("}")


def test_the_patches_are_idempotent(tmp_path):
    path = _write(tmp_path)
    installer_service._use_npm_fonts(tmp_path)
    installer_service._configure_vite_dev_server(tmp_path)
    once = path.read_text()

    assert installer_service._use_npm_fonts(tmp_path) == []
    installer_service._configure_vite_dev_server(tmp_path)

    assert path.read_text() == once


def test_a_server_block_the_patch_does_not_recognise_is_logged(tmp_path, caplog):
    _write(tmp_path, content=KIT_CONFIG.replace("    server: {", "    server: createServer({"))

    installer_service._configure_vite_dev_server(tmp_path)

    assert "server.hmr.host" in caplog.text


def test_a_project_without_vite_is_left_alone(tmp_path):
    assert installer_service._use_npm_fonts(tmp_path) == []
    installer_service._configure_vite_dev_server(tmp_path)
    assert not list(tmp_path.iterdir())


# ── The generation flow ──────────────────────────────────────────────────────


@pytest.mark.parametrize("name", NAMES)
def test_the_packages_are_installed_before_chisel_builds_the_assets(monkeypatch, name):
    commands: list[list[str]] = []

    def fake_run(cmd, *, cwd, env, timeout, check=True):
        commands.append(cmd)
        if cmd[:2] == ["composer", "create-project"]:
            project = installer_service.Path(cwd) / cmd[3]
            project.mkdir()
            (project / ".env.example").write_text("APP_KEY=\n")
            _write(project, name)

    monkeypatch.setattr(installer_service, "_run", fake_run)
    monkeypatch.setattr(installer_service, "_build_env", lambda: {})
    context = {
        "php_version": "8.4", "app_port": "8000", "db": "sqlite", "app_name": "demo", "starter_kit": "react",
        "auth_provider": "laravel", "teams": False, "testing_framework": "phpunit", "install_boost": False,
    }
    installer_service._build_inertia_project_zip_sync(context)

    install = commands.index(["npm", "install", "--save-dev", "@fontsource/instrument-sans"])
    assert install < next(i for i, cmd in enumerate(commands) if "install:features" in cmd)
