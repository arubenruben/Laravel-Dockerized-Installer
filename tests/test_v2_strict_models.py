"""``strict_models=true``: lazy loading a relation throws outside production."""

import re

import pytest

from services.installer_service import _prevent_lazy_loading

LINE = "Model::preventLazyLoading(! app()->isProduction());"
PROVIDER = """<?php

namespace App\\Providers;

use Carbon\\CarbonImmutable;
use Illuminate\\Support\\Facades\\Date;
use Illuminate\\Support\\ServiceProvider;

class AppServiceProvider extends ServiceProvider
{
    public function boot(): void
    {
        $this->configureDefaults();
    }

    protected function configureDefaults(): void
    {
        Date::use(CarbonImmutable::class);
    }
}
"""


def _patch(tmp_path, source: str) -> str:
    provider = tmp_path / "app" / "Providers" / "AppServiceProvider.php"
    provider.parent.mkdir(parents=True, exist_ok=True)
    provider.write_text(source)
    _prevent_lazy_loading(tmp_path)
    return provider.read_text()


def test_it_goes_with_the_other_defaults(tmp_path):
    patched = _patch(tmp_path, PROVIDER)

    assert LINE in patched.split("function configureDefaults(): void")[1]
    imports = re.findall(r"^use (.+);$", patched, re.MULTILINE)
    assert "Illuminate\\Database\\Eloquent\\Model" in imports and imports == sorted(imports, key=str.lower)
    assert _patch(tmp_path, patched) == patched


def test_a_provider_without_defaults_gets_it_in_boot(tmp_path):
    patched = _patch(tmp_path, PROVIDER.replace("configureDefaults(): void", "other(): void"))

    assert LINE in patched.split("function boot(): void")[1].split("function other")[0]


def test_a_provider_that_cannot_be_patched_is_an_error(tmp_path):
    with pytest.raises(RuntimeError, match="preventLazyLoading"):
        _patch(tmp_path, PROVIDER.replace("function ", "function my"))


def test_a_project_without_a_provider_is_skipped(tmp_path):
    _prevent_lazy_loading(tmp_path)

    assert list(tmp_path.iterdir()) == []
