"""The tests of a generated project must not touch the development database.

Docker Compose sets ``DB_*`` in the dev container. Laravel reads ``$_SERVER`` before ``$_ENV``, so
those variables won over the ``<env>`` entries of ``phpunit.xml``, and ``RefreshDatabase`` emptied
the development database. ``<server>`` entries do win.
"""

import xml.etree.ElementTree as ET

from services.installer_service import _isolate_tests

PHPUNIT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<phpunit bootstrap="vendor/autoload.php">
    <php>
        <env name="APP_ENV" value="testing"/>
        <env name="DB_CONNECTION" value="sqlite" force="true"/>
        <env name="DB_DATABASE" value=":memory:"/>
        <server name="ALREADY" value="there"/>
    </php>
</phpunit>
"""


def test_every_setting_becomes_a_server_variable(tmp_path):
    config = tmp_path / "phpunit.xml"
    config.write_text(PHPUNIT_XML)

    _isolate_tests(tmp_path)

    php = ET.fromstring(config.read_text().encode()).find("php")
    assert php.findall("env") == []
    assert {entry.get("name"): entry.get("value") for entry in php.findall("server")} == {
        "APP_ENV": "testing",
        "DB_CONNECTION": "sqlite",
        "DB_DATABASE": ":memory:",
        "ALREADY": "there",
    }


def test_a_config_without_settings_is_left_alone_with_a_warning(tmp_path, caplog):
    config = tmp_path / "phpunit.xml"
    config.write_text("<phpunit/>")

    _isolate_tests(tmp_path)

    assert config.read_text() == "<phpunit/>"
    assert "development database" in caplog.text


def test_a_project_without_a_config_is_skipped(tmp_path):
    _isolate_tests(tmp_path)

    assert list(tmp_path.iterdir()) == []
