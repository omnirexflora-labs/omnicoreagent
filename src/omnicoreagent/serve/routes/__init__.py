"""OmniServe route composition."""

from fastapi import APIRouter, Depends

from ..config import OmniServeConfig
from ..identity import who_is_asking
from .health import create_health_router
from .metrics import create_metrics_router
from .runs import create_runs_router
from .sessions import create_sessions_router
from .telemetry import create_telemetry_router
from .tools import create_tools_router


def create_agent_router(config: OmniServeConfig) -> APIRouter:
    """Create the complete OmniServe API router."""
    router = APIRouter(dependencies=[Depends(who_is_asking)])
    router.include_router(create_health_router())
    router.include_router(create_runs_router())
    router.include_router(create_sessions_router())
    router.include_router(create_telemetry_router())
    router.include_router(create_tools_router())
    router.include_router(create_metrics_router())
    if config.background_enabled:
        from .background import create_background_router
        from .goals import create_goals_router

        router.include_router(create_background_router())
        router.include_router(create_goals_router())
    return router
