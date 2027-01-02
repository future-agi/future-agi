"""The second look of a judge, read from the requests of its run.

It sends what the answer before it has sent and one note more, and the verdict comes back
in the same form (section 8.9 of the design). So nothing but that note sets it apart. The
product owns its words, and it is known by them.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from ee.agent_bench.recorder import Call, cost_usd, full_price_usd
from ee.agent_bench.scripted import text_of


def is_second_look(case: dict[str, Any], request: dict[str, Any]) -> bool:
    from ee.evals.llm.agent_evaluator.prompts_v2 import judge_notes

    inputs = case["inputs"]
    note = judge_notes(
        inputs["output_type"],
        inputs.get("choices"),
        bool(inputs.get("multi_choice")),
    )["check"]
    last = (request.get("messages") or [{}])[-1]
    return last.get("role") == "user" and note in text_of(last)


def read_course(
    case: dict[str, Any], calls: Sequence[Call], verdict_of: Callable[[str], Any]
) -> tuple[int, dict[str, Any] | None]:
    """Repairs and the second look, read from the requests alone, so that it works the
    same for all arms. A call that follows a verdict and is no second look asks for a
    better verdict: the legacy recovery, or the repair of v2.

    The second look: ``before`` the first verdict, ``said`` its own one, None when it gave
    none. ``asked_for_more``: it called tools instead. ``refuted``: the run went on after
    it, which it does only when the second look did not say the same again. And the price
    of it and of all that followed.
    """
    made = [call for call in calls if call.error is None]
    repairs = 0
    look: dict[str, Any] | None = None
    looked: Call | None = None
    last_answer: Any = None
    for before, call in zip([None, *made], made, strict=False):
        if is_second_look(case, call.request):
            asked = bool(call.tool_calls)
            after = [one for one in made if one.number >= call.number]
            look = {
                "before": last_answer,
                "said": None if asked or not call.text else verdict_of(call.text),
                "asked_for_more": asked,
                "refuted": len(after) > 1,
                "full_price_usd": round(
                    sum(full_price_usd(one.usage) for one in after), 6
                ),
                "cost_usd": round(sum(cost_usd(one.usage) for one in after), 6),
            }
            looked = call
            continue
        if before is not None and before is not looked and not before.tool_calls:
            repairs += 1
        if call.text and not call.tool_calls:
            last_answer = verdict_of(call.text)
    return repairs, look
