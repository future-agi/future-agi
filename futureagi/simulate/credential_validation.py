"""Credential names and values shared by transport and stored-file decoding."""

from collections.abc import Iterable, Mapping

RUNNER_RESERVED_ENVIRONMENT = {
    "DOCKER_HOST",
    "FI_API_KEY",
    "FI_BASE_URL",
    "FI_SECRET_KEY",
    "HARNESS_PLATFORM_API_KEY",
    "HARNESS_PLATFORM_SECRET_KEY",
    "HARNESS_PLATFORM_URL",
    "HARNESS_WEBHOOK_HOST",
    "HARNESS_WEBHOOK_PORT",
    "HOME",
    "PATH",
    "PYTHONPATH",
}

PLATFORM_MANAGED_ENVIRONMENT_PREFIXES = ("SIMULATOR_", "ALK_")
MAX_AGENT_ENV_NAMES = 200
ENCRYPTED_PREFIX = "enc::"
STORED_PREFIX_ERROR = "Credential value cannot start with the reserved storage prefix."


def has_encrypted_prefix(value: object) -> bool:
    """Whether ``value`` is a string starting with the stored ciphertext prefix."""
    return isinstance(value, str) and value.lstrip().startswith(ENCRYPTED_PREFIX)


def is_reserved_environment_name(name: object) -> bool:
    """Whether ``name`` is owned by the runner/platform and must never be asked from users."""
    if not isinstance(name, str) or not name:
        return False
    return name in RUNNER_RESERVED_ENVIRONMENT or name.startswith(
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


def check_variable_values(values: Mapping[str, object]) -> list[str]:
    """What is wrong with a map of variable values, by name; never a value."""
    if len(values) > 100:
        return ["at most 100 values may be stored at once"]
    invalid = [
        name
        for name in values
        if not name
        or not name.replace("_", "").isalnum()
        or name[0].isdigit()
        or name in RUNNER_RESERVED_ENVIRONMENT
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


def check_credential_values(values: Mapping[str, object]) -> list[str]:
    """Credential input problems by name, without exposing any values."""
    problems = check_variable_values(values)
    reserved = sorted(
        name
        for name in values
        if str(name).startswith(PLATFORM_MANAGED_ENVIRONMENT_PREFIXES)
    )
    if reserved:
        problems.append(
            f"{' and '.join(PLATFORM_MANAGED_ENVIRONMENT_PREFIXES)} names are reserved"
            f" for platform-managed credentials: {', '.join(reserved)}"
        )
    not_text = sorted(
        name for name, value in values.items() if not isinstance(value, str)
    )
    if not_text:
        problems.append(f"values must be strings: {', '.join(not_text)}")
    return problems
