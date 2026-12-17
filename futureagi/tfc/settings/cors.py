"""Resolve and validate CORS origin settings."""

from collections.abc import Sequence

SETTING_NAME = "CORS_ALLOWED_ORIGINS"


def resolve_cors_settings(
    origins: Sequence[str],
    origin_regexes: Sequence[str] = (),
) -> dict[str, object]:
    """Compute django-cors-headers settings without combining wildcard and credentials.

    - Explicit origins or regexes: allow only those origins with credentials enabled.
    - Explicit ``"*"`` in origins: allow all origins without credentials.
    - Unset/empty: fail closed (allow no cross-origin origins and disable credentials).
    """
    cleaned_origins = [o for o in origins if o]
    cleaned_regexes = [r for r in origin_regexes if r]
    allow_all = "*" in cleaned_origins

    if allow_all:
        return {
            "CORS_ALLOW_ALL_ORIGINS": True,
            "CORS_ORIGIN_ALLOW_ALL": True,
            "CORS_ALLOWED_ORIGINS": [],
            "CORS_ALLOWED_ORIGIN_REGEXES": cleaned_regexes,
            "CORS_ORIGIN_REGEX_WHITELIST": cleaned_regexes,
            "CORS_ALLOW_CREDENTIALS": False,
        }

    has_allowlist = bool(cleaned_origins or cleaned_regexes)
    return {
        "CORS_ALLOW_ALL_ORIGINS": False,
        "CORS_ORIGIN_ALLOW_ALL": False,
        "CORS_ALLOWED_ORIGINS": cleaned_origins,
        "CORS_ALLOWED_ORIGIN_REGEXES": cleaned_regexes,
        "CORS_ORIGIN_REGEX_WHITELIST": cleaned_regexes,
        "CORS_ALLOW_CREDENTIALS": has_allowlist,
    }


def check_cors_origins_setting(
    cloud_deployment: object,
    cors_allowed_origins: Sequence[str],
    cors_allowed_origin_regexes: Sequence[str],
    logger,
) -> bool:
    """Log a warning at startup if a hosted deployment has no CORS origins configured.

    Returns True when origins are configured or when running outside a hosted
    cloud deployment. Never raises.
    """
    if cors_allowed_origins or cors_allowed_origin_regexes:
        return True
    if str(cloud_deployment or "").strip():
        logger.warning(
            "cors_allowed_origins_missing",
            setting=SETTING_NAME,
            detail=(
                "no explicit browser origins configured; cross-origin credentialed "
                "requests are disabled; see CORS_ALLOWED_ORIGINS in "
                "deploy/env-reference.toml"
            ),
        )
        return False
    return True
