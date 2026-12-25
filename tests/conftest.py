import pytest

from services import generation_limits


@pytest.fixture(autouse=True)
def no_generation_limits(monkeypatch):
    """The suite generates hundreds of (stubbed) projects as one client. Its own tests set the limits."""
    limiter = generation_limits.GenerationLimiter(concurrent=1000, per_hour=0)
    monkeypatch.setattr(generation_limits, "limiter", limiter)
    return limiter
