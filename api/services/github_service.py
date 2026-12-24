import asyncio
import json
import logging
import os
import time
from enum import Enum
from typing import Callable, List, Optional

import httpx

GITHUB_RELEASES_API = "https://api.github.com/repos/laravel/laravel/releases"
GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".laravel_versions_cache.json")

# How long a fetched list is used before it is fetched again.
CACHE_TTL_SECONDS = 6 * 60 * 60
# Wait before retrying a failed fetch: doubles on every failure in a row, up to the maximum.
# The unauthenticated rate limit resets every hour, so there is no point in retrying faster.
RETRY_INITIAL_SECONDS = 30
RETRY_MAX_SECONDS = 30 * 60

_version_enum: Optional[type] = None

logger = logging.getLogger(__name__)


def load_cached_versions() -> None:
    """Offer the list saved on disk, however old: it beats none until GitHub answers."""
    versions = _read_cache()
    if versions:
        _set_versions(versions)


async def refresh_versions() -> None:
    """Fetch all Laravel releases from GitHub and replace the list. Raises if that fails."""
    versions = await _fetch_laravel_versions()
    _set_versions(versions)
    _write_cache(versions)


async def keep_versions_fresh(on_update: Callable[[], None]) -> None:
    """
    Keep the version list up to date until cancelled, calling ``on_update`` after every change.

    Runs in the background, so GitHub being down or rate limiting this address never stops the
    API: only ``/v1/release`` needs the list, and it answers 503 until there is one. A failed
    refresh keeps the previous list.
    """
    age = _cache_age()
    if get_version_enum() is not None and age is not None and age < CACHE_TTL_SECONDS:
        await asyncio.sleep(CACHE_TTL_SECONDS - age)

    failures = 0
    while True:
        try:
            await refresh_versions()
            on_update()
        except Exception as exc:  # the loop must survive anything GitHub answers
            delay = min(RETRY_INITIAL_SECONDS * 2**failures, RETRY_MAX_SECONDS)
            failures += 1
            logger.warning("Could not fetch the Laravel versions (%r); retrying in %d s.", exc, delay)
        else:
            delay = CACHE_TTL_SECONDS
            failures = 0
        await asyncio.sleep(delay)


def get_version_enum() -> Optional[type]:
    """Return the cached version Enum, or None if not yet initialised."""
    return _version_enum


async def download_release_zip(version: str) -> bytes:
    """Download the GitHub source zip for a given Laravel release tag."""
    url = f"https://github.com/laravel/laravel/archive/refs/tags/{version}.zip"
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        resp = await client.get(url, headers=GITHUB_HEADERS)
        if resp.status_code != 200:
            raise RuntimeError(f"GitHub returned {resp.status_code} for {url}")
        return resp.content


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _set_versions(versions: List[str]) -> None:
    global _version_enum
    _version_enum = _build_version_enum(versions)


def _cache_age() -> Optional[float]:
    """Seconds since the cache file was written, or None if there is none."""
    try:
        return max(0.0, time.time() - os.path.getmtime(_CACHE_FILE))
    except OSError:
        return None


def _read_cache() -> Optional[List[str]]:
    """Return the versions saved on disk, or None if unavailable or unreadable."""
    try:
        with open(_CACHE_FILE, "r") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, list) or not all(isinstance(version, str) for version in data):
        return None
    logger.info("Loaded Laravel versions from local cache (%s).", _CACHE_FILE)
    return data


def _write_cache(versions: List[str]) -> None:
    """Persist versions to disk, so a restart does not depend on GitHub."""
    try:
        with open(_CACHE_FILE, "w") as f:
            json.dump(versions, f)
        logger.info("Saved Laravel versions to local cache (%s).", _CACHE_FILE)
    except OSError as exc:
        logger.warning("Could not write version cache: %s", exc)


def _api_headers() -> dict[str, str]:
    """Headers for api.github.com, authenticated (5000 requests an hour, not 60) with ``GITHUB_TOKEN``."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    return {**GITHUB_HEADERS, "Authorization": f"Bearer {token}"} if token else GITHUB_HEADERS


async def _fetch_laravel_versions() -> List[str]:
    versions: List[str] = []
    async with httpx.AsyncClient(timeout=15.0) as client:
        page = 1
        while True:
            resp = await client.get(
                GITHUB_RELEASES_API,
                headers=_api_headers(),
                params={"per_page": 100, "page": page},
            )
            resp.raise_for_status()
            data = resp.json()
            versions.extend(r["tag_name"] for r in data if not r.get("draft"))
            if len(data) < 100:
                break
            page += 1

    if not versions:
        raise RuntimeError("GitHub returned no Laravel releases")
    return versions


def _build_version_enum(versions: List[str]) -> type:
    return Enum("LaravelVersion", {v: v for v in versions})  # type: ignore[return-value]
