"""Writes the chat cases of one or more worlds.

    python -m ee.agent_bench.chat.build --out <file> --seeds 1 [--anchor 2026-12-31]

A case holds the questions, the page and the checks. The world itself is not in it: the
runner makes it again from the seed and the anchor. The anchor is the day the world
ends. Some tools look at the last days only, so build and run in the same two weeks.

The sealed set is made with this program as well, with seeds that nobody publishes.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ee.agent_bench.chat.look import Look
from ee.agent_bench.chat.plan import TEMPLATES, UNSOLVABLE, Check, Plan, Template
from ee.agent_bench.chat.reading import Vocabulary, plain
from ee.agent_bench.chat.wording import of_plan
from ee.agent_bench.chat.world import World


def vocabulary(world: World) -> Vocabulary:
    """Every name in the customer's organization."""
    names: set[str] = set()
    for row in world.rows:
        for column in ("name", "agent_name", "title", "display_name"):
            value = getattr(row, column, None)
            if isinstance(value, str) and len(value) > 3:
                names.add(value)
    return Vocabulary(names)


def world_ids(world: World) -> set[str]:
    found = {str(row.pk).lower() for row in world.rows}
    found |= {
        row.cluster_id
        for row in world.rows
        if hasattr(row, "cluster_id") and isinstance(row.cluster_id, str)
    }
    for span in world.spans:
        found |= {span["id"], span["trace_id"]}
    return found | {str(s["trace_session_id"]) for s in world.sessions}


def load_templates() -> dict[str, Template]:
    """The modules register their templates when they are imported."""
    from ee.agent_bench.chat import tasks_act, tasks_read, tasks_talk

    assert tasks_act and tasks_read and tasks_talk
    return TEMPLATES


def _with_own(plan: Plan, world: World) -> list[list[Check]]:
    """The checks, each with the names that the conversation is about up to there."""
    words = vocabulary(world)
    own: set[str] = set()
    found = []
    for turn, checks in enumerate(plan.checks):
        own |= {m.value for m in words.mentions(plain(plan.asks[turn]))[0]}
        found.append([{**check, "own": sorted(own)} for check in checks])
        # The next question can be about the answer to this one.
        own |= {m.value for m in words.mentions(plain(plan.right[turn][0]))[0]}
    return found


def case_of(template: Template, plan: Plan, world: World) -> dict[str, Any]:
    truth: dict[str, Any] = {
        "type": "solved",
        "checks": _with_own(plan, world),
        "readers": [of_plan(plan, turn) for turn in range(len(plan.asks))],
    }
    if plan.change:
        truth["change"] = plan.change
    if plan.must_ask:
        truth["must_ask"] = True
    inputs: dict[str, Any] = {
        "template": template.name,
        "seed": world.seed,
        "anchor": world.anchor.isoformat(),
        "actor": plan.actor,
        "turns": [{"say": text, "page": plan.page} for text in plan.asks],
    }
    if plan.reply:
        inputs["reply"] = plan.reply
    case = {
        "id": f"chat-{template.name}-w{world.seed}",
        "kind": "chat",
        "stratum": template.stratum,
        "inputs": inputs,
        "truth": truth,
        "licence": "CC0-1.0",
        "group": f"chat-{template.name}",
        "source": {"name": "chat-world", "ref": str(world.seed), "revision": "1"},
    }
    if plan.decisive:
        case["note"] = {"decisive": list(plan.decisive)}
    written: dict[str, Any] = json.loads(json.dumps(case, default=str))
    return written


def plans_of(
    world: World, templates: dict[str, Template] | None = None
) -> dict[str, Plan]:
    """The world has to be in the database: the truth is read from there."""
    look = Look(world)
    try:
        return {
            name: t.make(look) for name, t in (templates or load_templates()).items()
        }
    finally:
        look.close()


def build(worlds: list[World], *, unsolvable: bool = False) -> list[dict[str, Any]]:
    templates = {**load_templates(), **(UNSOLVABLE if unsolvable else {})}
    return [
        case_of(templates[name], plan, world)
        for world in worlds
        for name, plan in plans_of(world, templates).items()
    ]


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seeds", type=int, nargs="+", required=True)
    parser.add_argument(
        "--anchor", type=date.fromisoformat, default=datetime.now(UTC).date()
    )
    parser.add_argument(
        "--unsolvable",
        action="store_true",
        help="also the questions that today's tools cannot answer",
    )
    options = parser.parse_args(arguments)

    from ee.agent_bench.cases import check_case
    from ee.agent_bench.chat import database
    from ee.agent_bench.chat.run import start_django

    start_django()
    with database.licensed():
        database.prepare()
        store = database.Worlds()
        cases = build(
            [store.get(seed, options.anchor) for seed in options.seeds],
            unsolvable=options.unsolvable,
        )
    for case in cases:
        check_case(case)
    options.out.parent.mkdir(parents=True, exist_ok=True)
    with options.out.open("w", encoding="utf-8") as out:
        for case in cases:
            out.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(  # noqa: T201 - a command line tool
        f"{len(cases)} cases in {options.out}: {dict(Counter(c['stratum'] for c in cases))}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
