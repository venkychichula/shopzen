"""Cloud/local OpenAI-compatible model routing with safe opt-in local fallback."""
import json
from .config import EngineConfig

def _local_client(config):
    if not config.local_base_url:
        return None
    try:
        from openai import OpenAI
        return OpenAI(api_key=config.local_api_key, base_url=config.local_base_url,
                      timeout=config.local_timeout_seconds, max_retries=0)
    except ImportError:
        return None

def complete_json(messages, cloud_client=None, cloud_models=None):
    """Try configured cloud models, then local only when explicitly configured."""
    config = EngineConfig.from_env()
    providers = []
    if config.cloud_enabled and cloud_client:
        providers.extend(("cloud", cloud_client, model) for model in (cloud_models or []))
    local = _local_client(config)
    if local and config.local_model:
        providers.append(("local", local, config.local_model))
    if not providers:
        raise RuntimeError("No AI provider is configured. Configure GROQ_API_KEY or SHOPZEN_LOCAL_BASE_URL.")
    errors = []
    for provider_name, provider_client, model in providers:
        try:
            response = provider_client.chat.completions.create(
                model=model, messages=messages, temperature=0.3,
                response_format={"type": "json_object"})
            content = response.choices[0].message.content
            if not content:
                raise ValueError("Provider returned an empty response.")
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError("Provider response must be a JSON object.")
            return json.dumps(parsed), model
        except Exception as exc:
            detail = f"{provider_name}/{model}: {str(exc)[:180]}"
            errors.append(detail)
            print("AI PROVIDER ERROR:", detail)
    raise RuntimeError("All configured AI providers failed: " + " | ".join(errors))

def provider_status(cloud_client=None):
    config = EngineConfig.from_env()
    return {"cloud_configured": bool(config.cloud_enabled and cloud_client),
            "local_configured": bool(config.local_base_url),
            "local_model": config.local_model if config.local_base_url else None,
            "autonomy": config.autonomy,
            "routing": "cloud_then_local" if config.local_base_url else "cloud_only"}
