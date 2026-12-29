import re

_DOTTED_CLAUDE_VERSION = re.compile(
    r"^((?:.*/)?(?:(?:[a-z0-9-]+\.)?anthropic\.)?claude-"
    r"(?:(?:opus|sonnet|haiku|fable|mythos)-)?[0-9]+)\.([0-9]+(?:[-.:@][^/]*)?)$"
)


def claude_price_key(name: str) -> str:
    """Dash only the major.minor separator, not the provider or release suffix."""
    if "." not in name or "claude-" not in name:
        return name
    return _DOTTED_CLAUDE_VERSION.sub(r"\1-\2", name)
