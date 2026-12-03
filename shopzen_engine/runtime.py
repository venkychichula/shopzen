"""Public engine diagnostics without credentials or endpoint secrets."""
from . import ENGINE_VERSION
from .config import EngineConfig
from .providers import provider_status

def get_engine_status(cloud_client=None):
    config = EngineConfig.from_env()
    return {"engine": "ShopZen AI Engine", "engine_version": ENGINE_VERSION,
            "architecture": "hybrid", "autonomy": config.autonomy,
            "providers": provider_status(cloud_client),
            "safety": {"safe_research_auto_execution": config.autonomy == "autonomous",
                       "consequential_actions_require_approval": True}}
