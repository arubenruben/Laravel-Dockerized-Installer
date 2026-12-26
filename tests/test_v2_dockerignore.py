"""
The generated ``.dockerignore`` against the generated ``Dockerfile``.

A file the build reads must reach the build context, or ``docker build .`` fails in every
generated project; local state (secrets, uploads, dev-server files) must not reach the image.
"""

import re

import pytest
from jinja2 import Environment, FileSystemLoader

from services.installer_service import INERTIA_SERVER_TEMPLATES_V2, SCAFFOLD_DIR

DBS = ["sqlite", "postgres", "mariadb", "mysql"]


def _render(dest: str, db: str = "mysql") -> str:
    """The generated file ``dest``, rendered from the template v2 uses for it."""
    template = next(entry[0] for entry in INERTIA_SERVER_TEMPLATES_V2 if entry[1] == dest)
    env = Environment(loader=FileSystemLoader(str(SCAFFOLD_DIR)))
    return env.get_template(template).render(php_version="8.4", db=db, horizon=False)


def _pattern_regex(pattern: str) -> re.Pattern:
    """A ``.dockerignore`` pattern: anchored at the context root, ``*`` stops at ``/``, ``**`` does not.

    A match on a directory covers everything below it.
    """
    regex = ""
    for token in re.findall(r"\*\*/|\*\*|\*|\?|[^*?]+", pattern.strip("/")):
        regex += {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(token) or re.escape(token)
    return re.compile(rf"{regex}(?:/.*)?")


def _is_ignored(path: str, dockerignore: str) -> bool:
    """Docker's rule: the last pattern that matches decides; ``!`` re-includes."""
    ignored = False
    for line in dockerignore.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if _pattern_regex(line.lstrip("!")).fullmatch(path):
            ignored = not negated
    return ignored


def _files_read_by_the_build(dockerfile: str) -> set[str]:
    """Sources of ``COPY`` (except from other images) and of ``cp`` inside ``RUN``."""
    files = set()
    for line in dockerfile.splitlines():
        if copy := re.match(r"COPY\s+(?!--from)(.+)", line):
            files.update(copy.group(1).split()[:-1])
        files.update(re.findall(r"\bcp\s+(\S+)\s+\S+", line))
    return files - {"."}


@pytest.fixture
def dockerignore() -> str:
    return _render(".dockerignore")


@pytest.mark.parametrize("db", DBS)
def test_every_file_the_dockerfile_reads_is_in_the_build_context(dockerignore, db):
    read = _files_read_by_the_build(_render("Dockerfile", db))

    assert {".env.example", "docker/nginx.conf", "docker/php/app.ini"} <= read
    assert [path for path in sorted(read) if _is_ignored(path, dockerignore)] == []


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.docker",
        ".env.prod",
        "public/hot",
        "public/storage",
        "public/build/manifest.json",
        "storage/app/private/invoice.pdf",
        "storage/app/public/avatars/1.png",
        "storage/logs/laravel.log",
        "database/database.sqlite",
        "database/database.sqlite-wal",
        "vendor/autoload.php",
        "node_modules/vite/package.json",
    ],
)
def test_local_state_stays_out_of_the_image(dockerignore, path):
    assert _is_ignored(path, dockerignore)


@pytest.mark.parametrize(
    "path",
    [
        "composer.json",
        "package.json",
        "public/index.php",
        "database/migrations/0001_01_01_000000_create_users_table.php",
        "storage/app/.gitignore",
        "storage/framework/views/.gitignore",
        "docker/prod.entrypoint.sh",
    ],
)
def test_the_application_itself_reaches_the_image(dockerignore, path):
    assert not _is_ignored(path, dockerignore)
