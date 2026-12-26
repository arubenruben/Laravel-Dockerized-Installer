from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from dto.responses.health_response import HealthResponse
from dto.router.v2 import router as v2_router

app = FastAPI(
    title="Laravel Dockerized Installer",
    description="Download a Laravel project that is ready to run and deploy with Docker.",
    version="1.0.0",
)

app.include_router(v2_router)


@app.get("/", include_in_schema=False)
async def root_redirect():
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["utility"], response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(status="healthy")
