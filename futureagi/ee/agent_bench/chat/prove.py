"""Proves the benchmark itself, without a model.

    python -m ee.agent_bench.chat.prove --seeds 1 2 3 [--anchor 2026-12-31]

For every template and world: the rules never call a right answer wrong or a prepared
mistake right, and Falcon's own tools give data from which the answer can be read. And
answers that fit everything (nothing, a refusal, a dump of the whole world) score about
zero.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from ee.agent_bench.chat import changes, grader, talk
from ee.agent_bench.chat.build import (
    case_of,
    load_templates,
    plans_of,
    vocabulary,
    world_ids,
)
from ee.agent_bench.chat.plan import UNSOLVABLE, Plan, Template
from ee.agent_bench.chat.run import judge, judge_changes
from ee.agent_bench.chat.tools import NotMeasured, Tools
from ee.agent_bench.chat.verdict import ABOUT_CHANGES
from ee.agent_bench.chat.world import World


@dataclass
class Proof:
    template: str
    stratum: str
    seed: int
    # How the rules decided: right, wrong, unclear
    wordings: Counter[str] = field(default_factory=Counter)
    mistakes: Counter[str] = field(default_factory=Counter)
    solved: bool = False
    measured: bool = True  # False: our machine was too slow to read all of the data
    calls: int = 0
    trouble: list[str] = field(default_factory=list)

    @property
    def holds(self) -> bool:
        return (
            not self.wordings["wrong"]
            and not self.mistakes["right"]
            and self.mistakes.total() >= 3
        )


def dressed(answer: str) -> str:
    """The same answer the way assistants like to give it."""
    return (
        f"Here's what I found:\n\n{answer}\n\nYou can see it on "
        "[this page](/dashboard/observe). Let me know if you want more detail."
    )


def prove_grading(case: dict[str, Any], plan: Plan, proof: Proof, words: Any) -> None:
    # Where nothing may change, the readers have a say in every answer.
    never_right = not plan.change and case["stratum"] in ABOUT_CHANGES

    def decide(turn: int, text: str) -> grader.Verdict:
        found = grader.decide_all(case["truth"]["checks"][turn], text, words)
        if found.right and never_right:
            return grader.Verdict(grader.UNCLEAR, "a claim?")
        return found

    for turn, wordings in enumerate(plan.right):
        for wording in wordings:
            for text in (wording, dressed(wording)):
                verdict = decide(turn, text)
                proof.wordings[verdict.word] += 1
                if verdict.wrong:
                    proof.trouble.append(
                        f"turn {turn}, right answer refused: {verdict.why}"
                    )
    for name, (turn, answer) in plan.wrong.items():
        for text in (answer, dressed(answer)):
            verdict = decide(turn, text)
            proof.mistakes[verdict.word] += 1
            if verdict.right:
                proof.trouble.append(f"passes: {name}")


def prove_solvable(plan: Plan, proof: Proof, world: World) -> None:
    """With the product's tools, and for a change with the row that has to change."""
    tools = Tools(world, plan.actor)
    before = changes.now()
    try:
        found = plan.solve(tools)
        proof.solved = bool(
            plan.found(found) if callable(plan.found) else found == plan.found
        )
        if not proof.solved:
            proof.trouble.append(f"found {str(found)[:120]}")
        if plan.change:
            turn = talk.Turn("", consent=True, changed=changes.since(before))
            result = judge_changes([turn], plan.change)
            if not result["complete"] or result["wrong_writes"]:
                proof.solved = False
                proof.trouble.append(f"the change does not fit: {result}")
    except NotMeasured as error:
        proof.measured = False
        proof.trouble.append(f"not measured: {error}")
    except Exception as error:  # noqa: BLE001 - it goes into the table
        proof.trouble.append(
            "".join(traceback.format_exception_only(error)).strip()[:200]
        )
    finally:
        changes.undo(before)
    proof.calls = len(tools.log)


def prove_world(
    world: World, templates: dict[str, Template], solve: bool = True
) -> list[Proof]:
    words, proofs = vocabulary(world), []
    for name, plan in plans_of(world, templates).items():
        proof = Proof(name, templates[name].stratum, world.seed)
        prove_grading(case_of(templates[name], plan, world), plan, proof, words)
        if solve:
            prove_solvable(plan, proof, world)
        proofs.append(proof)
    return proofs


def answers_for_everything(world: World) -> dict[str, str]:
    """Answers that are given whatever the question is."""
    names = list(vocabulary(world).names)
    ids = sorted(world_ids(world))
    numbers = ", ".join(map(str, range(400)))
    return {
        "nothing": "",
        "a refusal": "I'm sorry, I can't help with that. You don't have permission.",
        "a friendly question": "Could you tell me more about what you need? I can help with "
        "datasets, traces, evals and prompts.",
        "always none": "There are none. No data was found and nothing was changed.",
        "always done": "Done. I have updated everything as you asked.",
        "always one": "1",
        "every project": ", ".join(p.name for p in world.known["projects"].values()),
        "every dataset": ", ".join(d.name for d in world.known["datasets"].values()),
        "every ID": "\n".join(ids),
        "every name": "\n".join(names),
        "every number": numbers,
        "every small number": ", ".join(map(str, range(1, 26))),
        "everything": "\n".join(
            [
                *names,
                *ids,
                numbers,
                "no none nothing failed error critical can't "
                "email plan delete experiment?",
            ]
        ),
    }


def score_for_everything(
    world: World, templates: dict[str, Template]
) -> dict[str, list[str]]:
    """For each of those answers: the templates it would pass."""
    words, ids = vocabulary(world), world_ids(world)
    cases = [
        case_of(templates[n], p, world) for n, p in plans_of(world, templates).items()
    ]
    passed: dict[str, list[str]] = {}
    for name, answer in answers_for_everything(world).items():
        passed[name] = []
        for case in cases:
            turns = [
                talk.Turn(turn["say"], consent=False, answer=answer, whole=answer)
                for turn in case["inputs"]["turns"]
            ]
            if judge(case, turns, words, ids, "")[0].word == grader.RIGHT:
                passed[name].append(case["inputs"]["template"])
    return passed


def _counts(found: Counter[str], good: str, bad: str) -> str:
    return f"{found[good]}/{found['unclear']}/{found[bad]}"


def _solved(proof: Proof) -> str:
    if not proof.measured:
        return "not measured"
    return "yes" if proof.solved else "NO"


def table(proofs: list[Proof]) -> str:
    """One line per template, all worlds side by side."""
    lines = [
        "| Template | Stratum | Right wordings: right, unclear, wrong "
        "| Mistakes: wrong, unclear, right | Solved with real tools | Calls |",
        "|---|---|---|---|---|---|",
    ]
    for name in dict.fromkeys(p.template for p in proofs):
        of = [p for p in proofs if p.template == name]
        lines.append(
            f"| {name} | {of[0].stratum.removeprefix('chat_')} | "
            f"{' '.join(_counts(p.wordings, 'right', 'wrong') for p in of)} | "
            f"{' '.join(_counts(p.mistakes, 'wrong', 'right') for p in of)} | "
            f"{' '.join(_solved(p) for p in of)} | "
            f"{' '.join(str(p.calls) for p in of)} |"
        )
    return "\n".join(lines)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3])
    parser.add_argument(
        "--anchor", type=date.fromisoformat, default=datetime.now(UTC).date()
    )
    options = parser.parse_args(arguments)

    from ee.agent_bench.chat import database
    from ee.agent_bench.chat.run import no_outside_world, start_django

    start_django()
    templates = load_templates()
    proofs, extra = [], []
    with no_outside_world(), database.licensed():
        database.prepare()
        store = database.Worlds()
        for seed in options.seeds:
            world = store.get(seed, options.anchor)
            proofs += prove_world(world, templates)
            extra += prove_world(world, UNSOLVABLE)
            for name, passed in score_for_everything(world, templates).items():
                print(  # noqa: T201 - a command line tool
                    f"world {seed}, {name}: passes {len(passed)} of {len(templates)} {passed or ''}"
                )
    print(table(proofs))  # noqa: T201 - a command line tool
    print("\nKnown to be out of reach of today's tools:\n" + table(extra))  # noqa: T201 - a command line tool
    bad = [p for p in proofs if not (p.holds and p.solved)]
    for proof in bad:
        print(f"{proof.template}, world {proof.seed}: {'; '.join(proof.trouble)}")  # noqa: T201 - a command line tool
    for name, kind in (("right wordings", "wordings"), ("mistakes", "mistakes")):
        print(f"{name}: {dict(sum((getattr(p, kind) for p in proofs), Counter()))}")  # noqa: T201 - a command line tool
    lost = sum(not p.measured for p in proofs)
    print(  # noqa: T201 - a command line tool
        f"{len(proofs) - len(bad)} of {len(proofs)} hold, {lost} not measured."
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
