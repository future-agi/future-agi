"""Which of an organization's alternative budgets is enforced.

Set Budget stores two organization-wide entries, Organization (``org_limit``)
and Hard limit (``hard_limit``), and only one of them applies: the one saved
last. The save marks it, and the gateway push and the web app both read that
mark (budgetLevels.js ``orgEntryInForce``).

Entries stored before saves were marked carry none. For them Organization stays
in force, as it always was, so an upgrade never starts to block on a limit that
was not enforced before; saving either budget again puts it in force.

Settings can be saved without Set Budget, too (update-config, Org config).
``settle_org_budget`` decides for every route, in this one place:

- Set Budget puts the budget it saves in force, also with the values it had.
- The marked budget stays in force while a save leaves the others as they are,
  also when the save changes the marked one itself or takes another one away.
- A save that names or changes another organization budget takes the mark off.
  Nothing marked means the order that always was: Organization over Hard limit.

The mark is inside the entry, not beside it: older versions send the gateway
only an entry's limit, period and action, so they still read a marked one.
"""

from typing import Any

ORG_BUDGET_LEVELS = ("org_limit", "hard_limit")
IN_FORCE = "in_force"

# Every place an organization-wide budget can be stored.
_ORG_BUDGET_KEYS = (*ORG_BUDGET_LEVELS, "organization", "org", "orgLimit", "hardLimit")
_ACTION_KEYS = ("action", "action_mode", "actionMode", "on_exceed", "onExceed", "hard")


def _is_budget(value: Any) -> bool:
    # A true or false hard_limit is Org config's switch, not a budget.
    return isinstance(value, (dict, int, float)) and not isinstance(value, bool)


def _has_limit(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("limit") is not None


def _unmarked(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    return {name: value for name, value in entry.items() if name != IN_FORCE}


def _others(budgets: dict[str, Any], level: str) -> list[str]:
    return [
        key for key in _ORG_BUDGET_KEYS if key != level and _is_budget(budgets.get(key))
    ]


def marked_org_budget(budgets: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The level and entry a save marked as the one in force, or None."""
    for level in ORG_BUDGET_LEVELS:
        entry = budgets.get(level)
        if not isinstance(entry, dict) or not _has_limit(entry):
            continue
        if entry.get(IN_FORCE) is True:
            return level, entry
    return None


def _level_in_force(
    budgets: dict[str, Any],
    before: dict[str, Any],
    set_level: str | None,
    sent: dict[str, Any] | None,
) -> str | None:
    """The level to mark after a save, or None for the order that always was."""
    if set_level in _ORG_BUDGET_KEYS:
        # Alone it needs no mark.
        markable = set_level in ORG_BUDGET_LEVELS and _has_limit(budgets.get(set_level))
        return set_level if markable and _others(budgets, set_level) else None
    marked = marked_org_budget(before)
    if marked is None:
        # A version that comes from elsewhere as a whole keeps the mark it has.
        own = marked_org_budget(budgets) if sent is None else None
        return own[0] if own else None
    level = marked[0]
    if not _has_limit(budgets.get(level)):
        return None
    others = _others(budgets, level)
    if sent is not None and level not in sent:
        return None if any(key in sent for key in others) else level
    changed = any(
        _unmarked(budgets[key]) != _unmarked(before.get(key)) for key in others
    )
    return None if changed else level


def settle_org_budget(
    budgets: Any,
    before: Any,
    *,
    set_level: str | None = None,
    sent: Any = None,
) -> Any:
    """``budgets`` as a save stores them, with the mark on the one in force.

    ``before`` is the section of the version that was active. ``set_level`` is
    the level that Set Budget saves, and ``sent`` the part of the section that a
    patch names; a save of the whole section has neither. Call it on every route
    that saves settings, not where an older version is put back: that one keeps
    the mark it had.
    """
    if not isinstance(budgets, dict):
        return budgets
    before = before if isinstance(before, dict) else {}
    sent = sent if isinstance(sent, dict) else None
    level = _level_in_force(budgets, before, set_level, sent)
    settled = {
        key: _unmarked(value) if key in ORG_BUDGET_LEVELS else value
        for key, value in budgets.items()
    }
    hard = settled.get("hard_limit")
    if level is not None:
        settled[level] = {**settled[level], IN_FORCE: True}
        return settled
    was_marked = marked_org_budget(before)
    if (
        set_level != "hard_limit"
        and was_marked is not None
        and was_marked[0] == "hard_limit"
        and isinstance(hard, dict)
        and not any(key in hard for key in _ACTION_KEYS)
    ):
        # A marked Hard limit without an action blocks. Unmarked it has to say so.
        settled["hard_limit"] = {**hard, "action": "block"}
    return settled
