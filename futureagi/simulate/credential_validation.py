"""Credential names and values shared by transport and stored-file decoding."""

import re
from collections.abc import Iterable, Mapping

RUNNER_RESERVED_ENVIRONMENT = frozenset(
    {
        "DOCKER_HOST",
        "HARNESS_OBSERVABILITY",
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_OBSERVABILITY_PROJECT",
        "HARNESS_OBSERVABILITY_SECRET_KEY",
        "HARNESS_OBSERVABILITY_URL",
        "HARNESS_PLATFORM_API_KEY",
        "HARNESS_PLATFORM_SECRET_KEY",
        "HARNESS_PLATFORM_URL",
        "HARNESS_PLATFORM_WORKSPACE_ID",
        "HARNESS_WEBHOOK_HOST",
        "HARNESS_WEBHOOK_PORT",
        "HOME",
        "PATH",
        "PYTHONPATH",
    }
)

RUNTIME_STEERING_ENVIRONMENT = frozenset(
    {
        "BASH_ENV",
        "BROWSER",
        "CLAUDE_CONFIG_DIR",
        "ENV",
        "GCONV_PATH",
        "GLIBC_TUNABLES",
        "GODEBUG",
        "HOSTALIASES",
        "LOCALDOMAIN",
        "LOCPATH",
        "NLSPATH",
        "NODE_OPTIONS",
        "NODE_PATH",
        "NODE_REPL_EXTERNAL_MODULE",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "OPENSSL_CONF",
        "OPENSSL_ENGINES",
        "OPENSSL_MODULES",
        "PERL5LIB",
        "PERL5OPT",
        "PWD",
        "PYTHONBREAKPOINT",
        "PYTHONHOME",
        "PYTHONINSPECT",
        "PYTHONPLATLIBDIR",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONWARNINGS",
        "RES_OPTIONS",
        "RUBYLIB",
        "RUBYOPT",
        "SHELL",
        "SSLKEYLOGFILE",
        "TMPDIR",
        "USER",
        "VIRTUAL_ENV",
    }
)
RUNTIME_STEERING_ENVIRONMENT_PREFIXES = (
    "BUILDKIT_",
    "BUILDX_",
    "CLAUDE_CODE_",
    "COMPOSE_",
    "DOCKER_",
    "DYLD_",
    "GIT_",
    "LD_",
    "SSH_",
    "XDG_",
)
TOOL_CREDENTIAL_PREFIXES = ("DOCKER_", "GIT_", "SSH_")
TOOL_CREDENTIAL_SUFFIXES = (
    "_PASSWORD",
    "_PRIVATE_KEY",
    "_TOKEN",
    "_USER",
    "_USERNAME",
)
PLATFORM_MANAGED_ENVIRONMENT_PREFIXES = ("SIMULATOR_", "ALK_")
MAX_AGENT_ENV_NAMES = 200
MAX_ENV_CHOICES = 8
MAX_CHOICE_NAMES = 20
ENCRYPTED_PREFIX = "enc::"
STORED_PREFIX_ERROR = "Credential value cannot start with the reserved storage prefix."


def has_encrypted_prefix(value: object) -> bool:
    """Whether ``value`` is a string starting with the stored ciphertext prefix."""
    return isinstance(value, str) and value.lstrip().startswith(ENCRYPTED_PREFIX)


_SENSITIVE_EXACT = frozenset(
    {
        "secret",
        "secrets",
        "secretkey",
        "token",
        "password",
        "passwords",
        "pass",
        "passwd",
        "passphrase",
        "pwd",
        "apikey",
        "api_key",
        "private_key",
        "authorization",
        "auth_header",
        "bearer",
        "dsn",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "connection_string",
        "conn_str",
        "connstr",
    }
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:"
    r"secrets?|secretkey"
    r"|passwords?|passwd|passphrases?"
    r"|credentials?"
    r"|cookies?"
    r"|authorization|auth_header|bearer"
    r"|connection_?string|conn_?str"
    r"|service_role"
    r"|apikey"
    r"|(?:api|access|secret|private|priv|auth|signing|encryption|master|client|session|webhook|hmac|ssh|tls|ssl|pem)_?keys?"
    r"|(?:api|auth|access|bearer|refresh|bot|session|oauth|signing|webhook|csrf|xsrf|id|client|app|user|service)_tokens?"
    r"|token_(?:secret|value|key)"
    r")(?:$|_)"
    r"|(?:^|_)(?:pass|pwd|dsn|sk)$",
    re.IGNORECASE,
)
_TOKEN_SUFFIX_RE = re.compile(r"_token$", re.IGNORECASE)
_NON_SECRET_TOKEN_PREFIXES = frozenset(
    {
        "max",
        "min",
        "num",
        "total",
        "prompt",
        "input",
        "output",
        "completion",
        "context",
        "avg",
        "mean",
        "target",
        "budget",
        "limit",
        "count",
    }
)


def is_sensitive_environment_name(name: object) -> bool:
    """Whether a field/environment name denotes secret material that must never enter plaintext."""
    if not isinstance(name, str):
        return False
    cleaned = re.sub(r"[-\s]+", "_", name.strip()).lower()
    if not cleaned:
        return False
    if cleaned in _SENSITIVE_EXACT or _SENSITIVE_KEY_RE.search(cleaned):
        return True
    if _TOKEN_SUFFIX_RE.search(cleaned):
        prefix = cleaned[: -len("_token")].rsplit("_", 1)[-1]
        return prefix not in _NON_SECRET_TOKEN_PREFIXES
    return False


def is_tool_credential_name(name: str) -> bool:
    """True for customer credentials under GIT_*, SSH_*, or DOCKER_* prefixes."""
    key = str(name).strip().upper()
    return key.startswith(TOOL_CREDENTIAL_PREFIXES) and key.endswith(
        TOOL_CREDENTIAL_SUFFIXES
    )


def is_runner_reserved_environment(name: str) -> bool:
    """True for runner-owned, runtime-steering, or ALK_* env names, case-insensitively."""
    key = str(name).strip().upper()
    if key in RUNNER_RESERVED_ENVIRONMENT or key.startswith("ALK_"):
        return True
    if is_tool_credential_name(key):
        return False
    return key in RUNTIME_STEERING_ENVIRONMENT or key.startswith(
        RUNTIME_STEERING_ENVIRONMENT_PREFIXES
    )


_LEGACY_RUNTIME_STEERING_ENVIRONMENT = frozenset(
    {
        "BASH_ENV",
        "NODE_OPTIONS",
        "PWD",
        "PYTHONHOME",
        "SHELL",
        "TMPDIR",
        "USER",
        "VIRTUAL_ENV",
    }
)
_LEGACY_RUNTIME_STEERING_ENVIRONMENT_PREFIXES = ("LD_",)


def is_valid_stored_credential_alias(name: object) -> bool:
    """Structural and pre-existing reserved check for already-stored credential envelopes.

    Allows aliases that only became reserved under the expanded steering denylist
    (such as ``SSH_KEY`` or ``DOCKER_CONFIG``) to keep decoding on read,
    adaptation, and composition paths while continuing to refuse malformed names,
    runner/platform-owned names, and pre-existing steering names (``LD_*``,
    ``NODE_OPTIONS``, ``BASH_ENV``, ``PYTHONHOME``, ``TMPDIR``, ``SHELL``,
    ``USER``, ``PWD``, ``VIRTUAL_ENV``).
    """
    if not isinstance(name, str) or not name:
        return False
    if not name.replace("_", "").isalnum() or name[0].isdigit():
        return False
    key = name.strip().upper()
    return (
        key not in RUNNER_RESERVED_ENVIRONMENT
        and key not in _LEGACY_RUNTIME_STEERING_ENVIRONMENT
        and not key.startswith(_LEGACY_RUNTIME_STEERING_ENVIRONMENT_PREFIXES)
        and not key.startswith(PLATFORM_MANAGED_ENVIRONMENT_PREFIXES)
    )


def is_reserved_environment_name(name: object) -> bool:
    """Whether ``name`` is owned by the runner/platform and must never be asked from users."""
    if not isinstance(name, str):
        return False
    key = name.strip().upper()
    if not key:
        return False
    return is_runner_reserved_environment(key) or key.startswith(
        PLATFORM_MANAGED_ENVIRONMENT_PREFIXES
    )


def filter_user_environment_names(names: Iterable[object]) -> list[str]:
    """Keep only non-empty string env names that are not runner-reserved or platform-managed."""
    return [
        name
        for name in names
        if isinstance(name, str) and name and not is_reserved_environment_name(name)
    ]


def user_agent_env_names(
    env_names: Iterable[object], required_env_names: Iterable[object]
) -> tuple[list[str], list[str]]:
    required = list(dict.fromkeys(filter_user_environment_names(required_env_names)))[
        :MAX_AGENT_ENV_NAMES
    ]
    merged = list(
        dict.fromkeys([*required, *filter_user_environment_names(env_names)])
    )[:MAX_AGENT_ENV_NAMES]
    return merged, required


def user_env_choices(
    choices: Iterable[object], required: Iterable[object] = ()
) -> list[list[str]]:
    taken = set(filter_user_environment_names(required))
    kept: list[list[str]] = []
    for choice in choices or ():
        if isinstance(choice, str | bytes) or not isinstance(choice, Iterable):
            continue
        names = sorted(set(filter_user_environment_names(choice)) - taken)
        if len(names) < 2 or len(names) > MAX_CHOICE_NAMES or names in kept:
            continue
        kept.append(names)
        if len(kept) == MAX_ENV_CHOICES:
            break
    return kept


def usable_env_choices(choices: Iterable[Iterable[str]]) -> list[list[str]]:
    return user_env_choices(
        [
            [name for name in choice if not check_credential_values({name: ""})]
            for choice in choices
        ]
    )


def choice_label(names: Iterable[str]) -> str:
    return " or ".join(names)


def check_variable_values(
    values: Mapping[str, object], *, allow_legacy_stored: bool = False
) -> list[str]:
    """What is wrong with a map of variable values, by name; never a value."""
    if len(values) > 100:
        return ["at most 100 values may be stored at once"]
    if allow_legacy_stored:
        invalid = [
            name for name in values if not is_valid_stored_credential_alias(name)
        ]
    else:
        invalid = [
            name
            for name in values
            if not name
            or not name.replace("_", "").isalnum()
            or name[0].isdigit()
            or is_runner_reserved_environment(name)
        ]
    if invalid:
        return [
            "invalid or runner-reserved environment names: "
            f"{', '.join(sorted(invalid))}"
        ]
    secret_bytes = sum(
        len(value.encode("utf-8"))
        for value in values.values()
        if isinstance(value, str)
    )
    if secret_bytes > 1_048_576:
        return ["environment values may not exceed 1 MiB"]
    if any(has_encrypted_prefix(value) for value in values.values()):
        return [STORED_PREFIX_ERROR]
    return []


def check_credential_values(
    values: Mapping[str, object], *, allow_legacy_stored: bool = False
) -> list[str]:
    """Credential input problems by name, without exposing any values."""
    problems = check_variable_values(values, allow_legacy_stored=allow_legacy_stored)
    reserved = sorted(
        name for name in values if str(name).strip().upper().startswith("SIMULATOR_")
    )
    if reserved:
        problems.append(
            "SIMULATOR_ names are reserved for platform-managed credentials: "
            f"{', '.join(reserved)}"
        )
    not_text = sorted(
        name for name, value in values.items() if not isinstance(value, str)
    )
    if not_text:
        problems.append(f"values must be strings: {', '.join(not_text)}")
    return problems


_GOOGLE_SERVICE_ACCOUNT_FIELDS = frozenset(
    {"type", "project_id", "client_email", "private_key"}
)


def validate_google_service_account(document: object) -> str | None:
    """Validate a parsed Google service-account JSON document.

    Returns an error message when invalid, or ``None`` when valid.
    """
    if not isinstance(document, dict):
        return "Google credential JSON must contain an object"
    missing_fields = [
        field for field in _GOOGLE_SERVICE_ACCOUNT_FIELDS if not document.get(field)
    ]
    if document.get("type") != "service_account" or missing_fields:
        return (
            "Google credential file must be service-account JSON containing "
            "type, project_id, client_email, and private_key"
        )
    return None
