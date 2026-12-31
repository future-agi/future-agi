"""Tag budgets that hold every request with their tag.

At first a tag budget knew only requests with a metadata entry ``tag:<name>``. The
gateway counts a tag in ``x-agentcc-tags`` and in the request's metadata now, too. A
budget from before counts them as well, but it refuses nothing that it did not refuse
before, until somebody saves it again (AgentccHeldRequestTags). The gateway is told so by
``request_tags`` on the budget's entry, which is added when the settings are sent and is
never stored in them (agentcc-gateway internal/plugins/budget/request_tags.go).
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import structlog
from django.core.cache import cache

logger = structlog.get_logger(__name__)

REQUEST_TAGS = "request_tags"
_NAMES = (REQUEST_TAGS, "requestTags")
# What a gateway of the release before does not know in a budget's entry: the mark, and
# that model limits hold without a limit above them.
_NEWER_NAMES = (*_NAMES, "per_model_alone", "perModelAlone")
_LEVELS = ("teams", "users", "keys", "tags")
# The page waits for the gateway's count, and shows the rest without it.
READ_SECONDS = 2.0

OLDER_GATEWAY = (
    "Saved. The gateway is of an older version: it does not count a tag in "
    "x-agentcc-tags or in a request's metadata yet, so tag budgets hold what they "
    "held before. Nor does it apply the model limits of a budget that has no limit of "
    "its own. Update the gateway."
)
_OLDER_GATEWAY_SECONDS = 60 * 60

# Of so many removed budgets the mark is kept, the last ones.
REMOVED_KEPT = 1000


def _tags(budgets: Any) -> Mapping[str, Any]:
    tags = budgets.get("tags") if isinstance(budgets, Mapping) else None
    return tags if isinstance(tags, Mapping) else {}


def _parts(entry: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """An entry without the mark, and whether it has it."""
    rest = {name: value for name, value in entry.items() if name not in _NAMES}
    return rest, any(entry.get(name) is True for name in _NAMES)


def _held(org_id: Any) -> list[str]:
    from agentcc.models import AgentccHeldRequestTags

    tags = (
        AgentccHeldRequestTags.objects.filter(organization_id=org_id)
        .values_list("tags", flat=True)
        .first()
    )
    return list(tags or ())


def save_tag_budgets(org: Any, budgets: Any, before: Any) -> Any:
    """``budgets`` as they are stored, and remember which tag budgets somebody saved.

    That is one that is new or changed against ``before``, the section of the version
    that was active, and one that is sent with ``request_tags``. The same entry sent
    back, as a save of something else does, is no save of it. One that was saved once
    stays so, also when it is removed and an older version brings it back.

    Call it on every route that saves settings, in the transaction of the save and
    before the version is checked. Not where an older version is put back.
    """
    from agentcc.models import AgentccHeldRequestTags

    if not _tags(budgets) and not _tags(before):
        return budgets
    stored, held = _tags(before), _held(org.pk)
    marks = set(held)
    kept: dict[str, Any] = {}
    saved: set[str] = set()
    for name, entry in _tags(budgets).items():
        if not isinstance(entry, Mapping):
            kept[name] = entry
            continue
        kept[name], asked = _parts(entry)
        was = stored.get(name)
        same = isinstance(was, Mapping) and _parts(was)[0] == kept[name]
        if asked or not same or name in marks:
            saved.add(name)
    removed = [name for name in held if name not in saved][-REMOVED_KEPT:]
    if (marked := [*removed, *sorted(saved)]) != held:
        AgentccHeldRequestTags.objects.update_or_create(
            organization=org, defaults={"tags": marked}
        )
    return {**budgets, "tags": kept} if kept else budgets


def with_request_tags(config: Any, budgets: Any) -> Any:
    """The ``budgets`` of ``config`` as they are sent to the gateway: with the mark on
    each that holds. A version that belongs to no organization yet has none."""
    tags = _tags(budgets)
    if not tags or not config.organization_id:
        return budgets
    held = set(_held(config.organization_id))
    if not held:
        return budgets
    marked = {
        name: {**entry, REQUEST_TAGS: True}
        if name in held and isinstance(entry, Mapping)
        else entry
        for name, entry in tags.items()
    }
    return {**budgets, "tags": marked}


def waiting_tag_budgets(org_id: Any, budgets: Any) -> list[str]:
    """The tag budgets that count every request with their tag, and would block or
    throttle by that only after a save. One that only warns has nothing to wait for."""
    from agentcc.services.config_push import _transform_budgets

    levels = _tags(_transform_budgets(budgets)) if _tags(budgets) else {}
    if not levels:
        return []
    held = set(_held(org_id))
    return sorted(
        name
        for name, entry in levels.items()
        if name not in held and isinstance(entry, Mapping) and not _only_warns(entry)
    )


def _only_warns(entry: Mapping[str, Any]) -> bool:
    """As the gateway reads it (BudgetLevelConfig.LevelAction)."""
    action = str(entry.get("action") or "").strip().lower()
    return entry.get("hard") is False if not action else action == "warn"


def without_request_tags(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The settings as a gateway of the release before takes them. None when they hold
    nothing that it does not know: the mark, and ``per_model_alone``. Both go at once,
    because it names only the first one."""
    budgets = payload.get("budgets")
    if not isinstance(budgets, Mapping):
        return None
    plain = {
        level: {name: _without_newer_names(entry) for name, entry in entries.items()}
        for level in _LEVELS
        if isinstance(entries := budgets.get(level), Mapping)
    }
    if all(plain[level] == budgets[level] for level in plain):
        return None
    return {**payload, "budgets": {**budgets, **plain}}


def _without_newer_names(entry: Any) -> Any:
    if not isinstance(entry, Mapping):
        return entry
    return {name: value for name, value in entry.items() if name not in _NEWER_NAMES}


def refuses_request_tags(error: Any) -> bool:
    """Whether a gateway refused the settings for one of the names that
    ``without_request_tags`` takes out."""
    return getattr(error, "status_code", None) == 400 and any(
        name in str(error) for name in _NEWER_NAMES
    )


def _older_gateway_key(org_id: Any) -> str:
    return f"agentcc:gateway_without_request_tags:{org_id}"


def remember_older_gateway(org_id: Any, older: bool) -> None:
    """Only the note beside a save depends on it, so a cache that is away is no error."""
    try:
        if older:
            cache.set(_older_gateway_key(org_id), True, _OLDER_GATEWAY_SECONDS)
        else:
            cache.delete(_older_gateway_key(org_id))
    except Exception as error:  # noqa: BLE001 - cache errors vary by backend
        logger.warning("older_gateway_not_noted", error_class=type(error).__name__)


def older_gateway_note(org_id: Any) -> dict[str, str]:
    """What a save says when the gateway took the settings without the mark."""
    try:
        older = cache.get(_older_gateway_key(org_id))
    except Exception:  # noqa: BLE001 - cache errors vary by backend
        older = None
    return {"gateway_warning": OLDER_GATEWAY} if older else {}


def gateway_budget_spend(
    org_id: Any, period: str, *, include_tags: bool = False
) -> tuple[Decimal | None, dict[str, dict[str, Any]]]:
    """What the gateway counted in ``period`` for the org budget and, optionally,
    each tag budget of the organization.

    Returns ``(org_spend, tag_extra)`` where ``org_spend`` is a ``Decimal`` when the
    gateway reports a known org spend for ``period`` (or ``None`` otherwise), and
    ``tag_extra`` holds ``tag_spend`` and ``tag_spend_since`` when ``include_tags``
    is true.
    """
    from agentcc.services.gateway_client import GatewayClientError, get_gateway_client

    spend: dict[str, float] = {}
    since: dict[str, str] = {}
    org_spend: Decimal | None = None
    try:
        answer = get_gateway_client().get_tag_budgets(org_id, timeout=READ_SECONDS)
    except (GatewayClientError, ValueError) as error:
        # An older gateway has no such answer, and one may be away.
        logger.info("tag_budget_spend_unknown", error_class=type(error).__name__)
        answer = None
    if isinstance(answer, Mapping):
        org_entry = answer.get("org")
        if isinstance(org_entry, Mapping) and org_entry.get("period") == period:
            raw_org = org_entry.get("spent_usd")
            if (
                isinstance(raw_org, int | float)
                and not isinstance(raw_org, bool)
                and math.isfinite(raw_org)
                and raw_org >= 0
            ):
                org_spend = Decimal(str(raw_org))
        if include_tags:
            tags = answer.get("tags")
            for name, one in (tags if isinstance(tags, Mapping) else {}).items():
                if not isinstance(one, Mapping) or one.get("period") != period:
                    continue
                spent = one.get("spent_usd")
                if (
                    isinstance(spent, int | float)
                    and not isinstance(spent, bool)
                    and math.isfinite(spent)
                ):
                    spend[str(name)] = float(spent)
                elif isinstance(one.get("counts_since"), str):
                    since[str(name)] = one["counts_since"]
    tag_extra: dict[str, dict[str, Any]] = (
        {"tag_spend": spend, "tag_spend_since": since} if include_tags else {}
    )
    return org_spend, tag_extra


def tag_budget_spend(org_id: Any, period: str) -> dict[str, dict[str, Any]]:
    """What the gateway counted in ``period`` for each tag budget of the organization.

    ``tag_spend`` holds the amounts. ``tag_spend_since`` says for a budget whose spend
    is not known since when the gateway counts it, where it can say that.
    """
    _, tag_extra = gateway_budget_spend(org_id, period, include_tags=True)
    return tag_extra
