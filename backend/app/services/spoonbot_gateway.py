from __future__ import annotations

import hashlib

from app.core.config import get_settings

settings = get_settings()


def build_spoonbot_gateway_api_key(sandbox_id: str) -> str:
    """Derive a stable per-sandbox API key shared by API and worker processes."""
    raw = f"{settings.SECRET_KEY}:{sandbox_id}".encode("utf-8")
    key_hash = hashlib.sha256(raw).hexdigest()
    return f"sk_live_{key_hash}"


def provider_api_key_env_name(provider: str) -> str:
    provider_name = provider.lower().strip()
    if provider_name == "anthropic":
        return "ANTHROPIC_API_KEY"
    if provider_name == "openai":
        return "OPENAI_API_KEY"
    if provider_name == "deepseek":
        return "DEEPSEEK_API_KEY"
    if provider_name == "gemini":
        return "GEMINI_API_KEY"
    if provider_name == "openrouter":
        return "OPENROUTER_API_KEY"
    return "OPENAI_API_KEY"
