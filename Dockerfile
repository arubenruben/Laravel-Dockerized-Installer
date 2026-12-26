# The API's image. It has two targets:
#   api    what ghcr.io publishes (`docker build --target api .`), on port 8000
#   space  what the Hugging Face Space runs, on port 7860. The Space always builds the last target.

FROM node:26-slim AS node

FROM astral/uv:0.14.0 AS uv

FROM python:3.14-slim AS api

# ── System packages: PHP 8.4 (libatomic1 is for Node.js) ────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl git unzip zip ca-certificates libatomic1 \
    php8.4-cli php8.4-mbstring php8.4-xml php8.4-curl php8.4-zip \
    php8.4-mysql php8.4-pgsql php8.4-sqlite3 php8.4-gd php8.4-bcmath \
    && rm -rf /var/lib/apt/lists/*

# Fails the build when the installed PHP predates the fixes for CVE-2026-109618 and
# CVE-2026-109619 (Debian ships upstream's 8.4 releases as security updates). Keep the
# version equal to the 8.4 entry of api/services/php_versions.py.
RUN php -r 'if (version_compare(PHP_VERSION, "8.4.27", "<")) { fwrite(STDERR, "PHP " . PHP_VERSION . " is older than 8.4.27\n"); exit(1); }'

# ── Composer ────────────────────────────────────────────────────────────────
RUN curl -sS https://getcomposer.org/installer \
    | php -- --install-dir=/usr/local/bin --filename=composer

# ── Node.js ─────────────────────────────────────────────────────────────────
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# ── Python API ──────────────────────────────────────────────────────────────
# The Space requires UID 1000, and the API needs no root rights anywhere else either.
RUN useradd -m -u 1000 user && install -d -o user /app
USER user
WORKDIR /app

COPY --chown=user pyproject.toml uv.lock ./
# `--locked` fails the build when uv.lock doesn't match pyproject.toml.
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 uv sync --locked --no-dev --compile-bytecode
ENV PATH="/app/.venv/bin:$PATH"

COPY --chown=user api/ api/
WORKDIR /app/api

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]


FROM api AS space

# Only the Space's own proxy can reach this port, from a private address. uvicorn then takes
# the client's address from the proxy's X-Forwarded-For, and the hourly limit is per visitor.
ENV FORWARDED_ALLOW_IPS="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
# Projects a visitor can generate per hour. Off by default elsewhere; `0` turns it off here.
ENV GENERATION_RATE_LIMIT=5

EXPOSE 7860

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860"]
