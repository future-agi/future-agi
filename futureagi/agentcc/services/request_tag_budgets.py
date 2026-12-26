"""Tag budgets that hold every request with their tag.

At first a tag budget knew only requests with a metadata entry ``tag:<name>``. The
gateway counts a tag in ``x-agentcc-tags`` and in the request's metadata now, too. A
budget from before counts them as well, but it refuses nothing that it did not refuse
before, until somebody saves it again. ``request_tags`` on its entry says that somebody
did (agentcc-gateway internal/plugins/budget/request_tags.go).
"""

from collections.abc import Mapping
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

REQUEST_TAGS = "request_tags"
_NAMES = (REQUEST_TAGS, "requestTags")


def _tags(budgets: Any) -> Mapping[str, Any]:
    tags = budgets.get("tags") if isinstance(budgets, Mapping) else None
    return tags if isinstance(tags, Mapping) else {}


def _parts(entry: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """An entry without the mark, and whether it has it."""
    rest = {name: value for name, value in entry.items() if name not in _NAMES}
    return rest, any(entry.get(name) is True for name in _NAMES)


def mark_saved_tag_budgets(budgets: Any, before: Any) -> Any:
    """``budgets`` with ``request_tags`` on each tag budget that somebody saved.

    That is one that is new or changed against ``before``, the section of the version
    that was active, one that is sent with the mark, and one that has it already. The
    same entry sent back, as a save of something else does, is no save of it. Call it on
    every route that saves settings, not where an older version is put back.
    """
    if not _tags(budgets):
        return budgets
    stored = _tags(before)
    marked: dict[str, Any] = {}
    for name, entry in budgets["tags"].items():
        if not isinstance(entry, Mapping):
            marked[name] = entry
            continue
        rest, saved = _parts(entry)
        was = stored.get(name)
        if isinstance(was, Mapping):
            kept, had = _parts(was)
            saved = saved or had or kept != rest
        else:
            saved = True
        marked[name] = {**rest, REQUEST_TAGS: True} if saved else rest
    return {**budgets, "tags": marked}


def tag_budget_spend(org_id: Any, period: str) -> dict[str, float]:
    """What the gateway counted in ``period`` for each tag budget of the organization.

    A budget whose spend the gateway does not know, or cannot tell, is left out.
    """
    from agentcc.services.gateway_client import GatewayClientError, get_gateway_client

    try:
        answer = get_gateway_client().get_tag_budgets(org_id)
    except (GatewayClientError, ValueError) as error:
        # An older gateway has no such answer, and one may be away.
        logger.info("tag_budget_spend_unknown", error_class=type(error).__name__)
        return {}
    tags = answer.get("tags") if isinstance(answer, Mapping) else None
    spend: dict[str, float] = {}
    for name, one in (tags if isinstance(tags, Mapping) else {}).items():
        if not isinstance(one, Mapping) or one.get("period") != period:
            continue
        spent = one.get("spent_usd")
        if isinstance(spent, int | float) and not isinstance(spent, bool):
            spend[str(name)] = float(spent)
    return spend
