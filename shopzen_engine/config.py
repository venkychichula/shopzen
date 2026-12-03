"""Environment-backed configuration for the modular AI engine."""
from dataclasses import dataclass
import os

@dataclass(frozen=True)
class EngineConfig:
    autonomy: str = "autonomous"
    local_base_url: str = ""
    local_api_key: str = "ollama"
    local_model: str = "qwen3:4b-instruct"
    local_timeout_seconds: float = 20.0
    cloud_enabled: bool = True

    @classmethod
    def from_env(cls):
        autonomy = os.getenv("SHOPZEN_AGENT_AUTONOMY", "autonomous").strip().lower()
        if autonomy not in {"assisted", "controlled", "autonomous"}:
            autonomy = "controlled"
        try:
            timeout = max(2.0, min(float(os.getenv("SHOPZEN_LOCAL_TIMEOUT", "20")), 90.0))
        except (TypeError, ValueError):
            timeout = 20.0
        return cls(
            autonomy=autonomy,
            local_base_url=os.getenv("SHOPZEN_LOCAL_BASE_URL", "").strip().rstrip("/"),
            local_api_key=os.getenv("SHOPZEN_LOCAL_API_KEY", "ollama").strip() or "ollama",
            local_model=os.getenv("SHOPZEN_LOCAL_MODEL", "qwen3:4b-instruct").strip(),
            local_timeout_seconds=timeout,
            cloud_enabled=os.getenv("SHOPZEN_DISABLE_CLOUD", "false").strip().lower() not in {"1", "true", "yes", "on"},
        )
