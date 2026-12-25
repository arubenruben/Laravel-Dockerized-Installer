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

# ── Laravel installer (global, baked into the image) ────────────────────────
RUN composer global require laravel/installer --no-interaction -q

ENV PATH="${PATH}:/root/.config/composer/vendor/bin:/root/.composer/vendor/bin"

# ── Python API ───────────────────────────────────────────────────────────────
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]