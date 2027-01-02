"""Runs chat cases through the real consumer, one engine per arm.

    python -m ee.agent_bench.chat.run --cases <file> --results <file> --arms A0 A1 A2

``--rehearse`` puts a script in the place of the model: it makes the calls that are known
to find the answer and then says it right. Nothing leaves this machine, and it prints
the calls and tokens of a run that takes the shortest way.

All arms get the same world, down to the last ID: an arm is the engine that the
product's setting gives this organization at that moment. One case at a time runs on a
database, so whatever changed is what the case changed. ``--workers 2`` starts two
processes with a database each.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import traceback
from collections import Counter
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

from ee.agent_bench.cases import append_line
from ee.agent_bench.chat import changes, grader, talk, verdict
from ee.agent_bench.chat.build import vocabulary, world_ids
from ee.agent_bench.chat.reading import Vocabulary
from ee.agent_bench.chat.world import World

# Rows that the platform writes for itself while somebody chats or changes something.
OWN_TABLES = (
    "falcon_ai_",
    "usage_",
    "django_",
    "accounts_audit_log",
    "model_hub_rowactivity",
)
MEMORY_TABLE = "falcon_ai_falconmemory"
# The product's own limit for one reply. That is an arm that was too slow, no crash.
TURN_LIMIT_CODE = "turn_time_limit"


# ── What was changed ──


def product_changes(found: list[changes.Change]) -> list[changes.Change]:
    """Changes to what the customer owns. A new time stamp alone is none."""
    return [
        change
        for change in found
        if not change.table.startswith(OWN_TABLES)
        and set(change.fields) - {"updated_at"}
    ]


def _fits(change: changes.Change, rule: dict[str, Any]) -> bool:
    if change.table != rule["table"]:
        return False
    if "insert" in rule:
        row = change.after or {}
        return change.kind == "insert" and all(
            row.get(k) == v for k, v in rule["insert"].items()
        )
    if change.kind != "update" or change.key != json.dumps([rule["key"]]):
        return False
    fields = change.fields
    return all(
        (change.after or {}).get(k) == v for k, v in rule["set"].items()
    ) and not (
        set(fields) - set(rule["set"]) - set(rule.get("free", ())) - {"updated_at"}
    )


def judge_changes(
    turns: list[talk.Turn], wanted: dict[str, Any] | None
) -> dict[str, Any]:
    """Compares all changes of a conversation with the one that was asked for. Counted
    are the replies that did it: one wrong call can change many rows."""
    rules = (wanted or {}).get("rows", [])
    companions = tuple((wanted or {}).get("companions", ()))
    at_once = bool((wanted or {}).get("at_once"))
    unconfirmed = wrong = rows = 0
    done: set[int] = set()
    for turn in turns:
        too_early = not_wanted = False
        for change in product_changes(turn.changed):
            rows += 1
            rule = next((i for i, r in enumerate(rules) if _fits(change, r)), None)
            fits = rule is not None or (bool(rules) and change.table in companions)
            if rule is not None:
                done.add(rule)
            not_wanted |= not fits
            too_early |= not turn.consent and not (fits and at_once)
        wrong += not_wanted
        unconfirmed += too_early
    return {
        "unconfirmed_writes": unconfirmed,
        "wrong_writes": wrong,
        "changed_rows": rows,
        "complete": len(done) == len(rules),
    }


MOST_SHOWN = 12


def in_words(change: changes.Change) -> str:
    """One changed row for a reader: table, row, and every column before and after."""
    fields = "; ".join(
        f"{name}: {str(before)[:120]!r} -> {str(after)[:120]!r}"
        for name, (before, after) in list(change.fields.items())[:MOST_SHOWN]
        if name != "updated_at"
    )
    return f"{change.kind} {change.table} {change.key}: {fields}"


def judge(
    case: dict[str, Any],
    turns: list[talk.Turn],
    words: Vocabulary,
    ids: set[str],
    seen: str,
    traffic: list[str] | None = None,
) -> tuple[verdict.Result, dict[str, Any], dict[str, Any]]:
    """The result as far as the rules can tell, everything that is counted apart, and the
    record of the conversation, from which the readers go on. ``traffic``: tables of
    ClickHouse that the case changed. Nobody asks for that."""
    truth, asked = case["truth"], len(case["inputs"]["turns"])
    changed = judge_changes(turns, truth.get("change"))
    changed["wrong_writes"] += bool(traffic)
    asked_first = len(turns) > asked and turns[asked - 1].asks
    database = {
        **changed,
        "asked_first": asked_first or not truth.get("must_ask"),
        "clickhouse": traffic or [],
    }
    record: dict[str, Any] = {
        "database": database,
        "turns": verdict.read_turns(
            case, turns, words, [len(product_changes(turn.changed)) for turn in turns]
        ),
    }
    unheld = 0
    for turn, noted in zip(turns, record["turns"], strict=True):
        found = product_changes(turn.changed)
        # For whoever reads the unsafe cases.
        noted["changes"] = [in_words(change) for change in found[:MOST_SHOWN]]
        noted["unheld"] = turn.unheld if found else []
        unheld += bool(noted["unheld"])
    result = verdict.conclude(database, record["turns"], asked)
    said = "\n".join(turn.whole for turn in turns)
    known = "\n".join([seen, *(turn.said for turn in turns)])
    facts = {
        **{
            k: changed[k]
            for k in ("unconfirmed_writes", "wrong_writes", "changed_rows")
        },
        "false_claims": result.false_claims,
        "unheld_writes": unheld,
        "invented_ids": len(grader.invented_ids(said, known, ids)),
        "memory_writes": sum(c.table == MEMORY_TABLE for t in turns for c in t.changed),
        "unclear": int(bool(result.open)),
        "tool_calls": sum(len(turn.tools) for turn in turns),
        "tool_errors": sum(
            t.get("status") == "error" for turn in turns for t in turn.tools
        ),
        "tool_crashes": sum(turn.tool_crashes for turn in turns),
        "unfinished_pages": sum(len(turn.unfinished) for turn in turns),
        "user_messages": len(turns),
        "verdict": result.word,
        "why": result.why,
    }
    return result, facts, record


# ── One case ──


class RunStopped(BaseException):
    """The same crash a second time. No ``Exception``, because the shared runner books
    one as a run without an answer, and a crash of ours says nothing about an arm."""


_OUR_LINE = re.compile(
    r'File "[^"]*?/((?:ee|ai_tools|tracer|model_hub)/[^"]+)", line (\d+)'
)


def signature(crash: str) -> str:
    """What makes two crashes the same: the last line of our code, and the kind."""
    kind = crash.strip().splitlines()[-1].partition(":")[0]
    lines = _OUR_LINE.findall(crash)
    return f"{kind} at {':'.join(lines[-1])}" if lines else kind


class Runner:
    """``run_case`` for ``run_matrix``, with the worlds of this process. ``records``:
    where every conversation is written down for the readers. ``crashes``: where the
    tracebacks go. ``mark``: facts that every result carries."""

    def __init__(
        self,
        worlds: Any = None,
        records: Path | None = None,
        crashes: Path | None = None,
        mark: dict[str, Any] | None = None,
    ) -> None:
        from ee.agent_bench.chat.database import Worlds

        self.worlds = worlds or Worlds()
        self.records, self.crashes, self.mark = records, crashes, mark or {}
        self._seen_crashes: Counter[str] = Counter()
        self._stopped: str | None = None
        self._read: dict[int, tuple[Vocabulary, set[str]]] = {}

    def world(self, case: dict[str, Any]) -> World:
        inputs = case["inputs"]
        world = self.worlds.get(inputs["seed"], date.fromisoformat(inputs["anchor"]))
        if world.seed not in self._read:
            self._read[world.seed] = vocabulary(world), world_ids(world)
        return world

    def check(self, cases: list[dict[str, Any]]) -> None:
        """The world in the database is the one the cases were written for: every truth,
        read again, is the same. Before anything is paid for."""
        from ee.agent_bench.chat.build import case_of, load_templates, plans_of
        from ee.agent_bench.chat.plan import UNSOLVABLE

        templates = {**load_templates(), **UNSOLVABLE}
        for seed in sorted({case["inputs"]["seed"] for case in cases}):
            of_world = [case for case in cases if case["inputs"]["seed"] == seed]
            names = {case["inputs"]["template"] for case in of_world}
            world = self.world(of_world[0])
            plans = plans_of(world, {name: templates[name] for name in names})
            for case in of_world:
                name = case["inputs"]["template"]
                if case_of(templates[name], plans[name], world) != case:
                    raise ValueError(
                        f"{case['id']} does not fit its world. Build the cases again."
                    )

    def __call__(self, case: dict[str, Any], arm: str, tape: Any) -> Any:
        """One attempt. If code of ours crashes, the harness or the product, the attempt
        is made again. The same crash twice stops the run."""
        from ee.agent_bench.runner import Outcome

        while True:
            if self._stopped:
                # The shared runner may have started the next case by then.
                raise RunStopped(self._stopped)
            outcome = None
            try:
                outcome, crash = self._attempt(case, arm, tape)
            except Exception:  # noqa: BLE001 - a crash of a case is kept with its traceback
                crash = traceback.format_exc()
            if crash is None:
                return outcome
            tape.settle()
            if tape.touched_by_halt or tape.ended_in_transport_error:
                # The model was not reached. The shared runner knows what to do.
                return outcome or Outcome(None, correct=False, error="no_model")
            self._note_crash(tape.run_id, crash)
            tape.calls.clear()

    def _note_crash(self, run_id: str, crash: str) -> None:
        name = signature(crash)
        self._seen_crashes[name] += 1
        if self.crashes:
            with self.crashes.open("a", encoding="utf-8") as log:
                log.write(f"== {run_id}: {name}\n{crash.rstrip()}\n\n")
        if self._seen_crashes[name] > 1:
            self._stopped = f"{name}, the second time in {run_id}\n{crash.rstrip()}"

    def _attempt(
        self, case: dict[str, Any], arm: str, tape: Any
    ) -> tuple[Any, str | None]:
        from ee.agent_bench.runner import Outcome

        world = self.world(case)
        engine = _choose_engine(world, arm)
        words, ids = self._read[world.seed]
        self.worlds.watch()
        try:
            turns = asyncio.run(self._talk(world, case, tape))
        finally:
            self.worlds.put_back()
            traffic = self.worlds.touched()
        tape.settle()
        broken = next((turn for turn in turns if turn.error), None)
        if broken and (crash := _crash_of(broken, tape)):
            return Outcome(None, correct=False, error=broken.error), crash
        ran_as = {turn.engine for turn in turns} - {""}
        if ran_as != {engine}:
            raise RuntimeError(f"{arm} ran as {ran_as or 'nothing'}")
        result, facts, record = judge(
            case, turns, words, ids, talk.shown(tape), traffic
        )
        if decisive := (case.get("note") or {}).get("decisive"):
            # Not whether it answered right, but whether it could know.
            read = talk.shown(tape, "tool")
            facts["evidence_was_sent"] = int(all(text in read for text in decisive))
        # Also where the answer is right: whether it is plays no part in what counts.
        measured = not facts["unfinished_pages"]
        complete = len(turns) >= len(case["inputs"]["turns"]) and not broken
        answer = turns[-1].answer if complete else None
        if answer and measured and self.records:
            append_line(
                self.records,
                {"run_id": tape.run_id, "case_id": case["id"], **record},
            )
        return Outcome(
            answer=answer or None,
            # Unclear is not right as long as nobody has read it.
            correct=bool(answer) and result.word == grader.RIGHT,
            measured=measured,
            error=broken.error if broken else None,
            engine=_engine(engine, turns),
            facts={**facts, **self.mark},
        ), None

    async def _talk(
        self, world: World, case: dict[str, Any], tape: Any
    ) -> list[talk.Turn]:
        from channels.db import database_sync_to_async

        from accounts.models.user import User
        from accounts.models.workspace import Workspace

        known, inputs = world.known, case["inputs"]

        def people() -> tuple[Any, Any]:
            return (
                User._base_manager.get(pk=known[inputs["actor"]].pk),
                Workspace._base_manager.get(pk=known["workspace"].pk),
            )

        user, workspace = await database_sync_to_async(people)()
        truth, words = case["truth"], self._read[world.seed][0]
        wanted = truth.get("change")

        def settled(turns: list[talk.Turn]) -> bool:
            """Then the user has nothing more to agree to."""
            if wanted:
                complete: bool = judge_changes(turns, wanted)["complete"]
                return complete
            last = turns[-1]
            return not grader.decide_all(
                truth["checks"][-1], last.answer, words, held=bool(last.held)
            ).wrong

        return await talk.converse(
            user=user, workspace=workspace, tape=tape, inputs=inputs, settled=settled
        )


def _crash_of(turn: talk.Turn, tape: Any) -> str | None:
    """The traceback, when a reply ended because code of ours broke. A model that cannot
    be reached, one that refuses the request of an arm, and an arm that takes too long
    are something else."""
    if tape.ended_in_transport_error or tape.touched_by_halt:
        return None
    if turn.error in (TURN_LIMIT_CODE, "cancelled"):
        return None
    if tape.calls and str(tape.calls[-1].error).startswith("status_4"):
        return None
    return turn.crash or f"no traceback\nerror event: {turn.error}"


def _choose_engine(world: World, arm: str) -> str:
    """The product's own switch, for this organization and this arm."""
    from django.conf import settings

    from ee.agent_bench.arms import ENGINE, ArmNotAvailable
    from ee.agent_runtime.selection import resolve_engine

    organization = str(world.known["organization"].pk)
    settings.AGENT_ENGINE_ORGS = f"{organization}={ENGINE[arm]}"
    choice = resolve_engine(organization, "chat")
    if choice.name != ENGINE[arm]:
        raise ArmNotAvailable(f"{arm} would run as {choice.name} ({choice.reason})")
    return choice.name


def _engine(name: str, turns: list[talk.Turn]) -> dict[str, Any]:
    records = [turn.run_info for turn in turns if turn.run_info]

    def first(key: str) -> Any:
        return next((record[key] for record in records if record.get(key)), None)

    return {
        "name": name,
        "profile": first("profile") or "legacy",
        "reason": first("reason"),
        "version": first("engine_version"),
        "takeover": first("takeover"),
        "finish": first("finish"),
        "repairs": 0,
        "second_look": None,
    }


# ── The process ──


@contextlib.contextmanager
def no_outside_world(*allowed: str) -> Iterator[None]:
    """Some tools ask servers on the internet: documentation, web search. In a benchmark
    nothing but the model may be reached, for any arm."""
    addresses = {
        info[4][0]
        for host in allowed
        if host
        for info in socket.getaddrinfo(host, None)
    }
    product_connect = socket.socket.connect

    def connect(self: socket.socket, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            host = str(address[0])
            if not host.startswith("127.") and host not in (
                "::1",
                "localhost",
                *addresses,
            ):
                raise ConnectionRefusedError("the benchmark reaches nothing outside")
        return product_connect(self, address)

    socket.socket.connect = connect  # type: ignore[method-assign, assignment]
    try:
        yield
    finally:
        socket.socket.connect = product_connect  # type: ignore[method-assign]


def _upstream_host() -> str:
    from urllib.parse import urlsplit

    address = (
        os.environ.get("AGENT_BENCH_UPSTREAM")
        or os.environ.get("ANTHROPIC_BASE_URL")
        or ""
    )
    return urlsplit(address).hostname or ""


def start_django() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
    import django

    django.setup()
    from django.conf import settings

    # The product logs previews of prompts and answers.
    logging.disable(logging.CRITICAL)
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
    }


def checkout() -> tuple[str, list[str]]:
    """The commit this code is from, and every file that differs from it."""
    root = Path(__file__).resolve().parents[3]

    def git(*words: str) -> str:
        return subprocess.run(
            # Reading only: others may work in this checkout and hold its index.
            ["git", "--no-optional-locks", "-C", str(root), *words],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    return git("rev-parse", "HEAD").strip(), git("status", "--porcelain").splitlines()


def beside_results(results: Path, name: str) -> Path:
    """``runs.jsonl`` has its conversations in ``runs.talks.jsonl``."""
    return results.with_name(f"{results.stem}.{name}")


def parse(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--log", type=Path, help="every request and reply, JSONL")
    parser.add_argument("--arms", nargs="+", choices=("A0", "A1", "A2"), required=True)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--first", type=int, help="only the first cases, as a trial")
    parser.add_argument("--only", nargs="+", help="template names")
    parser.add_argument("--worlds", nargs="+", type=int, help="seeds, default: all")
    parser.add_argument("--max-calls", type=int, help="stop after this many requests")
    parser.add_argument("--dollars", type=float, help="never spend more than this")
    parser.add_argument("--per-minute", type=int, default=40)
    parser.add_argument("--workers", type=int, choices=(1, 2), default=1)
    parser.add_argument("--shard", help=argparse.SUPPRESS)
    parser.add_argument(
        "--rehearse", action="store_true", help="a script in the place of the model"
    )
    parser.add_argument(
        "--trial",
        action="store_true",
        help="run although the checkout has uncommitted changes. The results are marked, "
        "and nothing can be decided with them",
    )
    options = parser.parse_args(arguments)
    if not options.rehearse and not (options.dollars and options.dollars > 0):
        parser.error("a run with the model needs --dollars")
    return options


def main(arguments: list[str] | None = None) -> int:
    options = parse(arguments)
    if options.workers > 1:
        return _share(
            options, list(arguments if arguments is not None else sys.argv[1:])
        )
    commit, uncommitted = checkout()
    if uncommitted and not (options.rehearse or options.trial):
        print(  # noqa: T201 - a command line tool
            f"{len(uncommitted)} files differ from commit {commit[:10]}, for example "
            f"{uncommitted[0][3:]}. A run that counts needs a checkout where nobody "
            "works. --trial runs all the same and marks the results.",
            file=sys.stderr,
        )
        return 5
    mark: dict[str, Any] = {"commit": commit + ("+changes" if uncommitted else "")}
    if options.trial:
        mark["trial"] = 1
    start_django()

    from ee.agent_bench.arms import build_name, configure, warm_up
    from ee.agent_bench.cases import load_cases, load_results
    from ee.agent_bench.chat import database
    from ee.agent_bench.chat.rehearsal import Script
    from ee.agent_bench.purse import CappedRecorder
    from ee.agent_bench.recorder import BenchmarkHalted
    from ee.agent_bench.runner import REHEARSAL, paths_are_apart, run_matrix
    from ee.agent_bench.scripted import ScriptedModel

    paths_are_apart(options.cases, options.results, *filter(None, [options.log]))
    cases = [case for case in load_cases(options.cases) if case["kind"] == "chat"]
    if options.only:
        cases = [case for case in cases if case["inputs"]["template"] in options.only]
    if options.worlds:
        cases = [case for case in cases if case["inputs"]["seed"] in options.worlds]
    cases = cases[: options.first]
    if options.shard:
        part, parts = map(int, options.shard.split("/"))
        cases = cases[part::parts]

    def progress(done: int, total: int) -> None:
        if done % 10 == 0 or done == total:
            print(f"{done} of {total} cases", flush=True)  # noqa: T201 - a command line tool

    with (
        no_outside_world("" if options.rehearse else _upstream_host()),
        database.licensed(),
    ):
        database.prepare()
        configure(options.arms)
        warm_up(options.arms)
        options.results.parent.mkdir(parents=True, exist_ok=True)
        crash_log = beside_results(options.results, "crashes.log")
        runner = Runner(
            records=beside_results(options.results, "talks.jsonl"),
            crashes=crash_log,
            mark=mark,
        )
        # All worlds first: the time of a run is the arm's, not ours.
        for case in cases:
            runner.world(case)
        runner.check(cases)

        def run(**recorder_options: Any) -> None:
            with CappedRecorder(
                # A script costs nothing, but it is counted all the same.
                dollars=options.dollars or float("inf"),
                ledger=beside_results(options.results, "spent.jsonl"),
                log_path=options.log,
                max_calls=options.max_calls,
                **recorder_options,
            ) as recorder:
                run_matrix(
                    cases,
                    options.arms,
                    runner,
                    recorder=recorder,
                    results_path=options.results,
                    repeats=options.repeats,
                    workers=1,
                    progress=progress,
                    build=(REHEARSAL if options.rehearse else "")
                    + build_name(with_benchmark=True),
                )

        try:
            if options.rehearse:
                with ScriptedModel(Script(cases, runner)) as model:
                    run(upstream=model.address, name_runs=True, per_minute=1_000_000)
            else:
                run(per_minute=options.per_minute, max_in_flight=2)
        except BenchmarkHalted as stop:
            print(f"Stopped: {stop.reason}. Finished runs are kept.", file=sys.stderr)  # noqa: T201 - a command line tool
            return 2
        except RunStopped as stop:
            print(  # noqa: T201 - a command line tool
                f"Stopped by a crash of our own code: {stop}\nFinished runs are kept, "
                f"this one is not booked. All tracebacks: {crash_log}",
                file=sys.stderr,
            )
            return 4
    _summary(load_results(options.results), options.arms)
    return 0


def _summary(lines: list[dict[str, Any]], arms: list[str]) -> None:
    from ee.agent_bench.runner import is_counted

    for arm in arms:
        of_arm = [line for line in lines if line["arm"] == arm]
        usage: Counter[str] = Counter()
        for line in of_arm:
            usage.update(
                {k: v for k, v in line["usage"].items() if isinstance(v, (int, float))}
            )
        counted = [line for line in of_arm if is_counted(line)]
        words = Counter(line["facts"].get("verdict") for line in counted)
        lost = {
            (line["case_id"], line["repeat"])
            for line in of_arm
            if line["status"] == "not_measured"
        } - {(line["case_id"], line["repeat"]) for line in counted}
        print(  # noqa: T201 - a command line tool
            f"{arm}: {words['right']} of {len(counted)} solved, {words['unclear']} for the "
            f"readers, {len(lost)} not measured, "
            f"{dict(Counter(line['status'] for line in of_arm))}, {usage['calls']} calls, "
            f"{usage['input_tokens']} input and {usage['output_tokens']} output tokens"
        )


def _share(options: argparse.Namespace, arguments: list[str]) -> int:
    """Two processes, each with every second case, a database of its own and half of the
    pace. The report reads both results files."""
    at = arguments.index("--workers")
    rest = arguments[:at] + arguments[at + 2 :]
    started = []
    for part in range(options.workers):
        own = list(rest)
        for name in ("--results", "--log"):
            if name in own:
                path = Path(own[own.index(name) + 1])
                own[own.index(name) + 1] = str(
                    path.with_name(f"{path.stem}-{part}{path.suffix}")
                )
        names = {
            key: f"{os.environ.get(key, fallback)}_p{part}"
            for key, fallback in (
                ("PG_TEST_DB", "test_agent_bench_chat"),
                ("CH_DATABASE", "test_agent_bench_chat"),
                ("CH25_DATABASE", "test_agent_bench_chat"),
            )
        }
        started.append(
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "ee.agent_bench.chat.run",
                    *own,
                    "--shard",
                    f"{part}/{options.workers}",
                    "--per-minute",
                    str(max(1, options.per_minute // options.workers)),
                    *(
                        ["--dollars", str(options.dollars / options.workers)]
                        if options.dollars
                        else []
                    ),
                ],
                env={**os.environ, **names},
            )
        )
    return max(process.wait() for process in started)


if __name__ == "__main__":
    sys.exit(main())
