"""
The PHP releases a generated project may run on.

When PHP publishes the next security release, bump the entry of each supported branch here:
the parameter defaults, the validation, and its error messages all follow from this table.
"""

import re
from typing import Optional

# First release of each branch with the fixes for CVE-2026-109618 and CVE-2026-109619, two
# unauthenticated remote code executions. Branches below the oldest one listed never got them.
MINIMUM_PHP_RELEASES: dict[str, str] = {
    "8.2": "8.2.35",
    "8.3": "8.3.36",
    "8.4": "8.4.27",
    "8.5": "8.5.12",
}

# Pinned to a patch release, so the default output is safe whatever base image a host has cached.
DEFAULT_PHP_VERSION = MINIMUM_PHP_RELEASES["8.4"]

# The oldest branch the Laravel version of the starter kits runs on.
INERTIA_MINIMUM_PHP_BRANCH = "8.3"

# A branch (``8.4``) or a patch release (``8.4.27``): both are tags of the official image.
PHP_VERSION_PATTERN = r"^\d+\.\d+(\.\d+)?$"

PHP_VERSION_DESCRIPTION = (
    "PHP version of the generated images, used verbatim in the image tag: a patch release "
    f"(`{DEFAULT_PHP_VERSION}`) or a branch (`8.4`, whose tag follows the latest release each time "
    "the base image is pulled). Versions without the fixes for CVE-2026-109618 and CVE-2026-109619 "
    "are rejected with a `422`; the first fixed releases are "
    + ", ".join(f"`{release}`" for release in MINIMUM_PHP_RELEASES.values())
    + "."
)


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def php_version_error(version: str, minimum_branch: Optional[str] = None) -> Optional[str]:
    """Why ``version`` can't be used, naming the minimum that can, or ``None`` when it can.

    ``minimum_branch`` raises the oldest accepted branch above the oldest patched one. Branches
    newer than the table are accepted: they were released with the fixes.
    """
    oldest_patched = min(MINIMUM_PHP_RELEASES, key=_parts)
    oldest = max(oldest_patched, minimum_branch or oldest_patched, key=_parts)
    branch = _parts(version)[:2]

    if branch < _parts(oldest_patched):
        return (
            f"PHP {version} has no release that fixes CVE-2026-109618 and CVE-2026-109619 "
            f"(remote code execution). The minimum is {MINIMUM_PHP_RELEASES[oldest]}."
        )
    if branch < _parts(oldest):
        return (
            f"PHP {version} is not supported by the Laravel version of the starter kits. "
            f"The minimum is {MINIMUM_PHP_RELEASES[oldest]}."
        )

    minimum = MINIMUM_PHP_RELEASES.get(".".join(map(str, branch)))
    if minimum and len(_parts(version)) == 3 and _parts(version) < _parts(minimum):
        return (
            f"PHP {version} is vulnerable to CVE-2026-109618 and CVE-2026-109619 (remote code "
            f"execution). The minimum for this branch is {minimum}."
        )
    return None
