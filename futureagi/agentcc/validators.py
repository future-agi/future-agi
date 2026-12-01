import re

SAFE_AGENTCC_NAME_REGEX = re.compile(r"^[A-Za-z0-9_-]+$")
SAFE_AGENTCC_NAME_ERROR = (
    "Name can only contain letters, numbers, hyphens, and underscores"
)


def validate_safe_agentcc_name(value: str) -> str:
    cleaned = value.strip()
    if not SAFE_AGENTCC_NAME_REGEX.fullmatch(cleaned):
        raise ValueError(SAFE_AGENTCC_NAME_ERROR)
    return cleaned


KEY_ACCESS_PATTERN_MAX_LENGTH = 255


def validate_key_access_patterns(patterns: list[str]) -> list[str]:
    """Check a key's allowed-model or allowed-provider patterns.

    A pattern is a name, where ``*`` matches any run of characters, optionally
    prefixed with ``-`` to exclude what it matches. The gateway carries the
    provider list as comma-separated text, so commas are refused everywhere.
    """
    for pattern in patterns:
        if not pattern:
            raise ValueError("Patterns cannot be empty")
        if len(pattern) > KEY_ACCESS_PATTERN_MAX_LENGTH:
            raise ValueError(
                f"Pattern is longer than {KEY_ACCESS_PATTERN_MAX_LENGTH} characters"
            )
        if any(ch.isspace() or not ch.isprintable() for ch in pattern):
            raise ValueError(
                f"Pattern {pattern!r} cannot contain spaces or control characters"
            )
        if "," in pattern:
            raise ValueError(f"Pattern {pattern!r} cannot contain a comma")
        body = pattern[1:] if pattern.startswith("-") else pattern
        if not body:
            raise ValueError("An exclude needs a name or pattern after '-'")
        if body.startswith("-"):
            raise ValueError(f"Pattern {pattern!r} has more than one leading '-'")
    return patterns
