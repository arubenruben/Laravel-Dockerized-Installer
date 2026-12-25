import logging
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from services import generation_limits
from services.installer_service import (
    AUTH_FEATURE_KEYS,
    INERTIA_SERVER_TEMPLATES_V2,
    build_inertia_project_zip,
    slugify_app_name,
)
from services.php_versions import (
    DEFAULT_PHP_VERSION,
    INERTIA_MINIMUM_PHP_BRANCH,
    PHP_VERSION_DESCRIPTION,
    PHP_VERSION_PATTERN,
    php_version_error,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v2", tags=["v2"])

# What Docker accepts as a network name.
PROXY_NETWORK_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$"
# Queue names separated by commas, as ``queue:work --queue`` takes them.
WORKER_QUEUES_PATTERN = r"^[A-Za-z0-9_.:-]+(,[A-Za-z0-9_.:-]+)*$"
# A Laravel locale code: ``pt``, ``fil``, ``pt_BR``.
LOCALE_PATTERN = r"^[a-z]{2,3}(_[A-Z]{2})?$"


# ── Inertia starter-kit route ────────────────────────────────────────────────


@router.get(
    "/new-inertia",
    summary="Download a Docker-ready Laravel + Inertia.js project zip (php-fpm + nginx, with stage/prod stacks)",
    description=(
        "Runs `laravel new` **on the server**, installs all dependencies, and returns a "
        "complete Laravel + Inertia.js project zip ready for Docker.\n\n"
        "Unlike `/v1/new-inertia`, the generated image runs **php-fpm + nginx** "
        "(per Laravel's deployment recommendations) instead of `php artisan serve`, "
        "builds frontend assets and installs Composer dependencies at image build time, "
        "and ships staging/production Compose stacks alongside the dev one.\n\n"
        "**The only steps required on your machine:**\n"
        "```bash\n"
        "unzip <archive>.zip && cd <app-name>\n"
        "docker compose up --build\n"
        "```\n\n"
        "> **Note:** This request runs `laravel new` server-side and may take "
        "up to a few minutes."
    ),
    response_description="A zip archive containing a fully scaffolded Laravel + Inertia.js project with Docker files.",
    responses={
        200: {
            "content": {"application/zip": {}},
            "description": "Ready-to-run Laravel + Inertia.js Docker project zip",
        },
        422: {
            "description": (
                "Invalid parameters, e.g. a `php_version` without the latest security fixes, `horizon=true` without `queue=redis`, a `locale` that is "
                "not a language code such as `pt` or `pt_BR`, or a `proxy_network` that is not a "
                "valid Docker network name"
            )
        },
        429: {"description": "Too many generations by this client in the last hour; `Retry-After` says when to try again"},
        500: {"description": "Server-side project generation failed"},
        503: {"description": "The server is already generating as many projects as it can; `Retry-After` says when to try again"},
    },
    tags=["v2"],
)
async def new_inertia(
    request: Request,
    # ── Inertia-specific parameters ─────────────────────────────────────────
    starter_kit: Literal["react", "vue", "livewire", "livewire-class-components"] = Query(
        default="react",
        description=(
            "Inertia.js starter kit. Maps directly to the `laravel new` CLI flag: "
            "`--react`, `--vue`, `--livewire`, or `--livewire-class-components`."
        ),
    ),
    auth_provider: Literal["laravel", "workos"] = Query(
        default="laravel",
        description=(
            "Authentication provider. `laravel` uses Laravel's built-in auth (Breeze). "
            "`workos` integrates WorkOS AuthKit."
        ),
    ),
    teams: bool = Query(
        default=False,
        description="Add multi-tenancy teams support to the application (`--teams` flag).",
    ),
    testing_framework: Literal["phpunit", "pest"] = Query(
        default="phpunit",
        description="Testing framework to scaffold (`--phpunit` or `--pest`).",
    ),
    install_boost: bool = Query(
        default=False,
        description=(
            "Add `laravel/boost`, for AI-assisted coding, to the project's `require-dev`. Run "
            "`php artisan boost:install` in the project afterwards to configure your AI agents."
        ),
    ),
    auth_features: List[str] = Query(
        default=[],
        description=(
            "Authentication features to enable. Repeat the parameter for multiple values. "
            "Valid values: `email-verification`, `registration`, `2fa`, `passkeys`, "
            "`password-confirmation`. Defaults to none selected."
        ),
    ),
    # ── Shared Docker parameters ─────────────────────────────────────────────
    php_version: str = Query(
        default=DEFAULT_PHP_VERSION,
        pattern=PHP_VERSION_PATTERN,
        description=PHP_VERSION_DESCRIPTION,
    ),
    app_port: int = Query(
        default=8080,
        ge=1024,
        le=65535,
        description="Host port mapped to the Laravel app container (port 8000 inside in dev, 80 in stage/prod).",
    ),
    locale: str = Query(
        default="en",
        pattern=LOCALE_PATTERN,
        description=(
            "Default locale of the app, e.g. `pt` or `pt_BR`: a lowercase language code of 2 or 3 "
            "letters, optionally followed by `_` and an uppercase region. Sets `APP_LOCALE` and "
            "`APP_FALLBACK_LOCALE` in the generated `.env`, and their defaults in the staging and "
            "production Compose stacks (`${APP_LOCALE:-pt}`), so `config/app.php` needs no changes "
            "and a deploy can still override either variable. Translation files (`lang/`) and "
            "`APP_FAKER_LOCALE` are not touched."
        ),
    ),
    proxy_network: Optional[str] = Query(
        default=None,
        pattern=PROXY_NETWORK_PATTERN,
        max_length=64,
        description=(
            "Name of an existing external Docker network that a shared reverse proxy "
            "(Traefik, Caddy, nginx-proxy, ...) is attached to. When set, the staging and "
            "production `app` services publish no host port; instead they join that network "
            "under the alias `<app-slug>-stage` / `<app-slug>-prod`, which the proxy routes "
            "to (`http://<alias>:80`). `worker`, `db` and `redis` stay on the stack's own "
            "network. Create the network once with `docker network create <name>`. When "
            "omitted, `app` publishes `${APP_PORT}:80` as before. The dev stack is not affected."
        ),
    ),
    ci_provider: Literal["none", "github", "gitlab"] = Query(
        default="none",
        description=(
            "Add a CI pipeline that builds the production `Dockerfile` and pushes the image to the "
            "provider's container registry, so the staging/production stacks can deploy it "
            "(`APP_IMAGE` / `IMAGE_TAG`, then `pull` and `up -d --no-build`). `github` adds "
            "`.github/workflows/docker-publish.yml` (GitHub Actions, `ghcr.io/<owner>/<repo>`); "
            "`gitlab` adds `.gitlab-ci.yml` (the project's GitLab Container Registry; see "
            "`gitlab_runner`). Both tag the image with the short commit SHA, `latest` on the default "
            "branch, and `stable` on version tags; the generated README lists the full scheme. "
            "`none` (the default) adds no file."
        ),
    ),
    gitlab_runner: Literal["dind", "docker-socket"] = Query(
        default="dind",
        description=(
            "How the runner of the GitLab pipeline builds images. `dind` (the default) uses "
            "Docker-in-Docker and needs a runner that allows privileged containers, such as "
            "GitLab.com's. `docker-socket` is for self-hosted runners that give jobs the host's "
            "Docker socket instead: the build job asks for a runner tagged `docker-build` and runs "
            "only on the default branch, `develop` and tags. Requires `ci_provider=gitlab`; any "
            "other `ci_provider` is rejected with a `422`."
        ),
    ),
    max_upload_mb: int = Query(
        default=10,
        ge=1,
        le=1024,
        description=(
            "Largest file upload the app accepts, in MB. Sets PHP's `upload_max_filesize` to this "
            "value and `post_max_size` plus nginx's `client_max_body_size` to this value + 2 MB, "
            "so the request limit leaves room for the form fields around the file."
        ),
    ),
    db: Literal["mysql", "postgres", "sqlite"] = Query(
        default="mysql",
        description="Database engine to configure in the Compose stacks and .env.",
    ),
    queue: Literal["database", "redis", "sync"] = Query(
        default="database",
        description=(
            "Queued job processing (`QUEUE_CONNECTION`). With `database` or `redis`, every stack gets a "
            "`worker` service that processes queued jobs in the background. `database` works out of the "
            "box, because the starter kit ships the `jobs` table migration. `redis` also adds a Redis "
            "service (password-protected and persistent in stage/prod) and installs the pure-PHP "
            "`predis/predis` client. `sync` means no queue: no worker and no Redis, and jobs run inline "
            "in the web request."
        ),
    ),
    worker_queues: str = Query(
        default="default",
        pattern=WORKER_QUEUES_PATTERN,
        max_length=255,
        description=(
            "Queues the `worker` processes, separated by commas and in priority order, e.g. "
            "`high,default`. Goes into `queue:work --queue` or, with `horizon=true`, into the "
            "supervisor in `config/horizon.php`, where Horizon balances them by workload instead of "
            "strictly in order. No effect with `queue=sync`."
        ),
    ),
    scheduler: bool = Query(
        default=True,
        description=(
            "Add a `scheduler` service to every stack that runs the tasks in `routes/console.php` "
            "(`php artisan schedule:work`), and schedule housekeeping there: pruning failed jobs and "
            "Telescope entries, `model:prune` and Horizon's metrics, as the other options require. "
            "Without it nothing scheduled ever runs."
        ),
    ),
    security_headers: bool = Query(
        default=True,
        description=(
            "Send security headers with every response, through a middleware in the project: no framing by "
            "other sites, no content type guessing, a referrer policy and, when `APP_URL` is https, "
            "`Strict-Transport-Security`. A response that sets one of them itself keeps its own value."
        ),
    ),
    telescope: bool = Query(
        default=False,
        description=(
            "Install `laravel/telescope` for local debugging (requests, queries, jobs, exceptions), "
            "served at `/telescope` in the dev stack. It is a `require-dev` package, so the "
            "staging/production image (`composer install --no-dev`) does not contain it; the app "
            "registers its provider only when the package is present, so those stacks boot normally."
        )
    ),
    horizon: bool = Query(
        default=False,
        description=(
            "Run the queue with Laravel Horizon instead of a plain `queue:listen` / `queue:work` "
            "worker: installs `laravel/horizon` (config, `HorizonServiceProvider`, dashboard at "
            "`/horizon`) and makes the `worker` service run `php artisan horizon`. Requires "
            "`queue=redis`; any other `queue` is rejected with a `422`."
        ),
    ),
    app_name: str = Query(
        default="my-app",
        description=(
            "Application name passed to `laravel new` and used as the project directory. "
            "Spaces are replaced with hyphens."
        ),
    ),
):
    """
    Runs ``laravel new`` on the server with the requested options, then returns a
    **complete, ready-to-run** zip archive.

    The archive contains the full Laravel project plus:

    - ``Dockerfile`` – PHP ``php_version``-fpm image; builds assets (``npm run build``) and
      installs Composer dependencies at build time, serves via nginx + php-fpm
    - ``docker-compose.yml`` – dev stack: app (``php artisan serve``) + **vite** (dev server on a PHP CLI image
      with Node.js) + **worker** (``queue:listen``, or ``php artisan horizon`` when ``horizon=true``; none when
      ``queue=sync``) + db (+ redis when ``queue=redis``), app on ``app_port``, Vite on 5173
    - ``docker-compose.stage.yml`` / ``docker-compose.prod.yml`` – nginx + php-fpm stacks built
      from the same Dockerfile, no source bind mount or Vite sidecar, secrets via env vars, plus
      a **worker** (``queue:work``, or ``php artisan horizon`` when ``horizon=true``; run as
      ``www-data``, none when ``queue=sync``) that reuses the app image (and a password-protected,
      persistent redis when ``queue=redis``); with ``proxy_network`` the ``app`` publishes no
      port and joins that external network under an alias for the reverse proxy to route to
    - ``docker/nginx.conf``, ``docker/dev.entrypoint.sh``, ``docker/prod.entrypoint.sh`` –
      nginx vhost (with ``client_max_body_size`` and larger FastCGI header buffers) and the
      dev/stage-prod entrypoint scripts (the latter also has a ``worker`` mode)
    - ``docker/php/app.ini`` – PHP ``upload_max_filesize`` / ``post_max_size`` (from
      ``max_upload_mb``), ``memory_limit`` and request-parsing limits, installed as ``conf.d/zz-app.ini``
    - ``docker/php/fpm.conf`` – php-fpm settings, installed as ``php-fpm.d/zzz-app.conf``
    - ``.dockerignore`` – excludes ``.git``, ``node_modules``, ``vendor``, ``public/build``,
      ``.env*`` (except ``.env.example``, which the build reads), log files, dev-server files,
      SQLite databases and local uploads from the build context
    - ``.env`` / ``.env.docker`` – pre-filled environment variables including a generated ``APP_KEY``
      and the ``locale`` as ``APP_LOCALE`` / ``APP_FALLBACK_LOCALE``
    - ``.github/workflows/docker-publish.yml`` (``ci_provider=github``) or ``.gitlab-ci.yml``
      (``ci_provider=gitlab``) – builds the ``Dockerfile`` and pushes the image to ``ghcr.io`` /
      the GitLab Container Registry; ``none`` adds neither

    ``vendor/``, ``node_modules/``, and ``.git/`` are excluded from the archive —
    they are installed/created when the dev containers start.
    """
    if error := php_version_error(php_version, minimum_branch=INERTIA_MINIMUM_PHP_BRANCH):
        raise HTTPException(status_code=422, detail=error)

    unknown = [f for f in auth_features if f not in AUTH_FEATURE_KEYS]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown auth_features: {unknown}. Valid values: {sorted(AUTH_FEATURE_KEYS)}",
        )

    if horizon and queue != "redis":
        raise HTTPException(status_code=422, detail="horizon=true requires queue=redis.")

    if gitlab_runner != "dind" and ci_provider != "gitlab":
        raise HTTPException(status_code=422, detail=f"gitlab_runner={gitlab_runner} requires ci_provider=gitlab.")

    template_context = {
        "php_version": php_version,
        "app_port": str(app_port),
        "locale": locale,
        "proxy_network": proxy_network,
        "ci_provider": ci_provider,
        "gitlab_runner": gitlab_runner,
        "max_upload_mb": max_upload_mb,
        # Headroom for the other form fields and multipart framing around the file.
        "post_max_mb": max_upload_mb + 2,
        "db": db,
        "queue": queue,
        "horizon": horizon,
        "worker_queues": worker_queues,
        "scheduler": scheduler,
        "security_headers": security_headers,
        "app_name": app_name,
        "starter_kit": starter_kit,
        "auth_provider": auth_provider,
        "teams": teams,
        "testing_framework": testing_framework,
        "install_boost": install_boost,
        "telescope": telescope,
        "auth_features": auth_features,
    }

    async with generation_limits.limiter.slot(request):
        try:
            output_buffer = await build_inertia_project_zip(
                template_context, templates=INERTIA_SERVER_TEMPLATES_V2
            )
        except Exception as exc:
            logger.exception("Project generation failed for app_name=%r", app_name)
            raise HTTPException(
                status_code=500,
                detail="Project generation failed. Please try again or report this issue.",
            ) from exc

    app_slug = slugify_app_name(app_name)
    filename = f"laravel-{app_slug}-inertia-{starter_kit}-docker.zip"
    return StreamingResponse(
        output_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
