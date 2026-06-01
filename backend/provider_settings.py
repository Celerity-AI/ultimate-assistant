"""Provider configuration and environment building."""

import json
import logging
from pathlib import Path

logger = logging.getLogger("ua.provider_settings")

PROVIDERS_FILE = Path(__file__).parent / "providers.json"
GLOBAL_SETTINGS_FILE = Path(__file__).parent / "data" / "global_settings.json"


def _load_providers() -> dict:
    """Load providers.json. Return empty dict if file missing."""
    if not PROVIDERS_FILE.exists():
        logger.warning(f"providers.json not found at {PROVIDERS_FILE}")
        return {}
    try:
        return json.loads(PROVIDERS_FILE.read_text())
    except Exception as e:
        logger.error(f"Failed to load providers.json: {e}")
        return {}


def _ensure_global_settings() -> None:
    """Create global_settings.json with default if missing."""
    GLOBAL_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not GLOBAL_SETTINGS_FILE.exists():
        GLOBAL_SETTINGS_FILE.write_text(json.dumps({"provider": "claude"}))


def get_global_provider() -> str:
    """Read global provider. Default to 'claude' if missing."""
    _ensure_global_settings()
    try:
        data = json.loads(GLOBAL_SETTINGS_FILE.read_text())
        return data.get("provider", "claude")
    except Exception as e:
        logger.warning(f"Failed to read global_settings.json: {e}")
        return "claude"


def set_global_provider(name: str) -> None:
    """Write global provider. Validates against known providers."""
    providers = _load_providers()
    if name not in providers:
        raise ValueError(f"Unknown provider: {name}")
    _ensure_global_settings()
    data = {"provider": name}
    GLOBAL_SETTINGS_FILE.write_text(json.dumps(data, indent=2))
    logger.info(f"Global provider set to: {name}")


def list_providers() -> list[dict]:
    """Return list of [{id, label, default_model, models}, ...] from providers.json."""
    providers = _load_providers()
    result = []
    for key, val in providers.items():
        entry = {"id": key, "label": val.get("label", key)}
        entry["default_model"] = val.get("default_model")
        entry["models"] = val.get("model_picker", [])
        result.append(entry)
    return result


def get_provider_model_ids(provider_name: str) -> list[str]:
    """Return valid model IDs for a provider, based on model_picker.
    An empty list means no restriction (any model allowed, e.g. passthrough provider)."""
    providers = _load_providers()
    provider = providers.get(provider_name, {})
    picker = provider.get("model_picker", [])
    return [m["id"] for m in picker]


def build_provider_env(provider_name: str) -> dict[str, str]:
    """
    Build environment variables for the given provider.

    - If provider is 'claude' or empty, return {} (use SDK defaults).
    - Otherwise, read the provider block, load the secret file, and return env dict.
    """
    if provider_name == "claude" or not provider_name:
        return {}

    providers = _load_providers()
    provider = providers.get(provider_name)
    if not provider:
        logger.warning(f"Unknown provider '{provider_name}', falling back to Claude")
        return {}

    env = {}

    if "base_url" in provider:
        env["ANTHROPIC_BASE_URL"] = provider["base_url"]

    if "secret_file" in provider:
        secret_path = Path(provider["secret_file"])
        if not secret_path.is_absolute():
            # Relative to repo root (parent of backend/)
            secret_path = Path(__file__).parent.parent / secret_path

        if not secret_path.exists():
            raise RuntimeError(
                f"Provider secret not found: {secret_path}\n"
                f"Create this file with your {provider_name} API key to use this provider."
            )

        secret_value = secret_path.read_text().strip()
        env["ANTHROPIC_AUTH_TOKEN"] = secret_value

    models = provider.get("models", {})
    if "default" in models:
        env["ANTHROPIC_MODEL"] = models["default"]
        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = models["default"]
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = models["default"]
    if "fast" in models:
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = models["fast"]
        env["CLAUDE_CODE_SUBAGENT_MODEL"] = models["fast"]

    logger.info(f"Built env for provider: {provider_name} (base_url={provider.get('base_url', 'default')})")
    return env
