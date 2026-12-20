from __future__ import annotations

import logging
from typing import Dict
from urllib.parse import ParseResult, parse_qs, urlparse

logger = logging.getLogger(__name__)


def _get_query_param(url: str, key: str) -> str | None:
    if not url:
        return None
    try:
        return parse_qs(urlparse(url).query).get(key, [None])[0]
    except (ValueError, TypeError, KeyError, IndexError):
        return None


def _is_v1_endpoint(api_base: str) -> bool:
    if not api_base:
        return False
    return "/openai/v1" in api_base.lower()


def _infer_endpoint_type(api_base: str) -> str:
    if not api_base:
        return "foundry"
    base = api_base.lower()
    if ".openai.azure.com" in base or "/openai/deployments/" in base:
        return "legacy"
    if (
        ".services.ai.azure.com" in base
        or ".models.ai.azure.com" in base
        or ".inference.ai.azure.com" in base
        or ".cognitiveservices.azure.com" in base
    ):
        return "foundry"
    logger.warning("Could not infer Azure endpoint type, defaulting to 'foundry'")
    return "foundry"


_ALLOWED_AZURE_SCHEMES = frozenset({"http", "https"})


def _parse_azure_base(
    api_base: object, *, allow_missing_scheme: bool = False
) -> ParseResult | None:
    if not isinstance(api_base, str):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in api_base):
        return None
    raw = api_base.strip()
    if not raw or any(ch.isspace() for ch in raw) or "\\" in raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if not parsed.scheme:
        if not allow_missing_scheme:
            return None
        if raw.startswith(("/", ":")) or "://" in raw:
            return None
        try:
            parsed = urlparse(f"https://{raw}")
        except ValueError:
            return None
    if parsed.scheme not in _ALLOWED_AZURE_SCHEMES:
        return None
    if "@" in parsed.netloc:
        return None
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname or hostname in {".", ".."}:
        return None
    if port == 0:
        return None
    return parsed


def is_valid_azure_api_base(api_base: object) -> bool:
    """True when ``api_base`` is an HTTP(S) URL with a non-empty host."""
    return _parse_azure_base(api_base, allow_missing_scheme=False) is not None


def is_valid_saved_azure_base(api_base: object) -> bool:
    """Stored endpoints may omit the HTTPS scheme added during normalization."""
    return _parse_azure_base(api_base, allow_missing_scheme=True) is not None


def _strip_legacy_base(api_base: str) -> str:
    parsed = _parse_azure_base(api_base, allow_missing_scheme=True)
    if parsed is None:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


# Path prefixes that must be preserved for foundry endpoints
_FOUNDRY_KEEP_PATHS = ("/anthropic", "/api/projects/")


def _strip_foundry_base(api_base: str) -> str:
    parsed = _parse_azure_base(api_base, allow_missing_scheme=True)
    if parsed is None:
        return ""
    path = parsed.path.rstrip("/")
    for prefix in _FOUNDRY_KEEP_PATHS:
        idx = path.find(prefix)
        if idx != -1:
            return f"{parsed.scheme}://{parsed.netloc}{path[idx:]}"
    return f"{parsed.scheme}://{parsed.netloc}"


def normalize_azure_custom_model_config(config_json: Dict) -> Dict:
    raw_api_base = config_json.get("api_base") or config_json.get("apiBase")
    api_base = raw_api_base if isinstance(raw_api_base, str) else ""
    api_key = config_json.get("api_key") or config_json.get("apiKey")
    api_version = config_json.get("api_version") or config_json.get("apiVersion")

    endpoint_type = config_json.get("azure_endpoint_type") or config_json.get(
        "azureEndpointType"
    )
    if not endpoint_type:
        endpoint_type = _infer_endpoint_type(api_base)

    is_v1 = _is_v1_endpoint(api_base)

    if not api_version:
        if is_v1:
            api_version = "v1"
        else:
            api_version = _get_query_param(api_base, "api-version")

    if endpoint_type == "legacy":
        api_base = _strip_legacy_base(api_base)
    else:
        api_base = _strip_foundry_base(api_base)

    normalized = {
        "api_base": api_base,
        "api_version": api_version,
        "api_key": api_key,
        "azure_endpoint_type": endpoint_type,
    }

    return normalized
