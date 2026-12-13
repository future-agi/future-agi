"""Endpoint and credential validation helpers for customer-supplied model configs."""

from __future__ import annotations

from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, assert_url_host_public

# Keys of a stored model configuration that name a base URL litellm (or the
# custom handler) connects to.
MODEL_CONFIG_URL_KEYS = ("api_base", "apiBase", "base_url", "endpoint_url")

# A string that starts with one of these (trimmed, in any case) holds a
# reference (such as os.environ/... or oidc/...) instead of a literal value.
_PLATFORM_VALUE_PREFIXES = ("os.environ/", "oidc/")
PLATFORM_VALUE_FORMS = dict(
    zip(_PLATFORM_VALUE_PREFIXES, ("name", "issuer"), strict=True)
)

# Reserved identity fields that a stored model configuration may never set.
_PLATFORM_IDENTITY_FIELDS = frozenset(
    {
        "aws_role_name",
        "aws_session_name",
        "aws_web_identity_token",
        "aws_sts_endpoint",
        "aws_profile_name",
        "aws_external_id",
        "vertex_ai_service_account_email",
    }
)

# Arguments of a call that carry what is sent to the model (a prompt may
# quote any text), not a credential or a connection setting.
_CALL_CONTENT_ARGS = frozenset(
    {
        "messages",
        "prompt",
        "input",
        "file",
        "tools",
        "functions",
        "tool_choice",
        "function_call",
        "response_format",
        "metadata",
        "stop",
        "user",
    }
)

INVALID_MODEL_CONFIGURATION = (
    "This model configuration is not valid; enter the key and settings from "
    "your provider."
)

# Where a Google key may say the platform signs in: for each field it may
# give, one of Google's own values. A field it does not give is Google's own
# by default.
_GOOGLES_OWN_ADDRESSES = {
    "token_uri": frozenset(
        {
            "https://oauth2.googleapis.com/token",
            # older genuine keys
            "https://accounts.google.com/o/oauth2/token",
        }
    ),
    "auth_uri": frozenset(
        {
            "https://accounts.google.com/o/oauth2/auth",
            "https://accounts.google.com/o/oauth2/v2/auth",
        }
    ),
    "universe_domain": frozenset({"googleapis.com"}),
}


class CustomModelConfigError(ValueError):
    """A custom model configuration that cannot be saved; ``str()`` says what
    to fix and is safe to show the user."""


class ModelConfigurationRefused(CustomModelConfigError):
    """A model configuration, or the credentials of a call, holds a reference
    (such as os.environ/... or oidc/...) instead of a literal value.
    ``str()`` is ``INVALID_MODEL_CONFIGURATION`` and nothing else."""

    def __init__(self) -> None:
        super().__init__(INVALID_MODEL_CONFIGURATION)


def _nodes(value):
    """Yield ``value`` and every nested element of dicts/lists/tuples/sets once."""
    pending, seen = [value], set()
    while pending:
        current = pending.pop()
        if isinstance(current, dict | list | tuple | set | frozenset):
            if id(current) in seen:
                continue
            seen.add(id(current))
            pending.extend(current.values() if isinstance(current, dict) else current)
        yield current


def platform_value_references(value):
    """Yield ``(form, rest)`` for each string holding an os.environ/ or oidc/ reference."""
    for current in _nodes(value):
        if not isinstance(current, str):
            continue
        trimmed = current.strip()
        lowered = trimmed.lower()
        for prefix in _PLATFORM_VALUE_PREFIXES:
            if lowered.startswith(prefix):
                yield PLATFORM_VALUE_FORMS[prefix], trimmed[len(prefix) :]
                break


def names_platform_value(value) -> bool:
    """Return True if any string in ``value`` holds a platform reference."""
    return next(platform_value_references(value), None) is not None


def refuse_platform_values(value) -> None:
    """Raise ModelConfigurationRefused when ``names_platform_value(value)``."""
    if names_platform_value(value):
        raise ModelConfigurationRefused()


def refuse_platform_values_in_call(kwargs) -> None:
    """Raise ModelConfigurationRefused if any non-content call kwarg holds a reference."""
    if not isinstance(kwargs, dict):
        return
    refuse_platform_values(
        [value for name, value in kwargs.items() if name not in _CALL_CONTENT_ARGS]
    )


def _is_platform_identity_field(name) -> bool:
    return isinstance(name, str) and name.strip().lower() in _PLATFORM_IDENTITY_FIELDS


def sets_platform_identity_field(value) -> bool:
    """Return True if any dict in ``value`` sets a reserved platform identity field."""
    for current in _nodes(value):
        if isinstance(current, dict) and any(
            _is_platform_identity_field(k) for k in current
        ):
            return True
    return False


def assert_model_config_endpoints_allowed(
    config, *, allow_unresolvable: bool = False
) -> None:
    """Raise SsrfBlocked if any base URL in ``config`` targets a disallowed address."""
    if not isinstance(config, dict):
        return
    for key in MODEL_CONFIG_URL_KEYS:
        value = config.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise SsrfBlocked("invalid_url")
        try:
            assert_url_host_public(value)
        except HostNotResolved:
            if not allow_unresolvable:
                raise


def signs_in_only_at_googles_own_addresses(key) -> bool:
    """Whether a Google service-account key (a dict) says the platform signs
    in only at Google's own addresses: each field of
    ``_GOOGLES_OWN_ADDRESSES`` it gives is text equal to one of that field's
    values once surrounding whitespace is trimmed, and nothing else (another
    case, a port, userinfo, a path, a query or a trailing slash is another
    address; a value that is not text is refused). A field it does not give
    is Google's own by default. Anything other than a dict is refused
    (False).
    """
    if not isinstance(key, dict):
        return False
    for field, googles_own in _GOOGLES_OWN_ADDRESSES.items():
        if field not in key:
            continue
        value = key[field]
        if not isinstance(value, str) or value.strip() not in googles_own:
            return False
    return True
