# HuggingFace Spaces Dockerfile
# Mirrors api/Dockerfile but runs as a non-root user (UID 1000) as required by HF Spaces.
# The build context is the repo root, so api/ contents are copied explicitly.

FROM python:3.13-slim

# ── System packages: PHP 8.4, Composer, Node.js 20 ─────────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl git unzip zip ca-certificates gnupg \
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

# ── Node.js 20 ───────────────────────────────────────────────────────────────
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# ── Laravel installer ────────────────────────────────────────────────────────
RUN composer global require laravel/installer --no-interaction -q

# ── Non-root user (required by HuggingFace Spaces) ──────────────────────────
RUN useradd -m -u 1000 user

USER user

ENV PATH="/home/user/.local/bin:/root/.config/composer/vendor/bin:/root/.composer/vendor/bin:$PATH"

# ── Python API ───────────────────────────────────────────────────────────────
WORKDIR /app

COPY --chown=user api/requirements.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user api/ .

# Only the Space's own proxy can reach this port, from a private address. uvicorn then takes
# the client's address from the proxy's X-Forwarded-For, and the hourly limit is per visitor.
ENV FORWARDED_ALLOW_IPS="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
# Projects a visitor can generate per hour. Off by default elsewhere; `0` turns it off here.
ENV GENERATION_RATE_LIMIT=5

EXPOSE 7860

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860"]
