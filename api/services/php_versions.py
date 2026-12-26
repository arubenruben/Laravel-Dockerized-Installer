"""
The PHP releases a generated project may run on.

When PHP publishes the next security release, bump the entry of each supported branch here,
and the check in the Dockerfile: the parameter defaults, the validation, its error messages and
the generated README all follow from this table.
"""

import re
from typing import Optional

# The oldest release of each branch that has the latest security fixes, from
# https://www.php.net/ChangeLog-8.php. Only these branches are accepted: the starter kits' lock
# file gets Symfony 8 packages, which need PHP 8.4.1, and a newer branch has to be tried first.
MINIMUM_PHP_RELEASES: dict[str, str] = {
    "8.4": "8.4.29",
    "8.5": "8.5.14",
}

# Pinned to a patch release, so the default output is safe whatever base image a host has cached.
DEFAULT_PHP_VERSION = MINIMUM_PHP_RELEASES["8.4"]

# A branch (``8.4``) or a patch release (``8.4.29``): both are tags of the official image.
PHP_VERSION_PATTERN = r"^\d+\.\d+(\.\d+)?$"

PHP_VERSION_DESCRIPTION = (
    "PHP version of the generated images, used verbatim in the image tag: a patch release "
    f"(`{DEFAULT_PHP_VERSION}`) or a branch (`8.4`, whose tag follows the latest release each time "
    "the base image is pulled). Other branches, and releases without the latest security fixes, "
    "are rejected with a `422`; the oldest accepted releases are "
    + ", ".join(f"`{release}`" for release in MINIMUM_PHP_RELEASES.values())
    + "."
)


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def php_version_error(version: str) -> Optional[str]:
    """Why ``version`` can't be used, naming what can, or ``None`` when it can."""
    parts = _parts(version)
    branch = ".".join(map(str, parts[:2]))
    minimum = MINIMUM_PHP_RELEASES.get(branch)

    if minimum is None:
        *others, last = MINIMUM_PHP_RELEASES
        return (
            f"PHP {version} is not supported. Use {', '.join(others)} or {last}: "
            f"the minimum is {MINIMUM_PHP_RELEASES[min(MINIMUM_PHP_RELEASES, key=_parts)]}."
        )
    if len(parts) == 3 and parts < _parts(minimum):
        return f"PHP {version} misses security fixes. The minimum for PHP {branch} is {minimum}."
    return None
