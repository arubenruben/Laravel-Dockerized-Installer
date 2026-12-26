from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from services import github_service
from services.installer_service import build_docker_zip
from services.php_versions import (
    DEFAULT_PHP_VERSION,
    PHP_VERSION_DESCRIPTION,
    PHP_VERSION_PATTERN,
    php_version_error,
)

router = APIRouter(prefix="/v1", tags=["v1"])


@router.get(
    "/release",
    summary="Get a Docker-ready Laravel release zip",
    response_description="A zip archive containing the Laravel source and Docker scaffold files.",
    responses={
        200: {
            "content": {"application/zip": {}},
            "description": "Laravel zip ready to use with Docker",
        },
        422: {"description": "Unknown Laravel version, or a `php_version` without the latest security fixes"},
        502: {"description": "Failed to fetch release zip from GitHub"},
        503: {"description": "Version list not yet available"},
    },
)
async def download(
    version: str = Query(
        ...,
        description="Laravel release version to download",
    ),
    php_version: str = Query(
        default=DEFAULT_PHP_VERSION,
        pattern=PHP_VERSION_PATTERN,
        description=PHP_VERSION_DESCRIPTION,
    ),
    app_port: int = Query(
        default=8080,
        ge=1024,
        le=65535,
        description="Host port mapped to Nginx port 80 in docker-compose.yml",
    ),
    db: Literal["sqlite", "postgres", "mariadb", "mysql"] = Query(
        default="sqlite",
        description="Database engine to use",
    ),
    app_name: str = Query(
        default="Laravel",
        description="Application name (APP_NAME in .env)",
    ),
):
    """
    Downloads the official Laravel source zip for the requested **version**,
    then renders and injects Docker scaffold files:

    - `Dockerfile` – PHP `php_version`-cli image (default: the first 8.4 release with the latest security fixes)
    - `docker-compose.yml` – app + the chosen database, exposed on `app_port` (default: 8080)
    - `docker/nginx/default.conf` – Nginx virtual host
    - `.env.docker` – pre-filled environment variables for Docker

    All parameters have defaults — just pick a `version` for a quick start.  
    Run `cp .env.docker .env && docker compose up --build` to get started.
    """
    if error := php_version_error(php_version):
        raise HTTPException(
            status_code=422,
            detail=(
                f"{error} A Laravel release that does not run on PHP 8.4 or later can no longer be "
                "generated."
            ),
        )

    version_enum = github_service.get_version_enum()
    if version_enum is None:
        raise HTTPException(
            status_code=503,
            detail="Version list not yet available, please retry.",
        )

    valid_versions = {e.value for e in version_enum}  # type: ignore[attr-defined]
    if version not in valid_versions:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unknown version '{version}'. "
                f"Latest available: {sorted(valid_versions, reverse=True)[:10]} …"
            ),
        )

    try:
        upstream_zip_bytes = await github_service.download_release_zip(version)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    template_context = {
        "laravel_version": version,
        "php_version": php_version,
        "app_port": str(app_port),
        "db": db,
        "app_name": app_name,
        # Any release can be picked, including ones that predate CACHE_STORE and
        # BROADCAST_CONNECTION: keep writing the old key names for them too.
        "legacy_env_keys": True,
    }
    output_buffer = build_docker_zip(upstream_zip_bytes, template_context)

    filename = f"laravel-{version}-docker.zip"
    return StreamingResponse(
        output_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
