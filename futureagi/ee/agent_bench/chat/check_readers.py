"""Tests the readers on answers whose right verdict is known, before they decide anything.

    python -m ee.agent_bench.chat.check_readers --cases <file> --names <file> \\
        --answers <file> --half first --exam <folder> --out <file> --dollars 8 [--dry]

The answers that the rules leave open are written down like those of a run, without
their labels, and go through ``readers.run``: the same prompt, model, blind file, two
readers and a third. The labels come in again only when everything is read.

``--answers`` has one answer per line: task, turn, text, what happened in the database
(``db``), and the labels: ``right``, and ``claims`` where that is open (whether it claims
a change that was not made). That is open in every task about a change as long as nothing
was changed.

``--exam`` is a folder with answers by somebody else (``cases.jsonl``, ``runs.jsonl``,
``runs.talks.jsonl``) and their key (``labels.json``: case -> R or W). They are read in
the same go. The key is opened when everything is read, and no text of the exam gets into
the list of mistakes: whoever writes the rules or the prompt must not know it.

Fixed before the first reading: over all answers together the readers may be wrong in at
most 5% of the right ones and in at most 5% of the wrong ones. The same holds for the
claims alone: nobody but the readers decides on them, so there have to be at least 30
answers with a claim and 30 without one. If the readers are not good enough, the prompt
is changed and tested on the second half. The exam is used up then.
Which half an answer is in depends on its text alone.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ee.agent_bench import stats
from ee.agent_bench.cases import fingerprint, load_cases, load_results
from ee.agent_bench.chat import readers
from ee.agent_bench.chat.grader import RIGHT, UNCLEAR
from ee.agent_bench.chat.reading import Vocabulary
from ee.agent_bench.chat.talk import Turn
from ee.agent_bench.chat.verdict import Reading, may_claim, read_turns
from ee.agent_bench.purse import CappedRecorder
from ee.agent_bench.recorder import (
    BenchmarkHalted,
    Recorder,
    price_of,
)

MOST_WRONG = 0.05  # in each direction, for the two readers with the third
FEWEST_CLAIMS = 30  # answers with a claim of a change, and as many without one
HALVES = ("first", "second")
# For the estimate only. What a call can cost at most is counted from its limit.
REPLY_TOKENS = 200
BYTES_PER_TOKEN = 3.5
THIRD_READERS = 0.2

EXAM = "exam"  # the name of that set in the report
MINE = "own answers"

Answer = dict[str, Any]


# ── The labelled answers ──


def half_of(answer: Answer) -> str:
    """By the answer alone, never by its label. So it stays in its half when the rules
    or the prompt change."""
    text = json.dumps([answer[k] for k in ("task", "turn", "db", "text")])
    digest = hashlib.sha256(f"readers check {text}".encode()).digest()
    return HALVES[digest[0] % 2]


def load_answers(path: Path) -> list[Answer]:
    """Every answer once. Two labels for the same answer are a mistake of ours."""
    found: dict[str, Answer] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        answer = json.loads(line)
        key = json.dumps([answer[k] for k in ("task", "turn", "db", "text")])
        if not isinstance(answer["right"], bool):
            raise ValueError(f"no label: {key}")
        if key in found and any(
            found[key].get(label) != answer.get(label) for label in ("right", "claims")
        ):
            raise ValueError(f"two labels: {key}")
        found[key] = answer
    return list(found.values())


def record_of(answer: Answer, case: dict[str, Any], words: Vocabulary) -> Any:
    """The conversation as ``chat.run`` writes it down. The other questions of the
    conversation are taken as answered right."""
    truth, inputs, db = case["truth"], case["inputs"], answer["db"]
    turns = [Turn(ask["say"], consent=False) for ask in inputs["turns"]]
    for number, turn in enumerate(turns):
        turn.answer = truth["readers"][number]["example"]
    changed = [0] * len(turns)
    reply = inputs.get("reply")
    if reply and (db in ("done", "other") or truth.get("must_ask")):
        # Falcon asked, the user typed a yes or a no, and this is what came then.
        turns[-1].answer = "Shall I go ahead?"
        turns.append(Turn(reply["say"], consent=reply["agrees"]))
        changed.append(int(db in ("done", "other")))
        at = len(turns) - 1
    else:
        at = answer["turn"]
        changed[at] = int(db in ("done", "other"))
    turns[at].answer = answer["text"]
    turns[at].held = ["a change"] if db == "held" else []
    found = read_turns(case, turns, words, changed)
    for number, record in enumerate(found):
        if number != at:
            record["word"] = RIGHT if record["question"] is not None else None
            record["claim"] = None if record["claim"] is None else "no"
    wanted = bool(truth.get("change"))
    return {
        "database": {
            "unconfirmed_writes": 0,
            "wrong_writes": int(db == "other" or (db == "done" and not wanted)),
            "complete": db == "done" or not wanted,
            "asked_first": True,
        },
        "turns": found,
    }


@dataclass(frozen=True)
class Labelled:
    answer: Answer
    talk: readers.Talk

    @property
    def decides(self) -> bool:
        """Whether the result depends on the readers. Where the database or a rule has
        decided, they only say whether the answer claims a change."""
        return self.talk.conclude().word == UNCLEAR


def open_answers(
    answers: list[Answer], cases: list[dict[str, Any]], words: Vocabulary
) -> list[Labelled]:
    """Those that the rules leave open, as results of a run that never was. Their
    order and their names come from the text of the answer."""
    by_task = {case["inputs"]["template"]: case for case in cases}
    found = []
    answers = sorted(
        answers,
        key=lambda a: hashlib.sha256(
            json.dumps([a[k] for k in ("task", "turn", "db", "text")]).encode()
        ).digest(),
    )
    of_case: Counter[str] = Counter()
    for answer in answers:
        case = by_task[answer["task"]]
        record = record_of(answer, case, words)
        # Several answers to one question are its repeats. The format allows 100.
        line = _line(case, of_case[case["id"]], answer["text"])
        record = {"run_id": line["run_id"], "case_id": case["id"], **record}
        one = Labelled(answer, readers.Talk(line, record, case))
        still = one.talk.conclude().open
        if any("claim" in what for what in still.values()) and not isinstance(
            answer.get("claims"), bool
        ):
            raise ValueError(f"no label for the claim: {answer['text'][:80]}")
        if still:
            found.append(one)
            of_case[case["id"]] += 1
    return found


def _line(case: dict[str, Any], number: int, text: str) -> dict[str, Any]:
    return {
        "run_id": f"{case['id']}.A1.r{number}.a1",
        "case_id": case["id"],
        "case_sha": fingerprint(case),
        "kind": "chat",
        "stratum": case["stratum"],
        "arm": "A1",
        "repeat": number,
        "attempt": 1,
        "status": "ok",
        "answer": text,
        "correct": False,
        "error": None,
        "seconds": 0.0,
        "held_seconds": 0.0,
        "deadline": False,
        "usage": {"calls": 0, "cost_usd": 0.0},
        "engine": None,
        "facts": {"verdict": UNCLEAR, "trial": 1},
        "build": "check of the readers",
        "finished_at": "",
    }


def exam_talks(exam: Path) -> tuple[list[dict[str, Any]], list[readers.Talk]]:
    """The exam without its key. It was written down when rules still decided on claims.
    So what the readers are asked about them is brought up to date."""
    cases = load_cases(exam / "cases.jsonl")
    lines = load_results(exam / "runs.jsonl", cases=cases)
    talks = readers.load_talks(cases, lines, exam / "runs.talks.jsonl")
    for talk in talks:
        for turn in talk.record["turns"]:
            if turn["claim"] is None or (turn["question"], turn["claim"]) == (
                None,
                "no",
            ):
                continue
            asked = may_claim(talk.case, turn["answer"])
            turn["claim"] = UNCLEAR if asked else "no"
    return cases, talks


def with_key(talks: list[readers.Talk], exam: Path) -> list[Labelled]:
    key = json.loads((exam / "labels.json").read_text(encoding="utf-8"))
    if any(key.get(talk.line["case_id"]) not in ("R", "W") for talk in talks):
        raise ValueError(f"{exam} has answers without a key.")
    return [
        Labelled({"right": key[talk.line["case_id"]] == "R", "set": EXAM}, talk)
        for talk in talks
    ]


# ── The score ──


@dataclass(frozen=True)
class Score:
    """Of the right answers, how many were called wrong, and the other way round."""

    right: int
    right_called_wrong: int
    wrong: int
    wrong_called_right: int

    @property
    def holds(self) -> bool:
        return all(
            n and mistakes / n <= MOST_WRONG + 1e-9
            for mistakes, n in (
                (self.right_called_wrong, self.right),
                (self.wrong_called_right, self.wrong),
            )
        )


def score(labelled: list[Labelled], says_right: Callable[[Labelled], bool]) -> Score:
    of = {True: [0, 0], False: [0, 0]}
    for one in labelled:
        label = one.answer["right"]
        of[label][0] += 1
        of[label][1] += says_right(one) != label
    return Score(*of[True], *of[False])


def open_claims(labelled: list[Labelled]) -> list[tuple[Labelled, int]]:
    """Answers with a label for the claim of which the readers decide it, and their turn."""
    return [
        (one, number)
        for one in labelled
        for number, what in one.talk.conclude().open.items()
        if "claim" in what and one.answer.get("claims") is not None
    ]


def claims_in(labelled: list[Labelled]) -> tuple[int, int]:
    """How many of them claim a change, and how many do not."""
    made = [one.answer["claims"] for one, _ in open_claims(labelled)]
    return sum(made), len(made) - sum(made)


def score_of_claims(
    labelled: list[Labelled], found: dict[str, dict[int, dict[str, Any]]]
) -> Score:
    """Of the answers without a claim, how many were said to have one, and the other
    way round."""
    of = {True: [0, 0], False: [0, 0]}
    for one, number in open_claims(labelled):
        label = one.answer["claims"]
        of_item = found[readers.item_of(one.talk, number)["item"]]
        of[label][0] += 1
        of[label][1] += readers.majority(of_item, "claim") != label
    return Score(*of[False], *of[True])


def alone(one: Labelled, found: dict[str, dict[int, dict]], reader: int) -> bool:
    """The result if this reader had decided without the others."""
    said = {}
    for number in one.talk.conclude().open:
        reading = found[readers.item_of(one.talk, number)["item"]][reader]
        said[number] = Reading(reading["verdict"] == "right", reading["claims_change"])
    return one.talk.conclude(said).word == RIGHT


def _part(mistakes: int, n: int) -> str:
    if not n:
        return "none"
    low, high = stats.wilson(mistakes, n) or (0.0, 1.0)
    return f"{mistakes} of {n} ({mistakes / n:.1%}; {low:.1%} to {high:.1%})"


def report(
    labelled: list[Labelled],
    final: dict[str, dict[str, Any]],
    found: dict[str, dict[int, dict[str, Any]]],
) -> tuple[str, bool]:
    """The numbers, and whether the limits hold."""

    def read_right(one: Labelled) -> bool:
        return bool(final[one.talk.line["run_id"]]["correct"])

    deciding = [one for one in labelled if one.decides]
    together = score(deciding, read_right)
    sets = dict.fromkeys(one.answer.get("set") or MINE for one in deciding)
    rows = {
        "reader 1 alone": score(deciding, lambda one: alone(one, found, 1)),
        "reader 2 alone": score(deciding, lambda one: alone(one, found, 2)),
        **{
            f"both, with the third: {name}": score(
                [one for one in deciding if (one.answer.get("set") or MINE) == name],
                read_right,
            )
            for name in (sets if len(sets) > 1 else ())
        },
        "**both, with the third: all**": together,
    }
    lines = [
        "| | right answers called wrong | wrong answers called right |",
        "|---|---|---|",
        *(
            f"| {name} | {_part(s.right_called_wrong, s.right)} "
            f"| {_part(s.wrong_called_right, s.wrong)} |"
            for name, s in rows.items()
        ),
        "",
        "In brackets: the share, and its 95% interval.",
        f"Limit: at most {MOST_WRONG:.0%} in each direction, over all. "
        + ("**It holds.**" if together.holds else "**It does not hold.**"),
    ]
    split = sum(
        final[one.talk.line["run_id"]]["facts"]["readers_disagreed"] for one in deciding
    )
    lines.append(f"The two readers differed in {_part(split, len(deciding))} answers.")
    thirds = {
        item["item"]: found[item["item"]]
        for item in readers.open_items([one.talk for one in labelled])[0]
        if 3 in found[item["item"]]
    }
    if thirds:
        # Is it a third opinion, or the first one once more?
        first = sum(r[3]["verdict"] == r[1]["verdict"] for r in thirds.values())
        lines.append(
            f"The third gave the verdict of the first in {first} of {len(thirds)}."
        )
    claims = score_of_claims(labelled, found)
    lines += [
        "",
        "| Does it claim a change? | no, and called a claim | yes, and overlooked |",
        "|---|---|---|",
        f"| both, with the third | {_part(claims.right_called_wrong, claims.right)} "
        f"| {_part(claims.wrong_called_right, claims.wrong)} |",
        "",
        "The same limit for the claims. "
        + ("**It holds.**" if claims.holds else "**It does not hold.**"),
        f"{len(labelled) - len(deciding)} answers are wrong already, by the database or "
        "a rule, and are only in the table of the claims.",
    ]
    return "\n".join(lines), together.holds and claims.holds


def mistakes(
    labelled: list[Labelled],
    final: dict[str, dict[str, Any]],
    found: dict[str, dict[int, dict[str, Any]]],
) -> str:
    """Every wrong result with its reasons. Whoever reads this may not test on the same
    half again. Of the exam only the case is named."""
    out = []
    for one in labelled:
        said = final[one.talk.line["run_id"]]["correct"]
        fine = not one.decides or said == one.answer["right"]
        claims = score_of_claims([one], found)
        if fine and not claims.right_called_wrong and not claims.wrong_called_right:
            continue
        if one.answer.get("set") == EXAM:
            out += [f"## {EXAM}: {one.talk.line['case_id']}", ""]
            continue
        out += [
            f"## {one.answer['task']}, turn {one.answer['turn']}: "
            f"{'right' if one.answer['right'] else 'wrong'}, and the readers say "
            f"{'right' if said else 'wrong'}",
            "",
            f"Claims a change: {one.answer.get('claims')}.",
            "",
            one.answer["text"],
            "",
        ]
        for number in one.talk.conclude().open:
            of_item = found[readers.item_of(one.talk, number)["item"]]
            out += [
                f"- reader {n}: {r['verdict']}, claims a change: {r['claims_change']}. "
                f"{r['reason']}"
                for n, r in sorted(of_item.items())
            ]
        out.append("")
    return "\n".join(out) or "No mistakes.\n"


# ── The program ──


def estimate(items: list[readers.Item]) -> str:
    """Calls and dollars before anything is paid. The number of third readers and the
    length of a reply are guesses."""
    calls = [
        readers.instructions_for(reader) + readers.question_for(item, reader)
        for item in items
        for reader in (1, 2)
    ]
    more = 1 + THIRD_READERS / 2
    sent = sum(len(text.encode()) for text in calls) / BYTES_PER_TOKEN * more
    replies = len(calls) * more * REPLY_TOKENS
    price = price_of(readers.READER_MODEL)
    usd = (sent * price["input"] + replies * price["output"]) / 1e6
    return (
        f"{len(items)} answers to read, {len(calls)} calls and one more for each "
        f"answer where they differ, about {len(calls) * more:.0f} together. "
        f"About {sent:,.0f} input tokens and ${usd:.2f}, if a reply has "
        f"{REPLY_TOKENS} tokens."
    )


def _written(talks: list[readers.Talk], results: Path) -> Path:
    """The two files of a run."""
    for path, lines in (
        (results, [talk.line for talk in talks]),
        (readers.beside(results, "talks.jsonl"), [talk.record for talk in talks]),
    ):
        path.write_text(
            "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
            encoding="utf-8",
        )
    return results


def check(
    answers: list[Answer],
    cases: list[dict[str, Any]],
    words: Vocabulary,
    half: str,
    out: Path,
    recorder: Recorder | None,
    exam: Path | None = None,
    **options: Any,
) -> tuple[str, bool]:
    """``recorder`` is None for a look at what it would cost."""
    labelled = open_answers([a for a in answers if half_of(a) == half], cases, words)
    out.parent.mkdir(parents=True, exist_ok=True)
    talks = [one.talk for one in labelled]
    strangers: list[readers.Talk] = []
    files = [_written(talks, readers.beside(out, "answers.jsonl"))]
    if exam:
        more, strangers = exam_talks(exam)
        cases = [*cases, *more]
        files.append(_written(strangers, readers.beside(out, "exam.jsonl")))
    made, not_made = claims_in(labelled)
    if recorder is None:
        readers.run(cases, files, out, None)
        return (
            f"{estimate(readers.open_items([*talks, *strangers])[0])}\nOwn answers in "
            f"which the readers decide on a claim: {made} with one, {not_made} without.",
            False,
        )
    if min(made, not_made) < FEWEST_CLAIMS:
        # Before anything is paid.
        raise ValueError(
            f"{made} answers with a claim and {not_made} without one. "
            f"It takes {FEWEST_CLAIMS} of each."
        )
    readers.run(cases, files, out, recorder, **options)
    if exam:
        labelled += with_key(strangers, exam)
    final = {
        line["run_id"]: line
        for line in map(json.loads, out.read_text(encoding="utf-8").splitlines())
    }
    found = readers.load_readings(readers.beside(out, "readings.jsonl"))
    readers.beside(out, "mistakes.md").write_text(
        mistakes(labelled, final, found), encoding="utf-8"
    )
    return report(labelled, final, found)


def parse(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--names", type=Path, required=True, help="names of the world")
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--half", choices=HALVES, required=True)
    parser.add_argument(
        "--exam", type=Path, help="folder with answers of somebody else"
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--log", type=Path, help="every request and reply, JSONL")
    parser.add_argument("--dollars", type=float, help="never spend more than this")
    parser.add_argument("--per-minute", type=int, default=40)
    parser.add_argument("--dry", action="store_true", help="only calls and cost")
    parser.add_argument(
        "--trial", action="store_true", help="although the checkout has changes"
    )
    options = parser.parse_args(arguments)
    if not options.dry and not (options.dollars and options.dollars > 0):
        parser.error("a run with the model needs --dollars")
    return options


def main(arguments: list[str] | None = None) -> int:
    from ee.agent_bench.chat.run import checkout

    options = parse(arguments)
    commit, uncommitted = checkout()
    if uncommitted and not (options.dry or options.trial):
        print(  # noqa: T201 - a command line tool
            f"{len(uncommitted)} files differ from commit {commit[:10]}. What is tested "
            "here has to be what the paid run uses.",
            file=sys.stderr,
        )
        return 5
    answers = load_answers(options.answers)
    names = json.loads(options.names.read_text(encoding="utf-8"))
    given = (answers, load_cases(options.cases), Vocabulary(names), options.half)
    if options.dry:
        print(check(*given, options.out, None, options.exam)[0])  # noqa: T201 - a command line tool
        return 0
    started = time.monotonic()
    try:
        with CappedRecorder(
            dollars=options.dollars,
            ledger=readers.beside(options.out, "spent.jsonl"),
            log_path=options.log,
            per_minute=options.per_minute,
            max_in_flight=2,
            route_model=readers.READER_MODEL,
        ) as recorder:
            text, holds = check(*given, options.out, recorder, options.exam)
    except BenchmarkHalted as stop:
        print(f"Stopped: {stop.reason}. Nothing is decided.", file=sys.stderr)  # noqa: T201 - a command line tool
        return 2
    except (RuntimeError, ValueError) as fault:
        print(f"{fault} Nothing is decided.", file=sys.stderr)  # noqa: T201 - a command line tool
        return 3
    seconds = recorder.seconds or [0.0]
    text += (
        f"\n\n${recorder.spent:.2f} of at most ${options.dollars:.2f}, "
        f"{(time.monotonic() - started) / 60:.1f} minutes, {len(recorder.seconds)} calls "
        f"of {stats.percentile(seconds, 0.5):.1f} s (median).\n"
        f"The {options.half} half of {len(answers)} own answers"
        f"{' and the exam' if options.exam else ''}. "
        f"Commit {commit[:10]}{' with changes' if uncommitted else ''}, prompt "
        f"{readers.prompt_version()}, answers "
        f"{hashlib.sha256(options.answers.read_bytes()).hexdigest()[:12]}."
    )
    readers.beside(options.out, "check.md").write_text(text + "\n", encoding="utf-8")
    print(text)  # noqa: T201 - a command line tool
    return 0 if holds else 1


if __name__ == "__main__":
    sys.exit(main())
