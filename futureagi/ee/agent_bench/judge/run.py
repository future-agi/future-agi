"""Runs judge cases through the real ``AgentEvaluator``, one engine per arm.

    python -m ee.agent_bench.judge.run --cases <file> --results <file> --arms A0 A1 A2

``--rehearse`` does the same with a scripted model in place of the real one: no
request leaves this machine, and it prints the calls and tokens a real run will need.
``--probe`` asks the paid route a few questions first (``judge/probe.py``).
A run with the model needs the results of a rehearsal over the whole set on the same
commit (``--rehearsal``) and starts only when every arm was sent the evidence.

The evaluator is the product's. Replaced are only the lookups that need a database,
where the model is (the recorder, never a model that somebody saved) and whose tools
these are (nobody's, so nothing can be read but the case), and the download of the
cases' own images. Memory, web search, knowledge bases, connectors and calibration are
off, because nothing here switches them on.

One thing is kinder to A0 than production is: spans carry their input and output in
the context, so today's ``get`` action can read 4,000 characters of them. In
production it reaches only what ``span_detail`` shows, 1,000. All arms also get the
span digest, which eval tasks get today only behind a setting.
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def evaluator_class() -> type:
    from ai_tools.base import ToolContext
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    class BenchEvaluator(AgentEvaluator):
        def __init__(self, tape: Any, **config: Any):
            super().__init__(**config)
            self._tape = tape

        @staticmethod
        def _managed_ai_available() -> bool:
            return False

        @staticmethod
        def _provider_for_user_model(model: object) -> str:
            return "openai"

        def _saved_custom_model(self, model: str) -> None:
            # No organization of the benchmark has saved a model of its own.
            return None

        def _resolve_direct_provider_client_kwargs(self, provider, model):
            settings = self._tape.client_kwargs()
            del settings["provider"], settings["model"]
            return model, settings

        def _resolve_multimodal_override(self, media_type: str) -> dict:
            # A PDF makes the evaluator look for a client that can read one.
            settings: dict[str, Any] = self._tape.client_kwargs()
            return settings

        def _build_tool_context(self) -> ToolContext:
            return ToolContext.unauthenticated()

    return BenchEvaluator


def trace_context(trace: dict[str, Any]) -> dict[str, Any]:
    """What ``build_trace_context`` hands to the judge, from spans in memory."""
    from tracer.utils.eval import build_span_io_digest

    spans = trace["spans"]
    failed = sum(span["status"] == "ERROR" for span in spans)
    rows = [
        SimpleNamespace(
            trace_id=trace["id"], status_message=None, start_time=None, **span
        )
        for span in spans
    ]
    return {
        "id": trace["id"],
        "name": trace["name"],
        "span_count": len(spans),
        "error_count": failed,
        "has_error": bool(failed),
        "spans": spans,
        "span_io": build_span_io_digest(rows),
    }


MEDIA_ADDRESS = "https://media.agent-bench.invalid/"


def serve_media_from_cache() -> None:
    """Customers give media as a link, and the judge is told about a link in other
    words than about a data URL. So cases use links as well, and only the download of
    our own ones is answered from the cache folder."""
    from agentic_eval.core.utils import functions
    from ee.agent_bench.judge.cache import cache_folder

    download = functions.read_media_url
    if getattr(download, "for_agent_bench", False):
        return

    def read(url: str, *arguments: Any, **options: Any) -> tuple[bytes, str]:
        if not url.startswith(MEDIA_ADDRESS):
            return download(url, *arguments, **options)
        name = url.removeprefix(MEDIA_ADDRESS)
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return (cache_folder() / name).read_bytes(), kind

    read.for_agent_bench = True  # type: ignore[attr-defined]
    functions.read_media_url = read


def _was_deadline(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, TimeoutError):
            return True
        error = error.__cause__
    return False


def verdict_reader(evaluator: Any) -> Callable[[str], Any]:
    """How the product reads a verdict out of a reply of this run. The two profiles
    have different readers, and the evaluator itself picks the one of its engine. A
    build from before v2 has only the old one."""
    read = getattr(evaluator, "_read_verdict", evaluator._extract_eval_json)
    return lambda text: (read(text) or {}).get("result")


def _code_broke(failure: BaseException, tape: Any) -> bool:
    """Whether the run ended because of a fault in our code. The evaluator gives every
    other end a code; ``upstream_error`` is also its word for whatever else went wrong
    during a request, so then it depends on the request."""
    if _was_deadline(failure) or tape.ended_in_transport_error:
        return False
    code = getattr(failure, "code", None)
    asked_well = not any(call.error for call in tape.calls)
    return code is None or (code == "upstream_error" and asked_well)


def run_judge_case(case: dict[str, Any], arm: str, tape: Any) -> Any:
    from ee.agent_bench.arms import ENGINE, ORGANIZATION
    from ee.agent_bench.cases import is_right
    from ee.agent_bench.judge.evidence import evidence_facts
    from ee.agent_bench.judge.look import read_course
    from ee.agent_bench.recorder import MODEL
    from ee.agent_bench.runner import Outcome

    inputs, truth = case["inputs"], case["truth"]
    values = {
        **inputs["values"],
        **{
            place: MEDIA_ADDRESS + name
            for place, name in inputs.get("media", {}).items()
        },
    }
    trace = inputs.get("trace")
    evaluator = evaluator_class()(
        tape,
        rule_prompt=inputs["rule_prompt"],
        model=MODEL,
        output_type=inputs["output_type"],
        choices=inputs.get("choices"),
        multi_choice=bool(inputs.get("multi_choice")),
        agent_mode=inputs.get("agent_mode", "agent"),
        check_internet=False,
        data_injection={"trace_context": True} if trace else None,
        organization_id=ORGANIZATION[arm],
    )
    given: dict[str, Any] = {**values, "required_keys": list(values)}
    if trace:
        given["trace_context"] = trace_context(trace)

    answer = error = failure = None
    record: dict[str, Any] = {}
    try:
        verdict = evaluator.run(**given).eval_results[0]
    except Exception as exc:  # noqa: BLE001 - every end without a verdict is one result
        failure = exc
        error = str(getattr(exc, "code", None) or type(exc).__name__)
        record = getattr(exc, "diagnostics", None) or {}
    else:
        answer = verdict["data"]["result"]
        record = json.loads(verdict["metadata"])["agent_metadata"]

    tape.settle()
    if failure is not None and _code_broke(failure, tape):
        raise failure
    # A legacy run records no engine. A failed one may not have got as far.
    ran_as = record.get("engine") or ("python" if failure is None else ENGINE[arm])
    # A quick case is one call, for which no arm starts an engine.
    if ran_as != ENGINE[arm] and record.get("reason") != "quick_run":
        raise RuntimeError(f"{arm} ran as {ran_as}")

    repairs, look = read_course(case, tape.calls, verdict_reader(evaluator))
    if look:
        look["before_correct"] = is_right(truth, look["before"])
        look["said_correct"] = is_right(truth, look["said"])
    # Not whether it answered right, but whether it could know.
    facts = evidence_facts(case, arm, tape.calls)
    if gaps := record.get("evidence_gaps"):
        facts["gaps"] = gaps
    return Outcome(
        answer=answer,
        correct=is_right(truth, answer),
        error=error,
        deadline=_was_deadline(failure) or record.get("finish") == "deadline",
        engine={
            "name": ran_as,
            "profile": record.get("profile", "legacy"),
            "reason": record.get("reason"),
            "version": record.get("engine_version"),
            "takeover": record.get("takeover"),
            "finish": record.get("finish"),
            "repairs": repairs,
            "second_look": look,
        },
        facts=facts,
    )


# ── Command line ──


def reference_answer(case: dict[str, Any], request: dict[str, Any]) -> Any:
    """The right answer in the form the evaluator asks for."""
    truth = case["truth"]
    if truth["type"] == "choice" and not case["inputs"].get("multi_choice"):
        return truth["value"][0]
    return truth["value"]


def _spent(recorder: Any) -> str:
    from ee.agent_bench.purse import BadLedger

    purse = recorder.purse
    try:
        spent = f"${purse.spent:.2f}"
    except BadLedger as fault:
        spent = f"not known ({fault})"
    return f"Spent: {spent} of at most ${purse.dollars:.2f}, {purse.ledger}"


def _probe(cases: list[dict[str, Any]], options: argparse.Namespace) -> int:
    from ee.agent_bench.arms import configure
    from ee.agent_bench.judge.probe import ARM, DOLLARS, ProbeRecorder, probe
    from ee.agent_bench.purse import ledger_beside
    from ee.agent_bench.recorder import BenchmarkHalted

    configure([ARM])
    serve_media_from_cache()
    # Of its own, so that a probe never uses up the money of the run.
    ledger = ledger_beside(options.results, ".probe")
    with ProbeRecorder(
        dollars=DOLLARS,
        ledger=ledger,
        log_path=options.log,
        per_minute=options.per_minute,
    ) as recorder:
        try:
            good = probe(cases, recorder, run_judge_case)
        except BenchmarkHalted as stop:
            print(f"Stopped: {stop.reason}.", file=sys.stderr)  # noqa: T201 - a command line tool
            good = False
        print(_spent(recorder))  # noqa: T201 - a command line tool
    return 0 if good else 1


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=Path, help="default: the development set")
    parser.add_argument("--results", type=Path)
    parser.add_argument("--log", type=Path, help="every request and reply, JSONL")
    parser.add_argument("--arms", nargs="+", choices=("A0", "A1", "A2"))
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--first", type=int, help="only the first cases, as a trial")
    parser.add_argument("--stratum", nargs="+")
    parser.add_argument(
        "--dollars",
        type=float,
        help="never spend more than this, over all arms, repeats and restarts with these "
        "results. Needed for a run with the model",
    )
    parser.add_argument("--max-calls", type=int, help="stop after this many requests")
    parser.add_argument("--per-minute", type=int, default=40)
    parser.add_argument("--rehearse", action="store_true", help="without a model")
    parser.add_argument(
        "--rehearsal",
        type=Path,
        nargs="+",
        help="results of --rehearse, for a run with the model. Several files when the "
        "strata were rehearsed side by side",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="a few requests with the model: does the route take a PDF, an image and "
        "the temperature, and does it report cached tokens? At most $0.50",
    )
    options = parser.parse_args(arguments)
    if not options.results or not (options.probe or options.arms):
        parser.error("--results and --arms are needed; --probe keeps its ledger there")
    if not (options.probe or options.rehearse or options.rehearsal):
        parser.error(
            "a run with the model needs --rehearsal, the results of --rehearse"
        )
    paid = not (options.probe or options.rehearse)
    if paid and not (options.dollars and 0 < options.dollars < float("inf")):
        parser.error("a run with the model needs --dollars, the most it may spend")

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    # The product logs previews of prompts and answers.
    logging.disable(logging.CRITICAL)

    from ee.agent_bench.arms import build_name, configure, frozen_build, warm_up
    from ee.agent_bench.cases import is_sealed, load_cases, load_results
    from ee.agent_bench.judge.cache import set_of_record
    from ee.agent_bench.judge.evidence import RehearsalFailed, check_rehearsal
    from ee.agent_bench.purse import BadLedger, CappedRecorder, ledger_beside
    from ee.agent_bench.recorder import BenchmarkHalted, Recorder
    from ee.agent_bench.runner import REHEARSAL, paths_are_apart, run_matrix
    from ee.agent_bench.scripted import Reader, ScriptedModel

    try:
        options.cases = set_of_record(options.cases)
    except ValueError as fault:
        parser.error(str(fault))
    if options.probe:
        return _probe(load_cases(options.cases), options)
    paths_are_apart(options.cases, options.results, *filter(None, [options.log]))
    whole_set = cases = load_cases(options.cases)
    build = build_name(with_benchmark=True) if options.rehearse else frozen_build()

    def check(*rehearsal: Path) -> bool:
        """Always over the whole set, also when only a part of it is to be run."""
        try:
            facts = check_rehearsal(
                whole_set,
                load_results(*rehearsal, cases=whole_set),
                options.arms,
                build,
                name_cases=not is_sealed(options.cases),
            )
        except RehearsalFailed as fault:
            print(f"Not ready for a run with the model:\n{fault}", file=sys.stderr)  # noqa: T201 - a command line tool
            return False
        print("\n".join(["The rehearsal shows every arm its evidence.", *facts]))  # noqa: T201 - a command line tool
        return True

    if options.rehearsal and not check(*options.rehearsal):
        return 3
    ledger = ledger_beside(options.results)
    if paid and not ledger.exists() and load_results(options.results):
        parser.error(f"{options.results} holds runs, but {ledger} is gone")
    if options.stratum:
        cases = [case for case in cases if case["stratum"] in options.stratum]
    cases = cases[: options.first]
    configure(options.arms)
    warm_up(options.arms)
    serve_media_from_cache()

    def progress(done: int, total: int) -> None:
        if done % 10 == 0 or done == total:
            print(f"{done} of {total} cases", flush=True)  # noqa: T201 - a command line tool

    def run(recorder: Recorder) -> None:
        run_matrix(
            cases,
            options.arms,
            run_judge_case,
            recorder=recorder,
            results_path=options.results,
            repeats=options.repeats,
            progress=progress,
            build=REHEARSAL + build if options.rehearse else build,
        )

    common = {"log_path": options.log, "max_calls": options.max_calls}
    try:
        if options.rehearse:
            with (
                ScriptedModel(Reader(cases, reference_answer)) as model,
                Recorder(
                    upstream=model.address, name_runs=True, per_minute=100_000, **common
                ) as recorder,
            ):
                run(recorder)
        else:
            with CappedRecorder(
                dollars=options.dollars,
                ledger=ledger,
                per_minute=options.per_minute,
                **common,
            ) as recorder:
                try:
                    run(recorder)
                finally:
                    print(_spent(recorder))  # noqa: T201 - a command line tool
    except BenchmarkHalted as stop:
        print(  # noqa: T201 - a command line tool
            f"Stopped: {stop.reason}. Finished runs are kept: the same command goes on.",
            file=sys.stderr,
        )
        return 2
    except BadLedger as fault:
        print(f"Not started: {fault}", file=sys.stderr)  # noqa: T201 - as above
        return 2
    lines = load_results(options.results)
    for arm in options.arms:
        of_arm = [line for line in lines if line["arm"] == arm]
        states = Counter(line["status"] for line in of_arm)
        usage: Counter[str] = Counter()
        for line in of_arm:
            usage.update(line["usage"])
        print(  # noqa: T201 - a command line tool
            f"{arm}: {dict(states)}, {usage['calls']} calls, "
            f"{usage['input_tokens']} input and {usage['output_tokens']} output tokens"
        )
    if options.rehearse and not check(options.results):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
