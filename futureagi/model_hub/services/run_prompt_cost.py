"""The cost of a run prompt's past cells, each priced when it was last run."""

from datetime import datetime, timedelta

from django.db.models import Q, QuerySet, Sum

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt.model_pricing import price_changes


def run_prompt_cells_cost(
    cells: QuerySet, model_name: str, *, totals: dict[str, int] | None = None
) -> float:
    """The cost of ``cells``' prompt and completion tokens at ``model_name``'s
    rates, each cell priced at the rates in force at its ``updated_at``.

    A run stamps ``updated_at`` when it saves a cell's tokens, a first run and
    a re-run alike, so a cell keeps the price of its last run when the price
    later changes. The limit: the price follows the cell's last save, not the
    moment its call started, so a call that starts before a price change and is
    saved after it takes the new price.

    One query, with one pair of sums for each stretch between the model's price
    changes (a stretch starts at a change, inclusive). A model with no
    scheduled price is one stretch, priced as before.

    ``totals``: the cells' prompt and completion token sums, when the caller
    has them. A model with no scheduled price is then priced from them with
    no query.
    """
    changes = price_changes(model_name)
    if not changes and totals is not None:
        result = calculate_total_cost(model_name, dict(totals))
        return (result or {}).get("total_cost") or 0
    starts = [None, *changes]
    aggregates: dict[str, Sum] = {}
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else None
        stretch: dict[str, datetime] = {}
        if start is not None:
            stretch["updated_at__gte"] = start
        if end is not None:
            stretch["updated_at__lt"] = end
        within = Q(**stretch) if stretch else None
        aggregates[f"prompt_{index}"] = Sum("prompt_tokens", default=0, filter=within)
        aggregates[f"completion_{index}"] = Sum(
            "completion_tokens", default=0, filter=within
        )
    totals = cells.aggregate(**aggregates)

    cost = 0.0
    for index, start in enumerate(starts):
        tokens = {
            "prompt_tokens": totals[f"prompt_{index}"] or 0,
            "completion_tokens": totals[f"completion_{index}"] or 0,
        }
        if not changes:
            at = None
        elif not any(tokens.values()):
            continue
        elif start is None:
            # Before the first row: an instant inside the stretch.
            at = changes[0] - timedelta(microseconds=1)
        else:
            at = start
        result = calculate_total_cost(model_name, tokens, at=at)
        cost += (result or {}).get("total_cost") or 0
    return cost
