"""The places a judge's config keeps its instructions."""

from copy import deepcopy
from typing import Any


def _same(left: Any, right: Any) -> bool:
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.strip() == right.strip() != ""
    )


def with_instructions(config: dict[str, Any], instructions: str) -> dict[str, Any]:
    """``config`` judging by ``instructions``.

    The app stores an LLM judge's instructions as its system prompt and its one
    system message too. A copy of the old instructions follows the new ones, or
    the judge would read both. A text of its own stays as it is.
    """
    old = config.get("rule_prompt")
    changed = {**config, "rule_prompt": instructions}
    if _same(config.get("system_prompt"), old):
        changed["system_prompt"] = instructions
    messages = config.get("messages")
    if (
        isinstance(messages, list)
        and len(messages) == 1
        and isinstance(messages[0], dict)
        and messages[0].get("role") == "system"
        and _same(messages[0].get("content"), old)
    ):
        changed["messages"] = [{**deepcopy(messages[0]), "content": instructions}]
    return changed
