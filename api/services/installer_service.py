import asyncio
import base64
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import textwrap
import time
import zipfile
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path

import psutil
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from services.generation_limits import GENERATION_TIMEOUT

logger = logging.getLogger(__name__)

SCAFFOLD_DIR = Path(__file__).parent.parent / "scaffold"

# Maps each template file (relative to SCAFFOLD_DIR) to its destination
# path inside the zip (relative to the Laravel root folder).
TEMPLATES: list[tuple[str, str]] = [
    ("Dockerfile.j2", "Dockerfile"),
    ("docker-compose.yml.j2", "docker-compose.yml"),
    (".env.docker.j2", ".env.docker"),
    ("README.docker.md.j2", "README.md"),
]

# A template entry for the server-generated Inertia projects: (template file,
# destination path), plus an optional dict of extra context for rendering that
# one file (see ``INERTIA_SERVER_TEMPLATES_V2``).
TemplateSpec = tuple[str, str] | tuple[str, str, dict]

# Templates injected into the server-generated Inertia project (a dev stack, plus
# staging/production stacks running php-fpm + nginx, with dev vs. stage/prod
# entrypoints split out). Both stacks render the same deploy template; the
# extra context sets what differs: ``deploy_env`` is the value of ``APP_ENV``,
# ``env_suffix`` names the Compose project, containers and file.
INERTIA_SERVER_TEMPLATES_V2: list[TemplateSpec] = [
    ("Dockerfile-inertia-v2.j2", "Dockerfile"),
    ("docker-compose-inertia-v2.yml.j2", "docker-compose.yml"),
    (
        "docker-compose-inertia-deploy.yml.j2",
        "docker-compose.stage.yml",
        {"deploy_env": "staging", "env_suffix": "stage"},
    ),
    (
        "docker-compose-inertia-deploy.yml.j2",
        "docker-compose.prod.yml",
        {"deploy_env": "production", "env_suffix": "prod"},
    ),
    ("env.deploy.example.j2", ".env.stage.example", {"deploy_env": "staging", "env_suffix": "stage"}),
    ("env.deploy.example.j2", ".env.prod.example", {"deploy_env": "production", "env_suffix": "prod"}),
    ("nginx.conf.j2", "docker/nginx.conf"),
    ("php.ini.j2", "docker/php/app.ini"),
    ("php-fpm.conf.j2", "docker/php/fpm.conf"),
    ("dev.entrypoint.sh.j2", "docker/dev.entrypoint.sh"),
    ("prod.entrypoint.sh.j2", "docker/prod.entrypoint.sh"),
    ("dockerignore.j2", ".dockerignore"),
    ("README.inertia-v2.md.j2", "README.md"),
]

# Composer package for each Inertia starter kit.
_STARTER_KIT_PACKAGES: dict[str, str] = {
    "react": "laravel/react-starter-kit",
    "vue": "laravel/vue-starter-kit",
    "livewire": "laravel/livewire-starter-kit",
    "livewire-class-components": "laravel/livewire-starter-kit",
}

# Valid auth feature keys accepted by `php artisan install:features --answers`
AUTH_FEATURE_KEYS: set[str] = {
    "email-verification",
    "registration",
    "2fa",
    "passkeys",
    "password-confirmation",
}

_jinja_env = Environment(
    loader=FileSystemLoader(str(SCAFFOLD_DIR)),
    undefined=StrictUndefined,
    keep_trailing_newline=True,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def generate_app_key() -> str:
    """Generate a Laravel-compatible APP_KEY (base64:… of 32 random bytes)."""
    return "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()


def slugify_app_name(app_name: str) -> str:
    """
    Turn a user-supplied app name into a safe slug usable as a single
    filesystem path component (no ``..``, ``/``, or other separators).
    """
    slug = re.sub(r"[^a-z0-9-]+", "-", app_name.lower()).strip("-")
    return slug or "app"


_LINE_BREAK_RE = re.compile(r"[\r\n\x85\u2028\u2029]")


def compose_default(value: str) -> str:
    """
    Make ``value`` safe as the default of a Compose ``${VAR:-default}``.

    ``$`` would start an interpolation, so it is doubled; ``}`` would end the
    default early and Compose has no escape for it, so it is dropped; a line
    break makes Compose reject the interpolation, so it becomes a space.
    """
    return _LINE_BREAK_RE.sub(" ", value).replace("$", "$$").replace("}", "")


# Characters YAML does not allow raw in a double-quoted scalar and ``json.dumps``
# leaves alone: DEL, the C1 controls (U+0085 is a YAML line break), the Unicode
# line/paragraph separators and the BOM.
_YAML_UNPRINTABLE_RE = re.compile(r"[\x7f-\x9f\u2028\u2029\ufeff]")


def yaml_quote(value: str) -> str:
    """Render ``value`` as a YAML double-quoted scalar (a JSON string is one)."""
    return _YAML_UNPRINTABLE_RE.sub(
        lambda match: f"\\u{ord(match.group()):04x}",
        json.dumps(value, ensure_ascii=False),
    )


_DOTENV_SPECIAL_RE = re.compile(r'[\\"$]')


def dotenv_quote(value: str) -> str:
    """
    Render ``value`` as a double-quoted ``.env`` value.

    A value with a space is a parse error unquoted. Inside double quotes phpdotenv
    (and Compose) read ``\\``, ``\\"`` and ``\\$`` as escapes and expand ``${VAR}``,
    so those three are escaped. A line break becomes a space: ``_merge_env`` works
    line by line, and an app name has no use for one.
    """
    value = _LINE_BREAK_RE.sub(" ", value)
    return '"' + _DOTENV_SPECIAL_RE.sub(lambda match: "\\" + match.group(), value) + '"'


_jinja_env.filters.update(
    compose_default=compose_default, dotenv_quote=dotenv_quote, yaml_quote=yaml_quote
)


def _starter_kit_ref(starter_kit: str, auth_provider: str, teams: bool) -> str:
    """
    Return the ``composer create-project`` package reference (name[:branch])
    for the requested starter kit, taking workos / teams variants into account.
    """
    package = _STARTER_KIT_PACKAGES[starter_kit]
    if starter_kit == "livewire-class-components":
        return f"{package}:dev-components"
    branch: str | None = {
        ("workos", True): "dev-workos-teams",
        ("workos", False): "dev-workos",
        ("laravel", True): "dev-teams",
    }.get((auth_provider, teams))
    return f"{package}:{branch}" if branch else package


def _vite_config(project_dir: Path) -> Path | None:
    """The kit's Vite configuration: ``vite.config.ts``, or ``.js`` in the Livewire kits."""
    for name in ("vite.config.ts", "vite.config.js"):
        if (project_dir / name).is_file():
            return project_dir / name
    return None


_FONT_IMPORT_RE = re.compile(r"import \{ bunny \} from (['\"])laravel-vite-plugin/fonts\1")
_BUNNY_FONT_RE = re.compile(r"\bbunny\((\s*)(['\"])(?P<family>[^'\"]+)\2")
_REMOTE_FONT_PROVIDER_RE = re.compile(r"\b(bunny|google)\b")


def _use_npm_fonts(project_dir: Path) -> list[str]:
    """
    Make ``vite.config`` take its fonts from npm packages instead of a CDN.

    The starter kits declare their font with ``laravel-vite-plugin``'s ``bunny`` provider, which
    downloads it from fonts.bunny.net on every ``vite build`` and fails the build when it can't:
    here, and in every ``docker build`` of the generated project. The plugin's ``fontsource``
    provider reads the same font from an ``@fontsource/*`` package; it takes the same options.

    Returns the npm packages the new configuration needs. Logs a warning if the configuration
    still names a remote provider, so a change in the kits doesn't go unnoticed.
    """
    vite_config = _vite_config(project_dir)
    if vite_config is None:
        return []
    original = vite_config.read_text()
    packages: list[str] = []

    def to_fontsource(match: re.Match) -> str:
        packages.append("@fontsource/" + re.sub(r"[^a-z0-9]+", "-", match["family"].lower()).strip("-"))
        return match.group(0).replace("bunny", "fontsource", 1)

    patched, imports = _FONT_IMPORT_RE.subn(
        lambda match: match.group(0).replace("bunny", "fontsource", 1), original
    )
    if imports:
        patched = _BUNNY_FONT_RE.sub(to_fontsource, patched)
        vite_config.write_text(patched)
    if provider := _REMOTE_FONT_PROVIDER_RE.search(patched):
        logger.warning(
            "%s still uses the remote font provider %r: the build of the generated project depends "
            "on a CDN. Update _use_npm_fonts to what the starter kit ships now.",
            vite_config.name,
            provider.group(1),
        )
    return sorted(set(packages))


_VITE_DEFINE_CONFIG_RE = re.compile(r"defineConfig\(\{\n?")
_VITE_SERVER_BLOCK_RE = re.compile(r"^( {4}|\t)server: \{\n", re.MULTILINE)

_VITE_DEV_SERVER_OPTIONS = """        host: '0.0.0.0',
        hmr: {
            host: 'localhost',
        },
"""


def _configure_vite_dev_server(project_dir: Path) -> None:
    """
    Set ``server.host`` and ``server.hmr.host`` in the generated ``vite.config``.

    The dev container runs ``vite --host``, which binds to all interfaces
    (``::``) inside the container. Without an explicit ``server.hmr.host``,
    laravel-vite-plugin falls back to that raw bind address when writing
    ``public/hot``, producing an URL like ``http://[::]:5173`` that's
    unreachable from the host browser. Pinning ``host: '0.0.0.0'``
    and ``hmr.host: 'localhost'`` keeps the container listening everywhere
    while reporting the host-reachable address (via the ``5173:5173`` port
    mapping) for assets/HMR.

    The options go into the ``server`` block the kits ship, or into a new one.
    """
    vite_config = _vite_config(project_dir)
    if vite_config is None:
        return
    original = vite_config.read_text()
    if re.search(r"\bhmr\s*:", original):
        return
    patched, count = _VITE_SERVER_BLOCK_RE.subn(
        lambda match: match.group(0) + _VITE_DEV_SERVER_OPTIONS, original, count=1
    )
    if not count and not re.search(r"\bserver\s*:", original):
        patched, count = _VITE_DEFINE_CONFIG_RE.subn(
            "defineConfig({\n    server: {\n" + _VITE_DEV_SERVER_OPTIONS + "    },\n", original, count=1
        )
    if count:
        vite_config.write_text(patched)
    else:
        logger.warning(
            "Could not set server.hmr.host in %s: the dev server will advertise an address the "
            "browser may not reach.",
            vite_config.name,
        )


_WITH_MIDDLEWARE_RE = re.compile(
    r"(->withMiddleware\(function \(Middleware \$middleware\)(?:: void)?\s*\{\n)"
)

_TRUST_PROXIES_SNIPPET = """        // The reverse proxy in front of the app terminates TLS and forwards
        // plain HTTP with X-Forwarded-* headers. Without trusting it, Laravel
        // sees every request as HTTP and generates insecure (http://) URLs
        // for assets, redirects, etc., and $request->ip() resolves to the
        // proxy instead of the real client. There is no `at:` on purpose: the
        // trusted addresses come from config/trustedproxy.php, and trusting
        // every sender ('*') would let any client choose its own IP address.
        $middleware->trustProxies(
            headers: SymfonyRequest::HEADER_X_FORWARDED_FOR
                | SymfonyRequest::HEADER_X_FORWARDED_HOST
                | SymfonyRequest::HEADER_X_FORWARDED_PORT
                | SymfonyRequest::HEADER_X_FORWARDED_PROTO,
        );

"""

# Laravel's ``TrustProxies`` middleware reads this file when ``trustProxies()`` gets no ``at:``.
_TRUSTED_PROXY_CONFIG = """<?php

return [

    /*
    |--------------------------------------------------------------------------
    | Trusted Proxies
    |--------------------------------------------------------------------------
    |
    | Comma-separated addresses or CIDR ranges of the reverse proxies whose
    | X-Forwarded-* headers are believed; anyone else's are ignored. The
    | default is the private and loopback ranges: they cover a proxy on a
    | Docker network, and one on the host that reaches the published port
    | through the bridge gateway. Set TRUSTED_PROXIES to narrow it to your
    | proxy, or to add one that connects from a public address.
    |
    */

    'proxies' => env('TRUSTED_PROXIES') ?: '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.1,::1,fc00::/7',

];
"""

_LAST_USE_STATEMENT_RE = re.compile(r"(^use [^\n]+;\n)(?!use )", re.MULTILINE)


def _configure_trusted_proxies(project_dir: Path) -> None:
    """
    Trust the reverse proxy's forwarded headers in ``bootstrap/app.php``.

    The generated app sits behind a TLS-terminating reverse proxy, which
    forwards plain HTTP. Without ``trustProxies``, ``Request::isSecure()``
    always evaluates to false (causing Vite/route URLs to be generated as
    ``http://`` and get blocked as mixed content once loaded over HTTPS),
    and ``$request->ip()`` resolves to the proxy rather than the real
    client, silently breaking per-IP rate limiting (e.g. Fortify's login
    throttle).

    Only the addresses in ``config/trustedproxy.php`` are trusted (private
    ranges, or ``TRUSTED_PROXIES``). Trusting every sender would let a client
    pick its own IP, which gets around that same rate limiting.
    """
    app_php = project_dir / "bootstrap" / "app.php"
    if not app_php.is_file():
        return
    original = app_php.read_text()
    if "trustProxies" in original:
        return
    patched, count = _WITH_MIDDLEWARE_RE.subn(
        r"\1" + _TRUST_PROXIES_SNIPPET, original, count=1
    )
    if not count:
        return
    if "Symfony\\Component\\HttpFoundation\\Request as SymfonyRequest" not in patched:
        patched, import_count = _LAST_USE_STATEMENT_RE.subn(
            r"\1use Symfony\\Component\\HttpFoundation\\Request as SymfonyRequest;\n",
            patched,
            count=1,
        )
        if not import_count:
            return
    app_php.write_text(patched)

    config = project_dir / "config" / "trustedproxy.php"
    if not config.exists():
        config.parent.mkdir(exist_ok=True)
        config.write_text(_TRUSTED_PROXY_CONFIG)


_SECURITY_HEADERS_SNIPPET = """        // Security headers on every response, if SECURITY_HEADERS=true. Prepended, so the ones that other
        // middleware sends (maintenance mode, for example) get them too.
        $middleware->prepend(SecurityHeaders::class);

"""

_SECURITY_CONFIG = """<?php

return [

    /*
    |--------------------------------------------------------------------------
    | Security Headers
    |--------------------------------------------------------------------------
    |
    | Whether App\\Http\\Middleware\\SecurityHeaders adds its headers to every
    | response. Off unless SECURITY_HEADERS=true. Leave it off when something in
    | front of the app, such as the reverse proxy, already sends them.
    |
    */

    'headers' => (bool) env('SECURITY_HEADERS', false),

];
"""

_SECURITY_HEADERS_MIDDLEWARE = r"""<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

/**
 * Adds security headers to every response when SECURITY_HEADERS=true.
 *
 * A header that the response already has is never replaced, so a single route
 * can choose its own value.
 *
 * There is no script or style policy (CSP) on purpose: it has to be checked page
 * by page against Vite's dev server and the UI library's inline styles.
 */
class SecurityHeaders
{
    /**
     * @param  Closure(Request): Response  $next
     */
    public function handle(Request $request, Closure $next): Response
    {
        $response = $next($request);

        if (! config()->boolean('security.headers')) {
            return $response;
        }

        $headers = [
            // No other site may show the app in a frame (clickjacking). Older
            // browsers only know the first of the two.
            'X-Frame-Options' => 'DENY',
            'Content-Security-Policy' => "frame-ancestors 'none'",
            // Browsers must not guess another type for, say, an uploaded file.
            'X-Content-Type-Options' => 'nosniff',
            // Other sites only learn the origin. 'same-origin' tells them nothing,
            // but breaks third-party embeds that need it, such as map tiles.
            'Referrer-Policy' => 'strict-origin-when-cross-origin',
        ];

        // Only https sites may ask browsers to stay on https.
        if ($request->secure() || str_starts_with(config()->string('app.url'), 'https://')) {
            $headers['Strict-Transport-Security'] = 'max-age=31536000';
        }

        foreach ($headers as $name => $value) {
            if (! $response->headers->has($name)) {
                $response->headers->set($name, $value);
            }
        }

        return $response;
    }

    /**
     * Let the app's own pages show this response in a frame, such as a PDF preview:
     *
     *     return SecurityHeaders::allowSameOriginFraming(response()->file($path));
     *
     * @template TResponse of Response
     *
     * @param  TResponse  $response
     * @return TResponse
     */
    public static function allowSameOriginFraming(Response $response): Response
    {
        $response->headers->set('X-Frame-Options', 'SAMEORIGIN');
        // Added next to a policy the response may already have: browsers apply both.
        $response->headers->set('Content-Security-Policy', "frame-ancestors 'self'", false);

        return $response;
    }
}
"""

_SECURITY_HEADERS_TEST = r"""<?php

namespace Tests\Feature;

use App\Http\Middleware\SecurityHeaders;
use Illuminate\Support\Facades\Route;
use Tests\TestCase;

class SecurityHeadersTest extends TestCase
{
    protected function setUp(): void
    {
        parent::setUp();

        // Off by default: SECURITY_HEADERS=true switches them on.
        config(['security.headers' => true]);
    }

    public function test_every_response_has_the_security_headers()
    {
        foreach (['/up' => 200, '/this-page-does-not-exist' => 404] as $path => $status) {
            $this->get($path)
                ->assertStatus($status)
                ->assertHeader('X-Frame-Options', 'DENY')
                ->assertHeader('Content-Security-Policy', "frame-ancestors 'none'")
                ->assertHeader('X-Content-Type-Options', 'nosniff')
                ->assertHeader('Referrer-Policy', 'strict-origin-when-cross-origin');
        }
    }

    public function test_only_an_https_site_asks_browsers_to_stay_on_https()
    {
        config(['app.url' => 'http://localhost']);
        $this->get('http://localhost/up')->assertHeaderMissing('Strict-Transport-Security');

        config(['app.url' => 'https://app.example.com']);
        $this->get('http://localhost/up')->assertHeader('Strict-Transport-Security', 'max-age=31536000');
    }

    public function test_nothing_is_added_when_they_are_switched_off()
    {
        config(['security.headers' => false]);

        $this->get('/up')
            ->assertHeaderMissing('X-Frame-Options')
            ->assertHeaderMissing('Content-Security-Policy')
            ->assertHeaderMissing('X-Content-Type-Options')
            ->assertHeaderMissing('Referrer-Policy');
    }

    public function test_a_response_keeps_the_headers_it_sets_itself()
    {
        Route::get('/framed-by-us', fn () => SecurityHeaders::allowSameOriginFraming(response('preview')));
        Route::get('/own-policy', fn () => response('')->header('Referrer-Policy', 'no-referrer'));

        $this->get('/framed-by-us')
            ->assertHeader('X-Frame-Options', 'SAMEORIGIN')
            ->assertHeader('Content-Security-Policy', "frame-ancestors 'self'");
        $this->get('/own-policy')
            ->assertHeader('Referrer-Policy', 'no-referrer')
            ->assertHeader('X-Frame-Options', 'DENY');
    }
}
"""

_USE_STATEMENT_RE = re.compile(r"^use ([^\n;]+);\n", re.MULTILINE)


def _add_use_statement(source: str, name: str) -> str:
    """Import ``name`` in a PHP file, keeping its ``use`` statements sorted as Pint wants them."""
    imports = list(_USE_STATEMENT_RE.finditer(source))
    if not imports:
        raise RuntimeError(f"Could not find a `use` statement to add {name} to.")
    if any(match.group(1) == name for match in imports):
        return source
    following = next((match for match in imports if match.group(1).lower() > name.lower()), None)
    position = following.start() if following else imports[-1].end()
    return f"{source[:position]}use {name};\n{source[position:]}"


def _configure_security_headers(project_dir: Path) -> None:
    """
    Send security headers with every response, through a global middleware.

    Done in Laravel rather than in nginx, so that the dev stack sends them as
    well and one response can choose its own value. Every project gets it;
    ``SECURITY_HEADERS=true`` switches it on at run time (config/security.php).

    Also writes a test for them. It has to exist before the Pest conversion.
    """
    app_php = project_dir / "bootstrap" / "app.php"
    if not app_php.is_file():
        return
    original = app_php.read_text()
    if "SecurityHeaders" in original:
        return
    patched, count = _WITH_MIDDLEWARE_RE.subn(
        lambda match: match.group(1) + _SECURITY_HEADERS_SNIPPET, original, count=1
    )
    if not count:
        # Security relevant: don't leave it out silently.
        raise RuntimeError("Could not find withMiddleware() in bootstrap/app.php to add the security headers.")
    app_php.write_text(_add_use_statement(patched, "App\\Http\\Middleware\\SecurityHeaders"))

    for path, content in (
        ("config/security.php", _SECURITY_CONFIG),
        ("app/Http/Middleware/SecurityHeaders.php", _SECURITY_HEADERS_MIDDLEWARE),
        ("tests/Feature/SecurityHeadersTest.php", _SECURITY_HEADERS_TEST),
    ):
        target = project_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


_ERROR_PAGES_SNIPPET = """        // 403, 404 and 500 are pages of the app (resources/js/pages/errors/Show).
        Inertia::handleExceptionsUsing(new ErrorPage);

"""

_FALLBACK_ROUTE = """
// Without it an unknown address skips the web middleware, session included, and its
// 404 page would treat everyone as a guest.
Route::fallback(fn () => abort(404));
"""


def _add_error_pages(project_dir: Path, starter_kit: str) -> None:
    """
    Show errors as pages of the app, and add a page for maintenance mode.

    The files are copied as they are, because Blade and Jinja share the ``{{ }}`` syntax. Has to
    run before the kit's formatters and the Pest conversion.
    """
    inertia = starter_kit in ("react", "vue")
    for part in ("all", "inertia", starter_kit) if inertia else ("all", "livewire"):
        shutil.copytree(SCAFFOLD_DIR / "error-pages" / part, project_dir, dirs_exist_ok=True)

    routes = project_dir / "routes" / "web.php"
    if routes.is_file():
        routes.write_text(routes.read_text().rstrip("\n") + "\n" + _FALLBACK_ROUTE)

    provider = project_dir / "app" / "Providers" / "AppServiceProvider.php"
    if not inertia or not provider.is_file():
        return
    patched, count = _BOOT_METHOD_RE.subn(
        lambda match: match.group(1) + _ERROR_PAGES_SNIPPET, provider.read_text(), count=1
    )
    if not count:
        raise RuntimeError("Could not find boot() in AppServiceProvider.php to add the error pages.")
    for name in ("App\\Exceptions\\ErrorPage", "Inertia\\Inertia"):
        patched = _add_use_statement(patched, name)
    provider.write_text(patched)


_STDERR_LOG_STREAM = "'stream' => 'php://stderr'"


_PHPUNIT_ENV_RE = re.compile(r"<env (?=name=)")


def _isolate_tests(project_dir: Path) -> None:
    """
    Make the settings in ``phpunit.xml`` win over the variables of the dev container.

    PHPUnit's ``<env>``, even with ``force``, sets ``$_ENV``, but Laravel reads ``$_SERVER``
    first, and there Compose's variables are. So the tests ran on the development database, and
    ``RefreshDatabase`` emptied it. ``<server>`` sets ``$_SERVER``.
    """
    config = project_dir / "phpunit.xml"
    if not config.is_file():
        return
    original = config.read_text()
    patched = _PHPUNIT_ENV_RE.sub("<server ", original)
    if patched == original:
        logger.warning("phpunit.xml has no <env> entries: check that the tests don't use the development database.")
        return
    config.write_text(
        patched.replace(
            "<php>",
            "<php>\n        <!-- <server>, not <env>: only this wins over the variables docker-compose.yml sets,"
            "\n             and without it the tests empty the development database. -->",
            1,
        )
    )


def _configure_stderr_log_stream(project_dir: Path) -> None:
    """
    Let ``LOG_STDERR_STREAM`` choose where the ``stderr`` log channel writes to.

    Laravel's scheduler redirects the output of every command it runs to ``/dev/null``. With
    ``LOG_CHANNEL=stderr`` that includes the command's log, so its errors would be lost.
    ``prod.entrypoint.sh`` points the variable at a file descriptor the redirect doesn't touch.
    """
    config = project_dir / "config" / "logging.php"
    if not config.is_file():
        return
    original = config.read_text()
    if "LOG_STDERR_STREAM" in original:
        return
    patched = original.replace(_STDERR_LOG_STREAM, "'stream' => env('LOG_STDERR_STREAM', 'php://stderr')", 1)
    if patched == original:
        logger.warning(
            "Could not find the stream of the stderr channel in config/logging.php: what scheduled "
            "commands log in staging and production will be lost."
        )
        return
    config.write_text(patched)


_PRELOAD_LINK_HEADERS_ENTRY_RE = re.compile(
    r"^[ \t]*AddLinkHeadersForPreloadedAssets::class,[ \t]*\n", re.MULTILINE
)

_PRELOAD_LINK_HEADERS_IMPORT_RE = re.compile(
    r"^use Illuminate\\Http\\Middleware\\AddLinkHeadersForPreloadedAssets;\n",
    re.MULTILINE,
)

_WEB_MIDDLEWARE_APPEND_RE = re.compile(
    r"^([ \t]*)\$middleware->web\(append: \[", re.MULTILINE
)

_PRELOAD_LINK_HEADERS_COMMENT = (
    "// Deliberately not registering AddLinkHeadersForPreloadedAssets: it",
    '// duplicates the <link rel="preload"> tags @vite()/@fonts already emit',
    "// in the document <head>, and its only extra effect, enabling HTTP/2",
    "// Server Push, is a feature no major browser still honors. With enough",
    "// fonts/chunks, the resulting Link header can exceed reverse-proxy",
    "// header-buffer limits and cause 502s.",
)


def _remove_preload_link_headers(project_dir: Path) -> None:
    """
    Drop ``AddLinkHeadersForPreloadedAssets`` from ``bootstrap/app.php``.

    The starter kits append this middleware to the ``web`` group. It copies
    every asset Vite preloads (fonts, JS chunks, CSS) into a ``Link``
    response header, which grows with every font weight and chunk until it
    exceeds the reverse proxy's header-buffer limit and the request fails
    with a 502. It only duplicates the ``<link rel="preload">`` tags that
    ``@vite()`` already emits in the document ``<head>``; its one extra
    effect, HTTP/2 Server Push, is no longer honored by any major browser.
    Goes with ``_configure_trusted_proxies``, since both exist because the
    app always sits behind a reverse proxy.

    Does nothing if the middleware isn't registered, so it is idempotent
    and safe if a starter kit stops shipping it.
    """
    app_php = project_dir / "bootstrap" / "app.php"
    if not app_php.is_file():
        return
    original = app_php.read_text()
    patched, count = _PRELOAD_LINK_HEADERS_ENTRY_RE.subn("", original)
    if not count:
        return
    patched = _PRELOAD_LINK_HEADERS_IMPORT_RE.sub("", patched)
    patched = _WEB_MIDDLEWARE_APPEND_RE.sub(
        lambda match: "".join(
            f"{match.group(1)}{line}\n" for line in _PRELOAD_LINK_HEADERS_COMMENT
        )
        + match.group(0),
        patched,
        count=1,
    )
    app_php.write_text(patched)


_BOOT_METHOD_RE = re.compile(r"(public function boot\(\): void\s*\{\n)")

_FORCE_SCHEME_SNIPPET = """        // The app container sits behind a reverse proxy that terminates TLS
        // and forwards plain HTTP, so Laravel sees every request as
        // insecure. Force the scheme from APP_URL rather than trusting
        // proxy headers, so generated asset/route URLs stay HTTPS even if
        // the proxy ever fails to forward X-Forwarded-Proto correctly.
        if (str_starts_with(config('app.url'), 'https://')) {
            URL::forceScheme('https');
        }

"""


def _configure_force_https_scheme(project_dir: Path) -> None:
    """
    Force the URL scheme from ``APP_URL`` in ``AppServiceProvider::boot()``.

    Acts as a fallback independent of proxy headers, alongside
    ``_configure_trusted_proxies``: if the reverse proxy ever fails to
    forward ``X-Forwarded-Proto``, generated URLs still stay ``https://``
    whenever ``APP_URL`` itself is HTTPS.
    """
    _patch_boot_with_url_facade(project_dir, _FORCE_SCHEME_SNIPPET, marker="forceScheme")


def _patch_boot_with_url_facade(project_dir: Path, snippet: str, *, marker: str) -> None:
    """
    Prepend ``snippet`` to ``AppServiceProvider::boot()`` and import the ``URL`` facade.

    Does nothing if the provider already contains ``marker``, so it is idempotent. Fails if the
    provider can't be patched: links built from the request's host are a security problem, so the
    patch must not be left out silently.
    """
    provider_php = project_dir / "app" / "Providers" / "AppServiceProvider.php"
    if not provider_php.is_file():
        return
    original = provider_php.read_text()
    if marker in original:
        return
    patched, count = _BOOT_METHOD_RE.subn(
        lambda match: match.group(1) + snippet, original, count=1
    )
    if not count:
        raise RuntimeError(f"Could not find boot() in AppServiceProvider.php to add {marker}().")
    if "Illuminate\\Support\\Facades\\URL" not in patched:
        patched, import_count = _LAST_USE_STATEMENT_RE.subn(
            r"\1use Illuminate\\Support\\Facades\\URL;\n", patched, count=1
        )
        if not import_count:
            raise RuntimeError("Could not find a `use` statement in AppServiceProvider.php to extend.")
    provider_php.write_text(patched)


_FORCE_ROOT_URL_SNIPPET = """        // Build every link from APP_URL instead of the request's Host header,
        // which the client controls: a password-reset request sent with a
        // forged host would otherwise email a link, token included, that
        // points to the attacker's site. Locally the host still follows the
        // request, so the app also works from another device on the network.
        $root = rtrim((string) config('app.url'), '/');
        if ($root !== '' && ! $this->app->environment('local')) {
            URL::forceRootUrl($root);
        }

"""


def _configure_root_url(project_dir: Path) -> None:
    """
    Build absolute URLs from ``APP_URL`` in ``AppServiceProvider::boot()``, except locally.

    By default Laravel takes the host of the links it generates from the request
    (``Host``, or ``X-Forwarded-Host`` from a trusted proxy), so whoever sends the
    request picks the host of the links in the emails it triggers.
    """
    _patch_boot_with_url_facade(project_dir, _FORCE_ROOT_URL_SNIPPET, marker="forceRootUrl")


_HORIZON_QUEUE_RE = re.compile(r"'queue' => \['default'\]")


def _configure_horizon_queues(project_dir: Path, queues: list[str]) -> None:
    """
    Make Horizon's supervisor process ``queues`` instead of only ``default``.

    Raises when it cannot: jobs on a queue no supervisor watches wait forever, without an error.
    """
    if queues == ["default"]:
        return
    config = project_dir / "config" / "horizon.php"
    original = config.read_text() if config.is_file() else ""
    value = ", ".join(f"'{queue}'" for queue in queues)
    patched, count = _HORIZON_QUEUE_RE.subn(f"'queue' => [{value}]", original)
    if not count:
        raise RuntimeError("Could not find the supervisor's queue in config/horizon.php.")
    config.write_text(patched)


# Matches the entry whether ``telescope:install`` wrote it fully qualified
# (``App\Providers\TelescopeServiceProvider::class,``) or a starter kit
# imports the class and lists it bare.
_TELESCOPE_PROVIDER_ENTRY_RE = re.compile(
    r"^[ \t]*(?:\\?App\\Providers\\)?TelescopeServiceProvider::class,?[ \t]*\n",
    re.MULTILINE,
)

_TELESCOPE_PROVIDER_IMPORT_RE = re.compile(
    r"^use App\\Providers\\TelescopeServiceProvider;\n", re.MULTILINE
)

_REGISTER_METHOD_RE = re.compile(
    r"(public function register\(\)(?:: void)?\s*\{\n)([ \t]*//[ \t]*\n)?"
)

_TELESCOPE_REGISTER_SNIPPET = """        // Telescope is a require-dev package (never installed in the
        // `composer install --no-dev` production/CI image), so it's only
        // safe to register when its base class actually exists.
        if (class_exists(TelescopeApplicationServiceProvider::class)) {
            $this->app->register(TelescopeServiceProvider::class);
        }
"""

_TELESCOPE_BASE_CLASS_IMPORT = "use Laravel\\Telescope\\TelescopeApplicationServiceProvider;\n"


def _configure_telescope_dev_only(project_dir: Path) -> None:
    """
    Register ``App\\Providers\\TelescopeServiceProvider`` only when Telescope is installed.

    ``telescope:install`` lists that provider in ``bootstrap/providers.php``,
    and it extends ``Laravel\\Telescope\\TelescopeApplicationServiceProvider``.
    Telescope is a ``require-dev`` package and the generated image runs
    ``composer install --no-dev``, so in staging and production that base class
    is missing and every request would fatal. Move the registration into
    ``AppServiceProvider::register()`` behind a ``class_exists`` check instead.

    Unlike the other patches, this one raises when it cannot apply: leaving
    the provider registered unconditionally would ship a project that works
    in dev and fatals the moment the production stack boots.
    """
    providers_php = project_dir / "bootstrap" / "providers.php"
    provider_php = project_dir / "app" / "Providers" / "AppServiceProvider.php"

    if providers_php.is_file():
        providers = providers_php.read_text()
        providers = _TELESCOPE_PROVIDER_ENTRY_RE.sub("", providers)
        providers = _TELESCOPE_PROVIDER_IMPORT_RE.sub("", providers)
        if "TelescopeServiceProvider" in providers:
            raise RuntimeError(
                "bootstrap/providers.php still references TelescopeServiceProvider "
                "after removing its entry; it would fatal under `composer install --no-dev`."
            )
        providers_php.write_text(providers)

    if not provider_php.is_file():
        raise RuntimeError("app/Providers/AppServiceProvider.php not found; cannot register Telescope.")
    original = provider_php.read_text()
    if "TelescopeApplicationServiceProvider" in original:
        return
    patched, count = _REGISTER_METHOD_RE.subn(
        lambda match: match.group(1) + _TELESCOPE_REGISTER_SNIPPET, original, count=1
    )
    if not count:
        raise RuntimeError(
            "Could not find `public function register()` in AppServiceProvider.php "
            "to register Telescope in."
        )
    patched, import_count = _LAST_USE_STATEMENT_RE.subn(
        lambda match: match.group(1) + _TELESCOPE_BASE_CLASS_IMPORT, patched, count=1
    )
    if not import_count:
        raise RuntimeError("Could not find a `use` statement in AppServiceProvider.php to extend.")
    provider_php.write_text(patched)


# A ``KEY=value`` line of a ``.env`` file, active or commented out (``# KEY=value``).
_ENV_LINE_RE = re.compile(r"^\s*(?P<comment>#\s*)?(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_.]*)=")


_RETENTION_CONFIG_HEAD = """<?php

return [

    /*
    |--------------------------------------------------------------------------
    | Data Retention
    |--------------------------------------------------------------------------
    |
    | How long the housekeeping tasks scheduled in routes/console.php keep
    | records that otherwise pile up forever.
    |
    */
"""


def _schedule_housekeeping(project_dir: Path, *, queue: str, telescope: bool, horizon: bool) -> None:
    """
    Schedule the pruning of tables that grow forever, and write the retention periods it uses.

    Appends to ``routes/console.php``, which the ``scheduler`` service runs, and creates
    ``config/retention.php`` when a task needs it. What the kit schedules itself stays (the teams
    kits delete expired invitations), and a command that is already scheduled is not added again.
    """
    console_php = project_dir / "routes" / "console.php"
    if not console_php.is_file():
        return
    original = console_php.read_text()

    def missing(command: str) -> bool:
        return f"'{command}'" not in original

    tasks = []
    if missing("model:prune"):
        tasks.append("Schedule::command('model:prune')->daily()->withoutOverlapping();")
    retention = []
    imports = ["use Illuminate\\Support\\Facades\\Schedule;\n"]
    if queue != "sync":
        hours = "['--hours' => config()->integer('retention.failed_jobs_days') * 24]"
        tasks += [
            f"Schedule::command('queue:{command}', {hours})->daily()->withoutOverlapping();"
            for command in ("prune-failed", "prune-batches")
            if missing(f"queue:{command}")
        ]
        retention.append("'failed_jobs_days' => (int) env('FAILED_JOBS_RETENTION_DAYS', 30),")
    if horizon and missing("horizon:snapshot"):
        tasks.append("Schedule::command('horizon:snapshot')->everyFiveMinutes()->withoutOverlapping();")
    if telescope and missing("telescope:prune"):
        imports.append("use Laravel\\Telescope\\Console\\PruneCommand;\n")
        tasks.append(
            "\n// Telescope is a require-dev package: its command does not exist in production.\n"
            "if (class_exists(PruneCommand::class)) {\n"
            "    Schedule::command('telescope:prune', ['--hours' => config()->integer('retention.telescope_hours')])\n"
            "        ->daily()->withoutOverlapping();\n"
            "}"
        )
        retention.append("'telescope_hours' => (int) env('TELESCOPE_PRUNE_HOURS', 48),")

    if not tasks:
        return

    new_imports = "".join(line for line in imports if line not in original)
    patched, count = _LAST_USE_STATEMENT_RE.subn(lambda match: match.group(1) + new_imports, original, count=1)
    if not count:
        raise RuntimeError("Could not find a `use` statement in routes/console.php to extend.")
    console_php.write_text(
        patched.rstrip("\n")
        + "\n\n// Housekeeping, run by the `scheduler` service. List it with `php artisan schedule:list`.\n"
        + "\n".join(tasks)
        + "\n"
    )
    if retention:
        config = project_dir / "config" / "retention.php"
        config.parent.mkdir(exist_ok=True)
        config.write_text(_RETENTION_CONFIG_HEAD + "\n    " + "\n\n    ".join(retention) + "\n\n];\n")


_CONFIG_ENV_RE = re.compile(r"""\benv\(\s*['"]([A-Z][A-Z0-9_]*)['"]""")
_COMPOSE_VARIABLE_RE = re.compile(r"^  ([A-Z][A-Z0-9_]*):", re.MULTILINE)


def _write_deploy_config_test(project_dir: Path, templates: list[TemplateSpec], context: dict) -> None:
    """
    Give the project a test that its Docker files and Laravel config still agree.

    Both start out right, but people edit them by hand afterwards, and a variable
    missing from the stacks or a wrong timeout fails silently. The variables the
    stacks leave out today go on a list in the test, so that it starts green and
    only a new one needs a decision.

    Has to run once ``config/`` is final and before the Pest conversion.
    """
    stacks = [
        _jinja_env.get_template(spec[0]).render({**context, **spec[2]})
        for spec in templates
        if spec[1] in ("docker-compose.stage.yml", "docker-compose.prod.yml")
    ]
    passed = [
        set(_COMPOSE_VARIABLE_RE.findall(re.split(r"\n(?=\S)", stack.split("\nx-app-environment:", 1)[1], maxsplit=1)[0]))
        for stack in stacks
    ]
    read: set[str] = set()
    for config in sorted((project_dir / "config").glob("*.php")):
        read.update(_CONFIG_ENV_RE.findall(re.sub(r"(?m)^\s*//.*$", "", config.read_text())))
    accepted = ", ".join(f"'{name}'" for name in sorted(read - set.intersection(*passed)))

    test = project_dir / "tests" / "Feature" / "Deploy" / "DeployConfigTest.php"
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text(
        _jinja_env.get_template("DeployConfigTest.php.j2").render(
            queue=context["queue"],
            horizon=context["horizon"],
            retry_after=f"{'REDIS' if context['queue'] == 'redis' else 'DB'}_QUEUE_RETRY_AFTER",
            accepted_lines=textwrap.wrap(f"{accepted}," if accepted else "", width=100),
        )
    )


def _write_user_command(project_dir: Path, *, teams: bool) -> None:
    """
    Give a project without a registration page the ``users:create`` command, and its test.

    Has to run once chisel is done, and before the Pest conversion.
    """
    for template, path in (
        ("CreateUser.php.j2", "app/Console/Commands/CreateUser.php"),
        ("CreateUserTest.php.j2", "tests/Feature/Console/CreateUserTest.php"),
    ):
        target = project_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_jinja_env.get_template(template).render(teams=teams))


def _split_lines(text: str) -> list[str]:
    """Split on ``\\n`` / ``\\r\\n`` only: ``str.splitlines`` also cuts at form feeds and the like."""
    lines = re.split(r"\r?\n", text)
    if lines[-1] == "":
        lines.pop()
    return lines


def _merge_env(base: str, overrides: str) -> str:
    """
    Apply the ``KEY=value`` lines of ``overrides`` to the ``.env`` file ``base``.

    A key replaces the first line of ``base`` that sets it, even a commented-out one
    (``# DB_HOST=127.0.0.1``), and later lines for that key are dropped. A key ``base``
    lacks is appended at the end. Every other line and comment is kept as is.
    """
    wanted: dict[str, str] = {}
    for line in _split_lines(overrides):
        match = _ENV_LINE_RE.match(line)
        if match and not match["comment"]:
            wanted[match["key"]] = line.strip()

    merged: list[str] = []
    placed: set[str] = set()
    for line in _split_lines(base):
        match = _ENV_LINE_RE.match(line)
        key = match["key"] if match else None
        if key not in wanted:
            merged.append(line)
        elif key not in placed:
            merged.append(wanted[key])
            placed.add(key)
    merged.extend(line for key, line in wanted.items() if key not in placed)
    return "".join(f"{line}\n" for line in merged)


def _gitignore(project_dir: Path, *names: str) -> None:
    """
    Add each of ``names`` to the project's ``.gitignore``, unless it is listed already.

    For the env files that hold secrets and that the starter kits' ``.gitignore`` does not cover.
    """
    gitignore = project_dir / ".gitignore"
    content = gitignore.read_text() if gitignore.exists() else ""
    listed = {line.strip().removeprefix("/") for line in content.splitlines()}
    missing = [name for name in names if name not in listed]
    if not missing:
        return
    separator = "" if not content or content.endswith("\n") else "\n"
    gitignore.write_text(content + separator + "".join(f"{name}\n" for name in missing))


def _format_code(project_dir: Path, env: dict) -> None:
    """Run the kit's own formatters over the patched files, as chisel does in the other kits."""
    _run(["composer", "lint"], cwd=project_dir, env=env, timeout=120)
    package_json = project_dir / "package.json"
    if package_json.is_file() and "check:fix" in json.loads(package_json.read_text()).get("scripts", {}):
        # The check resolves imports, and those of the routes are generated files.
        _run(
            ["php", "artisan", "wayfinder:generate", "--with-form", "--no-interaction"],
            cwd=project_dir,
            env=env,
            timeout=60,
        )
        _run(["npm", "run", "check:fix"], cwd=project_dir, env=env, timeout=120)


def _build_env() -> dict[str, str]:
    """Return an os.environ copy augmented with the Composer global bin dir."""
    env = os.environ.copy()
    env.update({"TERM": "dumb", "NO_COLOR": "1"})
    try:
        result = subprocess.run(
            ["composer", "global", "config", "bin-dir", "--absolute"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.stdout.strip():
            env["PATH"] = f"{result.stdout.strip()}:{env.get('PATH', '')}"
    except Exception as exc:
        logger.warning("Could not determine Composer global bin-dir: %s", exc)
    return env


# When the current generation has to be done (``time.monotonic()``); ``asyncio.to_thread``
# hands it to the thread that runs the commands.
_deadline: ContextVar[float | None] = ContextVar("generation_deadline", default=None)


def _kill_tree(process: subprocess.Popen) -> None:
    """Kill a command and every process that it started."""
    with suppress(psutil.NoSuchProcess):
        root = psutil.Process(process.pid)
        root.suspend()  # it can't start another one meanwhile
        for child in root.children(recursive=True):
            with suppress(psutil.NoSuchProcess):
                child.kill()
        root.kill()
    process.wait()


def _run(cmd: list[str], *, cwd: Path | str, env: dict, timeout: int, check: bool = True) -> None:
    """
    Run a command for at most ``timeout`` seconds, or until the generation's deadline.

    Composer and npm start more processes, and all of them are killed when time is up.
    They stay in the server's process group, so that Ctrl+C stops them too.
    """
    deadline = _deadline.get()
    remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        raise subprocess.TimeoutExpired(cmd, 0)
    process = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL)
    try:
        returncode = process.wait(timeout=remaining)
    except BaseException:
        _kill_tree(process)
        raise
    if check and returncode:
        raise subprocess.CalledProcessError(returncode, cmd)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_docker_zip(upstream_zip_bytes: bytes, context: dict) -> io.BytesIO:
    """
    Re-packages the upstream Laravel source zip, generating an APP_KEY server-side
    and rendering/injecting Docker scaffold files so the archive is ready to run with
    ``docker compose up --build`` — no manual steps required.

    Injected files:
      - Dockerfile
      - docker-compose.yml
      - .env         ← pre-filled, includes a generated APP_KEY
      - .env.docker  ← backup copy
      - README.md
    """
    app_key = generate_app_key()
    ctx = {
        **context,
        "app_key": app_key,
        "app_slug": slugify_app_name(context["app_name"]),
    }

    output_buffer = io.BytesIO()

    with zipfile.ZipFile(io.BytesIO(upstream_zip_bytes), "r") as upstream_zip:
        with zipfile.ZipFile(output_buffer, "w", compression=zipfile.ZIP_DEFLATED) as out_zip:
            for item in upstream_zip.infolist():
                out_zip.writestr(item, upstream_zip.read(item.filename))

            root = upstream_zip.namelist()[0].split("/")[0] + "/"

            for template_path, dest_path in TEMPLATES:
                rendered = _jinja_env.get_template(template_path).render(ctx)
                out_zip.writestr(root + dest_path, rendered)

            # Inject .env (ready to use — no cp step needed) alongside .env.docker
            env_content = _jinja_env.get_template(".env.docker.j2").render(ctx)
            out_zip.writestr(root + ".env", env_content)

    output_buffer.seek(0)
    return output_buffer


async def build_inertia_project_zip(
    context: dict, templates: list[TemplateSpec]
) -> io.BytesIO:
    """
    Scaffolds a complete Laravel + Inertia.js project on the server and returns
    a Docker-ready zip. See ``_build_inertia_project_zip_sync`` for the full flow.

    Raises ``subprocess.TimeoutExpired`` when it takes longer than ``GENERATION_TIMEOUT``.
    """
    _deadline.set(time.monotonic() + GENERATION_TIMEOUT)
    return await asyncio.to_thread(_build_inertia_project_zip_sync, context, templates)


# ---------------------------------------------------------------------------
# Private — synchronous implementation
# ---------------------------------------------------------------------------


def _build_inertia_project_zip_sync(
    context: dict, templates: list[TemplateSpec]
) -> io.BytesIO:
    """
    Server-side project generation flow:

    1. ``composer create-project <kit> <name> --no-scripts`` — installs PHP
       deps without running any post-install artisan commands or migrations.
    2. Copy ``.env.example`` → ``.env``, run ``package:discover``,
       ``key:generate``.
    3. If ``testing_framework == "pest"``, swap PHPUnit for Pest
       (``composer remove phpunit/phpunit``, ``composer require pestphp/pest``,
       ``./vendor/bin/pest --init``). Every Composer call before step 5 runs
       with ``--no-scripts`` — see the note in step 3.
       If ``queue == "redis"``, ``composer require predis/predis`` (same rule),
       then ``package:discover``.
       If ``telescope`` is set, ``composer require laravel/telescope --dev``
       (same rule), ``package:discover``, ``telescope:install``, then
       ``_configure_telescope_dev_only`` so the ``--no-dev`` image still boots.
       If ``horizon`` is set, ``composer require laravel/horizon`` (same rule),
       ``package:discover`` and ``horizon:install``.
       If ``install_boost`` is set, ``composer require laravel/boost --dev``
       (same rule), then ``package:discover``.
    4. Patch ``vite.config`` and the application (fonts from npm, dev server
       address, trusted proxies, root URL, ...), then ``npm install`` — required before ``install:features`` because chisel's
       ``apply`` callback runs ``npm run lint`` / ``npm run format``.
    5. ``php artisan install:features --no-interaction --answers=<json>`` —
       sculpts the project according to the requested auth features (default: none).
       Skipped with ``auth_provider == "workos"``, whose kits have no such command.
       For Pest, the remaining PHPUnit tests are then converted with
       ``pest-plugin-drift`` (after chisel, which prunes tests by PHPUnit form).
    6. Read the generated APP_KEY; render and write Docker scaffold files.
    7. Merge the Docker settings (DB → Docker service hostnames, Redis, etc.) into
       the starter kit's ``.env``, write the result as ``.env`` and ``.env.docker``,
       and git-ignore ``.env.docker`` (it holds the ``APP_KEY``).
    8. Zip everything except ``vendor/``, ``node_modules/``, ``.git/``,
       and ``public/build/`` (Vite handles assets at runtime).
    """
    app_name = slugify_app_name(context["app_name"])
    env = _build_env()

    package_ref = _starter_kit_ref(
        context["starter_kit"], context["auth_provider"], context["teams"]
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        project_dir = Path(tmp_dir) / app_name

        # ── 1. Create project (skip scripts so we control the full flow) ─────
        _run(
            [
                "composer", "create-project", package_ref, app_name,
                "--stability=dev", "--no-interaction", "--no-scripts",
            ],
            cwd=tmp_dir,
            env=env,
            timeout=600,
        )

        # ── 2. Bootstrap Laravel ─────────────────────────────────────────────
        if not (project_dir / ".env").exists():
            shutil.copy(project_dir / ".env.example", project_dir / ".env")

        # Discover packages (replaces post-autoload-dump hook we skipped)
        _run(
            ["php", "artisan", "package:discover", "--ansi"],
            cwd=project_dir,
            env=env,
            timeout=60,
            check=False,
        )
        _run(
            ["php", "artisan", "key:generate", "--ansi"],
            cwd=project_dir,
            env=env,
            timeout=60,
        )

        # ── 3. Swap the test runner to Pest, if requested ─────────────────────
        # Every ``composer remove`` / ``composer require`` that runs before
        # step 5 MUST pass ``--no-scripts``. The starter kits ship
        # ``post-update-cmd: ["@php artisan install:features", ...]`` until
        # chisel has run, and both commands fire ``post-update-cmd``. Letting it
        # run would execute ``install:features`` with no answers, and chisel
        # deletes itself afterwards, so the real step 5 would fail with
        # "Command install:features is not defined". Any future option that
        # adds a package before step 5 should follow the same pattern: pass
        # ``--no-scripts`` and rely on the ``package:discover`` below.
        if context.get("testing_framework") == "pest":
            # Same flow as ``laravel new --pest`` (laravel/installer NewCommand).
            _run(
                ["composer", "remove", "phpunit/phpunit", "--dev", "--no-interaction", "--no-scripts"],
                cwd=project_dir,
                env=env,
                timeout=120,
            )
            _run(
                [
                    "composer", "require", "pestphp/pest", "pestphp/pest-plugin-laravel",
                    "--dev", "--no-interaction", "-W", "--no-scripts",
                ],
                cwd=project_dir,
                env=env,
                timeout=180,
            )
            # Pest 2+ has no ``pest:install`` artisan command (that was Pest 1's
            # Laravel plugin); ``--init`` scaffolds tests/Pest.php instead.
            pest_env = {**env, "PEST_NO_SUPPORT": "true"}
            _run(
                ["php", "./vendor/bin/pest", "--init"],
                cwd=project_dir,
                env=pest_env,
                timeout=60,
            )

            # ``--no-scripts`` skipped the hooks' package discovery; this is the
            # part of them the installer still needs.
            _run(
                ["php", "artisan", "package:discover", "--ansi"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )

        # ── 3b. Redis queue client ────────────────────────────────────────────
        # predis is pure PHP, so the image needs no ``phpredis`` extension. Same
        # ``--no-scripts`` rule as step 3.
        if context.get("queue") == "redis":
            _run(
                ["composer", "require", "predis/predis", "--no-interaction", "--no-scripts"],
                cwd=project_dir,
                env=env,
                timeout=180,
            )
            _run(
                ["php", "artisan", "package:discover", "--ansi"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )

        # ── 3c. Telescope (dev only) ──────────────────────────────────────────
        # ``--dev`` keeps it out of the ``composer install --no-dev`` image, and
        # ``_configure_telescope_dev_only`` makes sure nothing in the app needs
        # it there. Same ``--no-scripts`` rule as step 3.
        if context.get("telescope"):
            _run(
                ["composer", "require", "laravel/telescope", "--dev", "--no-interaction", "--no-scripts"],
                cwd=project_dir,
                env=env,
                timeout=180,
            )
            _run(
                ["php", "artisan", "package:discover", "--ansi"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )
            _run(
                ["php", "artisan", "telescope:install", "--no-interaction"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )
            _configure_telescope_dev_only(project_dir)

        # ── 3d. Laravel Horizon ───────────────────────────────────────────────
        # Same ``--no-scripts`` rule as step 3. The image has ``pcntl`` and
        # ``posix``, which Horizon requires, but this host may not; Composer
        # would refuse the install here, so those platform checks are skipped.
        # ``horizon:install`` publishes ``config/horizon.php`` and
        # ``HorizonServiceProvider`` and registers the provider in
        # ``bootstrap/providers.php``; it needs the package discovered first.
        if context.get("horizon"):
            _run(
                [
                    "composer", "require", "laravel/horizon", "--no-interaction", "--no-scripts",
                    "--ignore-platform-req=ext-pcntl", "--ignore-platform-req=ext-posix",
                ],
                cwd=project_dir,
                env=env,
                timeout=180,
            )
            _run(
                ["php", "artisan", "package:discover", "--ansi"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )
            _run(
                ["php", "artisan", "horizon:install", "--no-interaction"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )
            _configure_horizon_queues(project_dir, context.get("worker_queues", "default").split(","))

        # ── 3e. Laravel Boost (dev only) ──────────────────────────────────────
        # Only the package: ``boost:install`` configures the AI agents it finds on
        # the machine it runs on, so the user runs it (see the generated README).
        # Same ``--no-scripts`` rule as step 3.
        if context.get("install_boost"):
            _run(
                ["composer", "require", "laravel/boost", "--dev", "--no-interaction", "--no-scripts"],
                cwd=project_dir,
                env=env,
                timeout=180,
            )
            _run(
                ["php", "artisan", "package:discover", "--ansi"],
                cwd=project_dir,
                env=env,
                timeout=60,
            )

        # ── 4. npm install (chisel apply callback needs node_modules) ─────────
        # vite.config is patched first: chisel builds the assets in step 5, and the
        # font packages it then needs are installed here.
        font_packages = _use_npm_fonts(project_dir)
        _configure_vite_dev_server(project_dir)
        _configure_trusted_proxies(project_dir)
        _remove_preload_link_headers(project_dir)
        _configure_security_headers(project_dir)
        _configure_stderr_log_stream(project_dir)
        _isolate_tests(project_dir)
        # Each of these two goes to the top of boot(), so the scheme ends up first.
        _configure_root_url(project_dir)
        _configure_force_https_scheme(project_dir)
        if context.get("housekeeping"):
            _schedule_housekeeping(
                project_dir,
                queue=context["queue"],
                telescope=context["telescope"],
                horizon=context["horizon"],
            )
        if context.get("error_pages"):
            _add_error_pages(project_dir, context["starter_kit"])
        npm_install = ["npm", "install"]
        if font_packages:
            npm_install += ["--save-dev", *font_packages]
        _run(npm_install, cwd=project_dir, env=env, timeout=300)

        # ── 5. Sculpt auth features via chisel ───────────────────────────────
        # Default: no features. Pass explicit list to select specific ones. The WorkOS
        # kits have neither chisel nor these features: WorkOS handles the login. There
        # only the formatting that chisel ends with is left to do.
        if context.get("auth_provider") == "workos":
            _format_code(project_dir, env)
        else:
            auth_features: list[str] = [
                f for f in context.get("auth_features", []) if f in AUTH_FEATURE_KEYS
            ]
            answers_json = json.dumps({"auth_features": auth_features})
            _run(
                ["php", "artisan", "install:features", "--no-interaction", f"--answers={answers_json}"],
                cwd=project_dir,
                env=env,
                timeout=300,
            )

        # The config files are final now, and the Pest conversion comes next.
        _write_deploy_config_test(project_dir, templates, {**context, "app_key": "", "app_slug": app_name})
        # Without a registration page, nobody could get an account.
        user_command = context.get("auth_provider") != "workos" and "registration" not in context.get("auth_features", [])
        if user_command:
            _write_user_command(project_dir, teams=context["teams"])

        # ── 5b. Convert the kit's PHPUnit tests to Pest syntax ────────────────
        # Deliberately after chisel, as in ``laravel new --pest``: chisel prunes
        # the tests of unselected features by their PHPUnit method form, so it
        # cannot see them once they are Pest closures (a ``2fa`` project without
        # ``password-confirmation`` would keep a test that can only fail). Still
        # ``--no-scripts``, consistent with the rule in step 3.
        if context.get("testing_framework") == "pest":
            pest_env = {**env, "PEST_NO_SUPPORT": "true"}
            _run(
                ["composer", "require", "pestphp/pest-plugin-drift", "--dev", "--no-interaction", "--no-scripts"],
                cwd=project_dir,
                env=env,
                timeout=180,
            )
            _run(
                ["php", "./vendor/bin/pest", "--drift"],
                cwd=project_dir,
                env=pest_env,
                timeout=120,
            )
            # One-shot conversion plugin: drop it again.
            _run(
                ["composer", "remove", "pestphp/pest-plugin-drift", "--dev", "--no-interaction", "--no-scripts"],
                cwd=project_dir,
                env=env,
                timeout=120,
            )

        # ── 6. Read APP_KEY ───────────────────────────────────────────────────
        app_key = ""
        env_file = project_dir / ".env"
        kit_env = env_file.read_text() if env_file.exists() else ""
        for line in kit_env.splitlines():
            if line.startswith("APP_KEY="):
                app_key = line.split("=", 1)[1].strip()
                break

        # ── 7. Write Docker scaffold files ────────────────────────────────────
        ctx = {**context, "app_key": app_key, "app_slug": app_name, "user_command": user_command}
        for template_path, dest_path, *extra in templates:
            rendered = _jinja_env.get_template(template_path).render({**ctx, **(extra[0] if extra else {})})
            dest = project_dir / dest_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rendered)
            if dest_path.endswith(".sh"):
                dest.chmod(0o755)

        # The template only lists what Docker changes; everything else the starter
        # kit's ``.env`` sets (SESSION_*, CACHE_STORE, MAIL_*, ...) is kept.
        overrides = _jinja_env.get_template(".env.docker.j2").render(ctx)
        env_docker = _merge_env(kit_env, overrides)
        (project_dir / ".env.docker").write_text(env_docker)
        (project_dir / ".env").write_text(env_docker)  # ready for docker compose
        examples = [spec[1] for spec in templates if spec[1].startswith(".env.") and spec[1].endswith(".example")]
        _gitignore(project_dir, ".env.docker", *(name.removesuffix(".example") for name in examples))

        # ── 8. Zip the project ────────────────────────────────────────────────
        _EXCLUDE_TOPS = {"vendor", "node_modules", ".git"}

        output_buffer = io.BytesIO()
        with zipfile.ZipFile(output_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(project_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                rel = file_path.relative_to(project_dir)
                if rel.parts[0] in _EXCLUDE_TOPS:
                    continue
                # Skip Vite build artifacts — the dev container handles assets
                if len(rel.parts) >= 2 and rel.parts[:2] == ("public", "build"):
                    continue
                zf.write(file_path, f"{app_name}/{rel}")

        output_buffer.seek(0)
        return output_buffer

