import asyncio

from fastapi import FastAPI
from services import github_service
from contextlib import asynccontextmanager
from dto.router.v1 import router as v1_router
from dto.router.v2 import router as v2_router
from fastapi.openapi.utils import get_openapi
from fastapi.responses import RedirectResponse
from dto.responses.health_response import HealthResponse



# ---------------------------------------------------------------------------
# Lifespan: keep the version list up to date in the background
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Not awaited: only /v1/release needs the list, so GitHub being unreachable must not keep
    # the rest of the API from starting.
    github_service.load_cached_versions()
    refresher = asyncio.create_task(github_service.keep_versions_fresh(on_update=_reset_openapi_schema))
    yield
    refresher.cancel()


def _reset_openapi_schema() -> None:
    """Make /docs rebuild the schema, which lists the available versions."""
    app.openapi_schema = None


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Laravel Dockerized Installer",
    description="Download a Docker-ready Laravel project for any official release.",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(v1_router)
app.include_router(v2_router)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
async def root_redirect():
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["utility"], response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(status="healthy")


# ---------------------------------------------------------------------------
# Patch OpenAPI schema to surface dynamic version enum in Swagger UI
# ---------------------------------------------------------------------------


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    version_enum = github_service.get_version_enum()
    if version_enum is not None:
        versions_list = [e.value for e in version_enum]  # type: ignore[attr-defined]
        try:
            param = schema["paths"]["/v1/release"]["get"]["parameters"][0]
            param["schema"]["enum"] = versions_list
            param["schema"]["example"] = versions_list[0] if versions_list else None
        except (KeyError, IndexError):
            pass
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = custom_openapi  # type: ignore[method-assign]
