---
title: Laravel Dockerized Installer
emoji: 🐳
colorFrom: red
colorTo: blue
sdk: docker
pinned: false
---

# Laravel Dockerized Installer

A FastAPI service that generates ready-to-use Docker-packaged Laravel projects on demand.
Every endpoint runs entirely on the server — the returned zip only requires `docker compose up --build` to start.

---

## Requirements

- [uv](https://docs.astral.sh/uv/), which installs Python 3.14 and the dependencies
- Docker + Docker Compose
- **PHP ≥ 8.4 + Composer** — required on the API server for `/v2/new-inertia`
- **Node.js ≥ 22 + npm** — required on the API server for `/v2/new-inertia`

> The API's Docker image contains all of this: PHP 8.4, Composer and Node.js 26.

```bash
cd api
uv run uvicorn main:app --reload
```

Swagger UI available at `http://localhost:8000/docs`.

---

## API

### `GET /v1/release` — Docker-ready Laravel release zip

Downloads an official Laravel release from GitHub and injects Docker scaffold files into the archive.

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `version` | `string` | ✅ | — | Laravel release tag (e.g. `v11.0.0`) |
| `php_version` | `string` | | `8.4.29` | PHP version of the images: a patch release or a branch (`8.4`). See [Security](#security) for the minimum versions |
| `app_port` | `integer` | | `8080` | Host port mapped to the app container |
| `db` | `sqlite` \| `postgres` \| `mariadb` \| `mysql` | | `sqlite` | Database engine |
| `app_name` | `string` | | `Laravel` | `APP_NAME` value in `.env` |

**Archive contents:**

```
laravel-<version>-docker.zip
└── laravel-<version>/
    ├── … (full Laravel source)
    ├── Dockerfile
    ├── docker-compose.yml   ← app (+ db)
    ├── .env                 ← pre-filled, APP_KEY already set
    ├── .env.docker          ← backup copy
    └── README.md            ← Docker quick-start instructions
```

**Quick start:**

```bash
unzip laravel-v11.0.0-docker.zip && cd laravel-v11.0.0
docker compose up --build
```

---

### `GET /v2/new-inertia` — deployable Laravel + Inertia.js zip (php-fpm + nginx, staging/production stacks)

Scaffolds a Laravel starter kit **on the API server** and returns a complete project zip, so the only thing needed on the user's machine is Docker. The project can be deployed: its image runs php-fpm + nginx, and it comes with ready-made staging and production stacks next to the development one.

#### Inertia-specific parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `starter_kit` | `react` \| `vue` \| `livewire` \| `livewire-class-components` | `react` | Inertia.js starter kit (`laravel new` flags: `--react`, `--vue`, `--livewire`, `--livewire-class-components`) |
| `auth_provider` | `laravel` \| `workos` | `laravel` | Authentication provider: the kit's own login, or WorkOS AuthKit, for which you need an account there. `workos` can't be combined with `auth_features` or with the `livewire-class-components` kit |
| `teams` | `boolean` | `false` | Add multi-tenancy teams support (`--teams`). Not available in the `livewire-class-components` kit |
| `testing_framework` | `phpunit` \| `pest` | `phpunit` | Testing framework to scaffold |
| `install_boost` | `boolean` | `false` | Add `laravel/boost`, for AI-assisted coding, to the project's `require-dev`. The generated README explains how to configure your AI agents with it |
| `auth_features` | `string[]` | `[]` | Authentication features to enable. Repeat the parameter for multiple values. Valid values: `email-verification`, `registration`, `2fa`, `passkeys`, `password-confirmation`. Without `registration`, the project gets the command `php artisan users:create`, which creates an account and emails a link to choose its password |

#### Shared Docker parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `php_version` | `string` | `8.4.29` | PHP version of the images: a patch release or a branch (`8.4`). See [Security](#security) for the minimum versions |
| `app_port` | `integer` (1024–65535) | `8080` | Host port of the app in the **dev** stack. Staging and production publish `APP_PORT` (default `8000` for production, `8001` for staging) unless `proxy_network` is set |
| `db` | `sqlite` \| `postgres` \| `mariadb` \| `mysql` | `sqlite` | Database engine |
| `app_name` | `string` | `my-app` | Application name and project directory |

#### Deployment and feature parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `locale` | `string` | `en` | Default locale: a lowercase language code of 2 or 3 letters, optionally followed by `_` and an uppercase region (`pt`, `pt_BR`). Sets `APP_LOCALE` and `APP_FALLBACK_LOCALE` in `.env` and their defaults in the staging/production stacks, where a deploy can still override them. `lang/` and `APP_FAKER_LOCALE` are not touched |
| `queue` | `database` \| `redis` \| `sync` | `database` | Queue backend (`QUEUE_CONNECTION`). `database` and `redis` add a `worker` service to every stack; `redis` also adds a Redis service (password-protected and persistent in staging/production) and installs `predis/predis`. `sync` adds neither: jobs run inline in the web request |
| `horizon` | `boolean` | `false` | Run the queue with Laravel Horizon instead of a plain worker, with its dashboard at `/horizon`. Requires `queue=redis`; any other value of `queue` is rejected with a `422` |
| `worker_queues` | `string` | `default` | Queues the `worker` processes, separated by commas and in priority order (`high,default`). Goes into `queue:work --queue` or, with `horizon=true`, into the supervisor in `config/horizon.php`, where Horizon balances them by workload instead. No effect with `queue=sync` |
| `scheduler` | `boolean` | `true` | Adds a `scheduler` service to every stack that runs the tasks in `routes/console.php`. Without it nothing scheduled ever runs |
| `housekeeping` | `boolean` | `false` | Schedules housekeeping in `routes/console.php`: deleting old failed jobs, finished batches and Telescope entries, `model:prune`, and Horizon's metrics, as the other options require. Requires `scheduler=true`; otherwise the request is rejected with a `422` |
| `mailpit` | `boolean` | `true` | Adds [Mailpit](https://mailpit.axllent.org) to the dev stack: it keeps every email the app sends and shows it at `http://localhost:8025`, without an account or an internet connection. With `false`, emails go to `storage/logs/laravel.log`. Staging and production never get it |
| `telescope` | `boolean` | `false` | Install `laravel/telescope` for local debugging, served at `/telescope` in the dev stack. It is a `require-dev` package, so the staging/production image does not contain it and still boots |
| `proxy_network` | `string` | — | Name of an existing external Docker network that a shared reverse proxy (Traefik, Caddy, nginx-proxy, …) is attached to: letters, digits, `_`, `.` and `-`, at most 64 characters. When set, `app` in staging/production publishes no host port and joins that network as `<app-slug>-stage` / `<app-slug>-prod`, and the slugified `app_name` can have at most 51 characters, so that the host names stay valid. Omitted: it publishes `APP_PORT` |
| `max_upload_mb` | `integer` (1–1024) | `10` | Largest accepted file upload, in MB. Sets PHP's `upload_max_filesize` to it, and `post_max_size` plus nginx's `client_max_body_size` to it + 2 MB |

Invalid values are rejected with `422`: a `php_version` without the latest security fixes (see [Security](#security)), `horizon=true` without `queue=redis`, a `locale` or `proxy_network` that does not match its pattern, an unknown `auth_features` value, or options that exclude each other. A failure while generating the project returns `500`. Past the server's [limits](#limits) the answer is `429` or `503`.

**Archive contents:**

```
laravel-<app_slug>-inertia-<kit>-docker.zip
└── <app_slug>/
    ├── app/, config/, routes/, …      ← full Laravel project source
    ├── Dockerfile                     ← php-fpm + nginx image, built in stages; dependencies and assets built in
    ├── docker-compose.yml             ← dev: app (artisan serve) + vite + worker + mailpit (+ db, redis)
    ├── docker-compose.stage.yml       ← staging stack (Compose project <app_slug>-stage)
    ├── docker-compose.prod.yml        ← production stack (Compose project <app_slug>-prod)
    ├── docker/
    │   ├── nginx.conf                 ← vhost: upload limit, FastCGI header buffers
    │   ├── php/app.ini                ← upload limits, memory_limit, request-parsing limits
    │   ├── php/fpm.conf               ← php-fpm settings
    │   ├── dev.entrypoint.sh          ← dev: composer install, migrate, wait for Vite
    │   └── prod.entrypoint.sh         ← stage/prod: storage setup, migrate, php-fpm + nginx (or worker mode)
    ├── app/Console/Commands/CreateUser.php  ← `users:create`, when the project has no registration page
    ├── tests/Feature/Deploy/DeployConfigTest.php  ← checks that the Docker files and Laravel's config agree
    ├── .dockerignore
    ├── .env                           ← the kit's .env + Docker settings, generated APP_KEY
    ├── .env.stage.example, .env.prod.example  ← every deploy variable, secrets and settings apart
    ├── .env.docker                    ← backup copy (git-ignored, it holds the APP_KEY)
    └── README.md                      ← quick start and staging/production guide for these options
```

`<app_slug>` is `app_name` in lowercase with every run of characters other than `a-z`, `0-9` and `-` replaced by a hyphen, so `Café & Co` becomes `caf-co`. The generated README uses the same slug in its commands.

**Quick start:**

```bash
unzip laravel-my-app-inertia-react-docker.zip
cd my-app
docker compose up --build
```

App: `http://localhost:8080`; Vite dev server: `http://localhost:5173`; the emails it sends: `http://localhost:8025`. To deploy, set the required variables in an env file and run `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build`; the generated README lists the variables for the chosen options.

#### Production fixes every project gets

Source patches applied to the generated Laravel project:

- **Reverse proxy:** `trustProxies` for the `X-Forwarded-*` headers in `bootstrap/app.php`, and `URL::forceScheme('https')` when `APP_URL` is `https://`, so URLs are not generated as `http://` behind a TLS-terminating proxy and the real client IP is seen. The headers are only believed from the addresses in `config/trustedproxy.php` (the private ranges, or `TRUSTED_PROXIES`).
- **Links:** outside the `local` environment `URL::forceRootUrl` builds every link from `APP_URL`, so a forged `Host` header cannot point a password-reset email at another site.
- **Security headers:** with `SECURITY_HEADERS=true` (off by default), a middleware sends `X-Frame-Options`, `Content-Security-Policy: frame-ancestors`, `X-Content-Type-Options` and `Referrer-Policy` with every response, plus `Strict-Transport-Security` when `APP_URL` is https. It is a run-time setting, so changing it needs no new image.
- **Search engines:** with `HIDE_FROM_SEARCH_ENGINES=true` (off by default), nginx sends `X-Robots-Tag: noindex, nofollow` with every response of a deploy, files and error pages included. It is a run-time setting too.
- **Logs of scheduled commands:** the `stderr` log channel writes to `LOG_STDERR_STREAM` when it is set, as the staging/production entrypoint does. Laravel's scheduler discards the output of the commands it runs, and their errors would go with it.
- **Tests:** `phpunit.xml` sets its variables with `<server>` instead of `<env>`. Laravel would otherwise prefer the variables of the dev container, and `php artisan test` would empty the development database.
- **Preload `Link` header:** the `AddLinkHeadersForPreloadedAssets` middleware is removed. It repeats the `<link rel="preload">` tags Vite already emits, and its header grows with every font and chunk until a proxy answers `502`.
- **Fonts:** the kit's font comes from an npm package (`@fontsource/…`) instead of `fonts.bunny.net`, which `vite build` would otherwise have to reach: an outage or a firewall would fail the image build.
- **Vite dev server:** `server.host` and `hmr.host` are pinned, so `public/hot` points at an address the browser can reach.

In the Docker files:

- **nginx and PHP:** `client_max_body_size`, `upload_max_filesize` and `post_max_size` follow `max_upload_mb`, and the FastCGI header buffers are 16k so several `Set-Cookie` headers do not cause `502 upstream sent too big header`. PHP's `memory_limit` is 256M, and session upload progress, which Laravel does not use, is off.
- **Uploads are not code:** nginx only passes `index.php` to PHP and answers `404` for any other PHP file, such as one that a user uploads to `public/storage`.
- **Crashes and privileges:** when php-fpm or nginx ends, the container stops and Docker starts it again. Every container keeps only the root privileges it needs, and cannot gain others.
- **Storage:** uploads (and the SQLite database, with `db=sqlite`) live in named volumes, shared by `app` and `worker`. On every boot the entrypoint recreates `storage/`, gives `www-data` ownership and creates the `public/storage` link; it also runs the migrations.
- **Worker:** runs as `www-data` and gets `WORKER_STOP_GRACE_PERIOD` (default `90s`) to finish its job when stopped (`SIGTERM`, with an init process, so Horizon stops gracefully too); `QUEUE_WORKERS` sets how many run side by side; it starts once `app` is healthy, i.e. migrations have run.
- **Configuration:** `APP_ENV`, `APP_DEBUG=false` and every runtime setting come from the environment; `APP_KEY`, `APP_URL` and the database and Redis passwords are required, and Compose refuses to start without them, or with the development `.env`, which it reads when `--env-file` is forgotten.
- **Small image:** Node.js, npm, Composer and `node_modules` are only in the build stages. The dependencies are installed from the lock files before the code is copied, so a change in the code does not install them again.
- **Caches:** config, routes, events and views are cached when a container starts, and OPcache keeps the compiled code without checking the files. `PHP_FPM_MAX_CHILDREN` sets how many requests are handled at the same time.
- **Resource limits:** every staging/production service has CPU and memory limits and reservations, overridable per service.
- **Telescope:** registered only when the package is installed, so the `--no-dev` image boots.

---

## Running the API with Docker

A `docker-compose.yml` is included at the root of this repository. The image contains
PHP 8.4, Composer and Node.js 26, so projects are generated entirely inside the container.

```bash
docker compose up
```

Swagger UI: `http://localhost:8000/docs`

This runs the published image. To build and run your own copy instead:

```bash
docker build --target api -t laravel-installer .
docker run --rm -p 8000:8000 laravel-installer
```

The list of Laravel releases that `/v1/release` offers is fetched from GitHub in the background and refreshed every 6 hours. If GitHub cannot be reached, everything else works, and `/v1/release` answers `503` until the list arrives.

### Limits

Generating a project (`/v2/new-inertia`) runs Composer and npm on the server for a minute or more, so it is limited. The other endpoints are not. Set these variables to change the limits:

| Variable | Default | Effect |
|---|---|---|
| `MAX_CONCURRENT_BUILDS` | `2` | Projects generated at the same time, by all clients together. While that many are running, another request gets a `503` |
| `GENERATION_RATE_LIMIT` | `0`; `5` on the Hugging Face Space, set in the `Dockerfile` | Projects a client (IP address) can generate per hour. Past it, the client gets a `429`. `0` means no limit |
| `GENERATION_TIMEOUT` | `900` | Seconds a generation may take in total. Then its commands are killed and the client gets a `500` |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Addresses or CIDR ranges of the reverse proxies whose `X-Forwarded-For` tells the client's address |

`429` and `503` come with a `Retry-After` header. The counts are kept in memory, per server process.

**With an hourly limit behind a reverse proxy, set `FORWARDED_ALLOW_IPS`** to the proxy's address. Without it every visitor seems to come from the proxy, and they share one hourly limit. Do not set it to `*` if clients can also reach the server directly: they could then invent an address for each request.

---

## Security

`php_version` only accepts PHP releases that have the latest security fixes:

| Branch | Oldest accepted release |
|---|---|
| 8.4 | `8.4.29` |
| 8.5 | `8.5.14` |

Everything else is rejected with a `422`. PHP 8.3 still gets fixes too, but the starter kits' dependencies need PHP 8.4 or later. A branch such as `8.4` is accepted, but its image tag is only as recent as the last time the host pulled it.

**A generated project keeps the PHP release it was generated with.** To update one, set the release from the table in the `FROM` line of the `Dockerfile` and in the `image` of the `vite` service (`php:8.4.29-fpm-alpine`, `php:8.4.29-cli-alpine`), rebuild with `docker compose build --pull` and redeploy.

The API image is never rebuilt on a schedule. To bring in Debian's PHP security updates, run the workflow that publishes the image by hand, from the repository's *Actions* tab: it builds without cache, and fails if Debian's PHP is older than the release in the table.

---

## Development

```bash
uv run pytest
```

`uv.lock` fixes the version of every dependency. After changing a dependency in `pyproject.toml`, run `uv lock` and commit the lock file: the image does not build when the two don't match. `uv lock --upgrade` moves every dependency to its latest allowed version.

The tests replace Composer and npm with stubs, so they need neither. To check that a real project still builds, start the API and generate one:

```bash
cd api && uv run uvicorn main:app --port 8000
sh tests/smoke.sh http://localhost:8000 'starter_kit=vue&db=sqlite&queue=sync'   # in another terminal
```

The script needs Docker and takes a minute or two. Nothing runs it or the tests for you: run the tests before you merge a change, and the script after changing the templates or the generator, or to see whether a new release of a starter kit broke something.

### Before a release

1. Compare the table under [Security](#security) with the [PHP changelog](https://www.php.net/ChangeLog-8.php). If a newer release fixes a vulnerability, change `MINIMUM_PHP_RELEASES` in `api/services/php_versions.py`, then the check in the `Dockerfile` and the table: the tests fail while they differ. Nothing updates PHP by itself.
2. Run `uv run pytest`.
3. Run `tests/smoke.sh` for a project with the defaults.

---

## Project structure

```
Dockerfile                         The API's image: target `api` (ghcr.io) and target `space` (Hugging Face)
pyproject.toml, uv.lock            Python version, dependencies and their exact versions
api/
├── main.py                        FastAPI application entry point
├── dto/router/
│   ├── v1.py                      Route definitions (/v1/release)
│   └── v2.py                      Route definitions (/v2/new-inertia)
├── services/
│   ├── github_service.py          Fetches Laravel release list and source zips from GitHub
│   ├── generation_limits.py       How many projects are generated at once, per client and for how long
│   ├── php_versions.py            Oldest patched release of each PHP branch, and the default
│   └── installer_service.py       Builds zip archives (server-side scaffolding + Jinja2 templates)
└── scaffold/
    ├── Dockerfile.j2              Dockerfile for standard releases
    ├── docker-compose.yml.j2      Compose file for standard releases
    ├── wait-for-db.sh.j2          Waits for the database; included by both v2 entrypoints
    ├── README.docker.md.j2        README template for standard releases
    ├── .env.docker.j2             Docker overrides for .env (merged into the kit's .env)
    │
    ├── Dockerfile-inertia-v2.j2   v2 Dockerfile: php-fpm + nginx, dependencies and assets built in
    ├── docker-compose-inertia-v2.yml.j2   v2 dev stack: app + vite + worker + mailpit (+ db, redis)
    ├── docker-compose-inertia-deploy.yml.j2   v2 staging and production stacks (rendered twice)
    ├── env.deploy.example.j2      v2 list of the staging/production variables (rendered twice)
    ├── CreateUser.php.j2         `users:create`, for projects without a registration page
    ├── CreateUserTest.php.j2     The project's test of that command
    ├── DeployConfigTest.php.j2    v2 test that the Docker files and Laravel's config agree
    ├── nginx.conf.j2              v2 nginx vhost (upload limit, FastCGI buffers)
    ├── php.ini.j2                 v2 PHP settings: upload limits, memory_limit, request-parsing limits
    ├── php-fpm.conf.j2            v2 php-fpm settings
    ├── dev.entrypoint.sh.j2       v2 dev entrypoint
    ├── prod.entrypoint.sh.j2      v2 staging/production entrypoint (web and worker modes)
    ├── dockerignore.j2            v2 .dockerignore
    └── README.inertia-v2.md.j2    README template for v2 projects
```
