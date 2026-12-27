"""Which of an organization's alternative budgets is enforced.

Set Budget stores two organization-wide entries, Organization (``org_limit``)
and Hard limit (``hard_limit``), and only one of them applies: the one saved
last. The save marks it, and the gateway push and the web app both read that
mark (budgetLevels.js ``orgEntryInForce``).

Entries stored before saves were marked carry none. For them Organization stays
in force, as it always was, so an upgrade never starts to block on a limit that
was not enforced before; saving either budget again puts it in force.

The mark is inside the entry, not beside it: older versions send the gateway
only an entry's limit, period and action, so they still read a marked one.
"""

from typing import Any

ORG_BUDGET_LEVELS = ("org_limit", "hard_limit")
IN_FORCE = "in_force"

# Every place an organization-wide budget can be stored.
_ORG_BUDGET_KEYS = (*ORG_BUDGET_LEVELS, "organization", "org")


def _is_budget(value: Any) -> bool:
    # A true or false hard_limit is Org config's switch, not a budget.
    return isinstance(value, (dict, int, float)) and not isinstance(value, bool)


def marked_org_budget(budgets: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The level and entry a save marked as the one in force, or None."""
    for level in ORG_BUDGET_LEVELS:
        entry = budgets.get(level)
        if (
            isinstance(entry, dict)
            and entry.get(IN_FORCE) is True
            and entry.get("limit") is not None
        ):
            return level, entry
    return None


def mark_org_budget_in_force(budgets: dict[str, Any], level: str) -> dict[str, Any]:
    """``budgets`` with ``level``, just saved, in force over the others.

    Nothing is marked while it is the only organization-wide budget.
    """
    entry = budgets.get(level)
    if level not in ORG_BUDGET_LEVELS or not isinstance(entry, dict):
        return budgets
    others = [
        key for key in _ORG_BUDGET_KEYS if key != level and _is_budget(budgets.get(key))
    ]
    if not others:
        return budgets
    marked = {**budgets, level: {**entry, IN_FORCE: True}}
    for key in others:
        if isinstance(marked[key], dict):
            marked[key] = {
                name: value for name, value in marked[key].items() if name != IN_FORCE
            }
    return marked
