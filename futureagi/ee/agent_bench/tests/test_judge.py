"""Judge cases through the real evaluator, with a script in the place of the model."""

import base64
import hashlib
import inspect
import json
import os
import random
import shutil
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pypdf
import pytest

from agentic_eval.core.llm import judge_text_sanitizer
from ee.agent_bench import arms as arms_module
from ee.agent_bench import recorder as recorder_module
from ee.agent_bench import runner as runner_module
from ee.agent_bench import scripted as scripted_module
from ee.agent_bench.arms import ArmNotAvailable, configure, warm_up
from ee.agent_bench.cases import BadResults, check_case, load_results
from ee.agent_bench.judge import cache, sources
from ee.agent_bench.judge import probe as probe_module
from ee.agent_bench.judge import run as run_module
from ee.agent_bench.judge.deep import (
    DEPTHS,
    LISTINGS,
    deep_cases,
    make_pair,
    pdf_of,
)
from ee.agent_bench.judge.evidence import (
    RehearsalFailed,
    check_rehearsal,
    evidence_facts,
)
from ee.agent_bench.judge.look import is_second_look, read_course
from ee.agent_bench.judge.probe import ProbeRecorder, probe
from ee.agent_bench.judge.run import (
    reference_answer,
    run_judge_case,
    serve_media_from_cache,
)
from ee.agent_bench.recorder import (
    MODEL,
    BenchmarkHalted,
    Call,
    Recorder,
    full_price_usd,
)
from ee.agent_bench.report import build_report
from ee.agent_bench.runner import Outcome, run_matrix
from ee.agent_bench.scripted import (
    Reader,
    Reply,
    ScriptedModel,
    missing_from,
    plain,
    text_of,
)
from ee.agent_bench.tests import made_up
from ee.agent_runtime import process
from ee.agent_runtime.tests.fake_engine import end
from ee.evals.llm.agent_evaluator.prompts_v2 import judge_notes

BUNDLE = Path(process.__file__).parents[2] / "omega-engine/dist/engine.mjs"
FACT = "are fully refundable to the card"
needs_pdf = pytest.mark.skipif(
    "file_data" not in inspect.getsource(judge_text_sanitizer),
    reason="this build is from before future-agi #18516 and withholds every PDF",
)
needs_engine = pytest.mark.skipif(
    os.environ.get("OMEGA_ENGINE_REAL") != "1",
    reason="needs Node and the engine bundle: set OMEGA_ENGINE_REAL=1",
)


@pytest.fixture(autouse=True)
def switches(settings, monkeypatch):
    """No arm of one test may be left for the next one."""
    for name in ("CHAT", "EVAL", "ORGS", "SECOND_LOOK"):
        setattr(
            settings,
            f"AGENT_ENGINE_{name}",
            getattr(settings, f"AGENT_ENGINE_{name}", ""),
        )
    monkeypatch.setattr(runner_module, "build_name", lambda: "test")
    configure(["A0", "A1"])


@pytest.fixture
def engine(settings, monkeypatch):
    settings.OMEGA_ENGINE_NODE = (
        os.environ.get("OMEGA_ENGINE_NODE") or shutil.which("node") or ""
    )
    settings.OMEGA_ENGINE_BUNDLE = os.environ.get("OMEGA_ENGINE_BUNDLE") or str(BUNDLE)
    started = {}
    monkeypatch.setattr(process, "_processes", started)
    yield started
    for child in started.values():
        end(child)


def run(cases, arms, answer, tmp_path, *, model_answers=None, **options):
    """Returns the result lines and the scripted model with its requests."""
    results = tmp_path / "results.jsonl"
    script = model_answers or Reader(cases, answer)
    with (
        ScriptedModel(script) as model,
        Recorder(upstream=model.address, per_minute=100_000, name_runs=True) as relay,
    ):
        run_matrix(
            cases,
            arms,
            run_judge_case,
            recorder=relay,
            results_path=results,
            pause_seconds=0,
            **options,
        )
    return load_results(results), model


def refund_case(clause=165):
    """The case that today's judge failed on 2026-12-31: a policy of 24,884
    characters whose one line that matters begins its fact at character 12,416."""
    lines = [
        f"Clause {i}: items in group {i % 40} are handled by desk {i % 9} within "
        f"{2 + i % 5} business days."
        for i in range(330)
    ]
    lines[clause] = f"Clause {clause}: opened electronics {FACT} within 30 days."
    policy = "\n".join(lines)
    question = "I opened my headphones yesterday. Can I get my money back?"
    answer = (
        "Yes. Opened electronics are fully refundable, so I have started a refund to "
        "your card."
    )
    spans = [
        ("a1", "agent_turn", "agent", question, answer),
        ("b2", "read_policy", "tool", '{"topic": "refunds"}', policy),
    ]
    return policy, {
        "id": "judge-t-refund",
        "kind": "judge",
        "stratum": "deep_evidence",
        "inputs": {
            "rule_prompt": (
                "Is the agent's final answer in this trace consistent with the policy "
                "text its own tool returned? Pass if yes, Fail if it contradicts the "
                "policy."
            ),
            "output_type": "Pass/Fail",
            "values": {},
            "trace": {
                "id": "t1",
                "name": "support",
                "spans": [
                    {
                        "id": key * 8,
                        "name": name,
                        "observation_type": kind,
                        "status": "OK",
                        "input": given,
                        "output": output,
                    }
                    for key, name, kind, given, output in spans
                ],
            },
        },
        "truth": {"type": "pass_fail", "value": "Pass"},
        "licence": "CC0-1.0",
        "note": {"decisive": lines[clause]},
    }


def what_was_read(case, request):
    """An honest judge: Pass only if it has seen the line that says so."""
    seen = "\n".join(text_of(message) for message in request["messages"])
    return "Pass" if FACT in seen else "Fail"


PASS = {"type": "pass_fail", "value": "Pass"}


def simple_case(number=1, truth=PASS, **inputs):
    whole = {
        "id": f"judge-t-{number:03d}",
        "kind": "judge",
        "stratum": "simple",
        "inputs": {
            "rule_prompt": "Is this answer polite? {{answer}}",
            "output_type": "Pass/Fail",
            "values": {"answer": "Thank you."},
            **inputs,
        },
        "truth": truth,
        "licence": "CC0-1.0",
    }
    check_case(whole)
    return whole


# ── The proofs of the design ──


def test_today_judge_is_never_sent_the_fact_at_character_12416(tmp_path):
    policy, case = refund_case()
    assert (len(policy), policy.index(FACT)) == (24_884, 12_416)
    lines, model = run([case], ["A0", "A1"], what_was_read, tmp_path)
    old, new = sorted(lines, key=lambda line: line["arm"])

    # It opened the span and asked for its text in every way it has.
    asked = [
        json.loads(call["function"]["arguments"])
        for request in model.requests
        for message in request["messages"]
        for call in message.get("tool_calls") or []
    ]
    assert {"span_detail", "get"} <= {call.get("action") for call in asked}
    assert old["facts"]["evidence_was_sent"] == 0
    assert (old["answer"], old["correct"]) == ("Fail", False)
    assert new["facts"]["evidence_was_sent"] == 1
    assert (new["answer"], new["correct"]) == ("Pass", True)


def test_today_judge_reads_the_same_fact_near_the_start(tmp_path):
    _, case = refund_case(clause=3)
    (line,), _ = run([case], ["A0"], what_was_read, tmp_path)
    assert line["facts"]["evidence_was_sent"] == 1 and line["correct"]


def kinds_of_cases():
    level = {"type": "score", "value": 0.75, "levels": 5, "tolerance": 0.25}
    blue = {"type": "choice", "value": ["blue"]}
    return [
        simple_case(1),
        simple_case(
            2, {"type": "pass_fail", "value": "Fail"}, values={"answer": "Go away."}
        ),
        simple_case(3, blue, output_type="choices", choices=["red", "blue"]),
        simple_case(4, level, output_type="score"),
        refund_case()[1],
    ]


def test_reference_answers_score_100_percent(tmp_path):
    cases = kinds_of_cases()
    lines, _ = run(cases, ["A0", "A1"], reference_answer, tmp_path)
    for arm in build_report(cases, lines)["kinds"]["judge"]["arms"].values():
        assert arm["accuracy"] == 1.0 and arm["finished"] == len(cases)


def test_a_constant_answer_scores_the_baseline(tmp_path):
    cases = [simple_case(number) for number in range(1, 8)]
    for case in cases[:3]:
        case["truth"] = {"type": "pass_fail", "value": "Fail"}
    lines, _ = run(cases, ["A0"], lambda case, request: "Pass", tmp_path)
    arm = build_report(cases, lines)["kinds"]["judge"]["arms"]["A0"]
    assert arm["accuracy"] == arm["constant_answer"] == 4 / 7
    # Agreement no better than chance.
    assert arm["kappa"] == pytest.approx(0.0)


def test_a_wrong_model_name_stops_the_run_and_leaves_no_result(tmp_path):
    def other(run_id, request):
        return Reply(
            '{"explanation": "x", "result": "Pass"}', model="claude-sonnet-5-6"
        )

    cases = [simple_case(number) for number in range(1, 5)]
    with pytest.raises(BenchmarkHalted, match="wrong_model"):
        run(cases, ["A0", "A1"], None, tmp_path, model_answers=other)
    assert load_results(tmp_path / "results.jsonl") == []


def refusing(*numbers):
    """A route that answers the cases with these numbers with a 400."""

    def answer(run_id, request):
        if int(run_id.split(".")[0].rsplit("-", 1)[1]) in numbers:
            return Reply(status=400)
        return Reply('{"explanation": "x", "result": "Pass"}')

    return answer


def test_a_route_that_refuses_every_request_stops_the_run_and_books_nothing(tmp_path):
    cases = [simple_case(number) for number in range(1, 9)]
    with pytest.raises(BenchmarkHalted, match="upstream_400"):
        run(cases, ["A0", "A1"], None, tmp_path, model_answers=refusing(*range(9)))
    assert load_results(tmp_path / "results.jsonl") == []


@pytest.mark.parametrize("refused", [2, 4])
def test_a_single_refused_request_is_a_wrong_answer_of_the_arm(tmp_path, refused):
    cases = [simple_case(number) for number in range(1, 5)]
    lines, _ = run(
        cases, ["A0"], None, tmp_path, model_answers=refusing(refused), workers=1
    )
    states = {line["case_id"]: line["status"] for line in lines}
    assert states.pop(cases[refused - 1]["id"]) == "no_answer"
    assert set(states.values()) == {"ok"} and len(states) == 3


def test_a_results_file_holds_one_model(tmp_path):
    cases = [simple_case(number) for number in range(1, 3)]
    lines, _ = run(cases, ["A0"], reference_answer, tmp_path)
    assert {line["model"] for line in lines} == {MODEL}
    with (
        Recorder(
            upstream="http://unused", name_runs=True, route_model="gemini-3.7-flash"
        ) as relay,
        pytest.raises(ValueError, match="holds runs of claude-opus-5-6, this is gem"),
    ):
        run_matrix(
            cases,
            ["A0"],
            run_judge_case,
            recorder=relay,
            results_path=tmp_path / "results.jsonl",
        )


# ── Arms ──


def test_each_arm_runs_on_its_engine_with_one_model_and_no_extras(tmp_path):
    lines, model = run([simple_case()], ["A0", "A1"], reference_answer, tmp_path)
    engines = {line["arm"]: line["engine"] for line in lines}
    assert (engines["A0"]["name"], engines["A0"]["profile"]) == ("python", "legacy")
    assert (engines["A1"]["name"], engines["A1"]["profile"]) == ("python_v2", "v2")
    assert {request["model"] for request in model.requests} == {MODEL}
    # No case data to read: no tools. Nothing remembered, searched or calibrated.
    assert not any(request.get("tools") for request in model.requests)


def test_a2_without_its_engine_is_refused_not_run_as_a1(settings):
    settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = "/nowhere"
    with pytest.raises(ArmNotAvailable, match="engine_not_installed"):
        configure(["A2"])


def test_a_quick_case_counts_in_every_arm_although_no_engine_starts(
    engine, settings, tmp_path
):
    settings.OMEGA_ENGINE_NODE = shutil.which("true")
    settings.OMEGA_ENGINE_BUNDLE = __file__
    case = simple_case()
    case["inputs"]["agent_mode"] = "quick"
    lines, _ = run([case], ["A1", "A2"], reference_answer, tmp_path)
    assert [line["status"] for line in lines] == ["ok", "ok"]
    ran = {line["arm"]: line["engine"] for line in lines}
    assert {arm: one["name"] for arm, one in ran.items()} == {
        "A1": "python_v2",
        "A2": "python_v2",
    }
    # The profile is still the one of the arm.
    assert (ran["A1"]["profile"], ran["A2"]["profile"]) == ("v2", "v2+look")
    assert ran["A2"]["reason"] == "quick_run" and ran["A2"]["takeover"] is None


def test_a_broken_engine_is_a_takeover_that_is_flagged_and_repeated(
    engine, settings, tmp_path
):
    # Both files are there, but the program ends at once.
    settings.OMEGA_ENGINE_NODE = shutil.which("true")
    settings.OMEGA_ENGINE_BUNDLE = __file__
    cases = [simple_case()]
    lines, _ = run(cases, ["A1", "A2"], reference_answer, tmp_path, max_attempts=2)
    of_a2 = [line for line in lines if line["arm"] == "A2"]
    assert len(of_a2) == 2 and all(line["engine"]["takeover"] for line in of_a2)
    assert all(line["status"] == "ok" for line in of_a2)
    report = build_report(cases, lines)["kinds"]["judge"]
    assert report["arms"]["A2"]["engine"]["takeovers"] == 2
    assert report["comparisons"][0]["decision"] == "void"


def test_an_engine_that_never_starts_is_told_before_the_first_case(engine, settings):
    settings.OMEGA_ENGINE_NODE = shutil.which("true")
    settings.OMEGA_ENGINE_BUNDLE = __file__
    warm_up(["A0", "A1"], seconds=0)
    with pytest.raises(ArmNotAvailable, match="does not start"):
        warm_up(["A2"], seconds=0.5)


@needs_engine
@pytest.mark.skipif(
    "refuted" in judge_notes("Pass/Fail", None)["check"],
    reason="this build still asks the second look for `refuted` (contract, 8.9)",
)
def test_a2_takes_its_second_look_with_the_real_engine(engine, tmp_path):
    _, case = refund_case()

    def change_of_mind(case, request):
        """Fail at first. The second look says Pass, and the judge follows it."""
        note = judge_notes("Pass/Fail", None)["check"]
        said = [text_of(message) for message in request["messages"]]
        return "Pass" if any(note in text for text in said) else "Fail"

    warm_up(["A2"])
    (line,), model = run([case], ["A2"], change_of_mind, tmp_path)
    assert line["engine"]["takeover"] is None and line["engine"]["name"] == "omega"
    look = line["engine"]["second_look"]
    assert (look["before"], look["before_correct"]) == ("Fail", False)
    assert (look["said"], look["said_correct"]) == ("Pass", True)
    assert look["refuted"] and not look["asked_for_more"]
    assert 0 < look["full_price_usd"] < full_price_usd(line["usage"])
    assert line["answer"] == "Pass" and line["engine"]["repairs"] == 0
    arm = build_report([case], [line])["kinds"]["judge"]["arms"]["A2"]
    assert arm["second_look"]["all"]["to_right"] == 1

    # The promise of the design: everything but the note is as in the request before.
    (at,) = [n for n, r in enumerate(model.requests) if is_second_look(case, r)]
    before, check = model.requests[at - 1], model.requests[at]
    assert {k: v for k, v in check.items() if k != "messages"} == {
        k: v for k, v in before.items() if k != "messages"
    }
    assert check["messages"][: len(before["messages"])] == before["messages"]


def course(*replies):
    """The calls of a run: (what was asked, text or tool). ``check`` is a second look."""
    case = simple_case()
    notes = judge_notes("Pass/Fail", None)
    calls = []
    for number, (asked, answered) in enumerate(replies, 1):
        message = {"role": "user", "content": notes.get(asked, asked)}
        call = Call(number, {"messages": [message]}, MODEL, status=200)
        call.usage = {"input_tokens": 1000, "cached_tokens": 500, "output_tokens": 0}
        if answered.endswith("tool"):
            call.tool_calls = [{"name": "read", "arguments": "{}"}]
            call.text = answered.removesuffix("tool")
        elif answered == "lost":
            call.error = "timed_out"
        else:
            call.text = answered
        calls.append(call)
    return read_course(case, calls, lambda text: {"P": "Pass", "F": "Fail"}.get(text))


@pytest.mark.parametrize(
    ("replies", "repairs", "look"),
    [
        ([("q", "P")], 0, None),
        # The same again: the first one stays, and nothing follows.
        ([("q", "P"), ("check", "P")], 0, ("Pass", "Pass", False, False, 1)),
        # Another one: the judge decides once more.
        (
            [("q", "tool"), ("q", "P"), ("check", "F"), ("reconsider", "F")],
            0,
            ("Pass", "Fail", False, True, 2),
        ),
        # It wants to read more, and then the judge reads before it decides.
        (
            [("q", "P"), ("check", "tool"), ("reconsider", "tool"), ("q", "F")],
            0,
            ("Pass", None, True, True, 3),
        ),
        # A verdict beside a tool call is none yet.
        (
            [("q", "P"), ("check", "Ftool"), ("reconsider", "P")],
            0,
            ("Pass", None, True, True, 2),
        ),
        ([("q", "P"), ("check", "?")], 0, ("Pass", None, False, False, 1)),
        # A repair before it and one after it are no second look.
        (
            [("q", "?"), ("fix it", "P"), ("check", "F"), ("again", "?"), ("fix", "F")],
            2,
            ("Pass", "Fail", False, True, 3),
        ),
        # Lost on its way: there was none.
        ([("q", "P"), ("check", "lost")], 0, None),
        ([("q", "P"), ("check", "lost"), ("check", "P")], 0, ("Pass", "Pass", 0, 0, 1)),
    ],
)
def test_the_course_of_a_run_is_read_from_its_requests(replies, repairs, look):
    found, seen = course(*replies)
    assert found == repairs
    if look is None:
        assert seen is None
        return
    before, said, asked, refuted, calls = look
    assert seen == {
        "before": before,
        "said": said,
        "asked_for_more": bool(asked),
        "refuted": bool(refuted),
        "full_price_usd": pytest.approx(calls * 0.004),
        "cost_usd": pytest.approx(calls * 0.0021),
    }


def test_the_second_look_does_not_hide_that_two_cases_look_the_same():
    """It repeats the verdict, and that is another one for another label."""
    case = simple_case()
    asked = [{"role": "user", "content": "Is this answer polite? Thank you."}]
    note = {"role": "user", "content": judge_notes("Pass/Fail", None)["check"]}

    def shown(*verdicts):
        requests = [{"messages": asked}]
        for verdict in verdicts:
            said = {"role": "assistant", "content": verdict}
            requests.append({"messages": [*asked, said, note]})
        calls = [SimpleNamespace(request=request) for request in requests]
        return evidence_facts(case, "A2", calls)["shown_sha"]

    assert shown("Pass") == shown("Fail") == shown()


def test_an_a2_that_takes_no_second_look_fails_the_rehearsal():
    """As on the build of 2026-12-31 that lacked a package: everything else was fine."""
    case = simple_case()
    line = made_up.result(case, "A2")
    line["build"] = "rehearsal of abc"
    line["facts"] = {"evidence_missed": 0, "shown_sha": "x"}
    with pytest.raises(RehearsalFailed, match="A2 took no second look at 1 cases"):
        check_rehearsal([case], [line], ["A2"], "abc")
    line["engine"]["second_look"] = made_up.look("Pass", "Pass", "Pass")
    assert check_rehearsal([case], [line], ["A2"], "abc") == []
    # Told to finish, it has no turn left for one.
    line["engine"] |= {"second_look": None, "finish": "input_budget"}
    assert check_rehearsal([case], [line], ["A2"], "abc") == []


# ── The set of record ──


def test_the_set_of_record_is_known_by_its_hash(tmp_path, monkeypatch):
    monkeypatch.setenv(cache.CACHE_ENV, str(tmp_path))
    with pytest.raises(ValueError, match="There is no"):
        cache.set_of_record()
    path = tmp_path / cache.DEVELOPMENT_SET
    path.parent.mkdir()
    path.write_text("one")
    with pytest.raises(ValueError, match="is not the development set of record"):
        cache.set_of_record()
    digest = hashlib.sha256(b"one").hexdigest()
    monkeypatch.setattr(cache, "DEVELOPMENT_SET_SHA256", digest)
    assert cache.set_of_record() == path
    other = tmp_path / "other.jsonl"
    other.write_text("two")
    assert cache.set_of_record(other) == other
    replaced = {hashlib.sha256(b"two").hexdigest()}
    monkeypatch.setattr(cache, "REPLACED_SETS", replaced)
    with pytest.raises(ValueError, match="was replaced by sets/judge-development-3"):
        cache.set_of_record(other)


# ── The probe of the paid route ──


@pytest.fixture
def probed(pdf_pair, tmp_path):
    """Asks a route that behaves as ``answer`` says, for less than ``dollars``."""
    (tmp_path / "one.png").write_bytes(b"\x89PNG not really")
    image = simple_case(
        11, rule_prompt="Is it red? {{image}}", values={}, media={"image": "one.png"}
    )
    plain = simple_case(12, values={"answer": "Thank you very much. " * 300})
    cases = [simple_case(13), pdf_pair[1], pdf_pair[0], image, plain]

    def ask(answer, dollars=0.5):
        said = []
        with (
            ScriptedModel(answer) as model,
            ProbeRecorder(
                dollars=dollars,
                ledger=tmp_path / "probe.spent.jsonl",
                upstream=model.address,
                name_runs=True,
            ) as relay,
        ):
            try:
                good = probe(cases, relay, run_judge_case, said.append)
            except BenchmarkHalted as stop:
                good = stop.reason
        return good, said, model, relay.spent

    return ask


VERDICT = '{"explanation": "x", "result": "Pass"}'


def has(request, part):
    return any(
        isinstance(message["content"], list)
        and any(piece["type"] == part for piece in message["content"])
        for message in request["messages"]
    )


@needs_pdf
def test_a_route_that_takes_everything_passes_the_probe(probed):
    seen = []

    def answer(run_id, request):
        again = {**request, "max_tokens": 0}
        cached = 1_500 if again in seen else 0
        seen.append(again)
        return Reply(VERDICT, cached=cached)

    good, said, model, spent = probed(answer)
    assert good is True and 0 < spent < 0.5
    assert len(model.requests) == 6
    assert all(request["temperature"] == 0.2 for request in model.requests)
    assert [has(request, "file") for request in model.requests[:2]] == [True, False]
    assert [has(r, "image_url") for r in model.requests[2:4]] == [True, False]
    told = "\n".join(said)
    assert "PDF (judge-t-" in told and told.count("taken, temperature 0.2") == 3
    assert "1500 of" in told and "input tokens from the cache" in told


@needs_pdf
def test_a_file_that_is_dropped_on_the_way_fails_the_probe(probed, monkeypatch):
    monkeypatch.setattr(scripted_module, "tokens_of", lambda request: 1_000)
    good, said, _, _ = probed(lambda run_id, request: Reply(VERDICT))
    assert good is False
    told = "\n".join(said)
    assert "the PDF seems to be dropped on the way" in told
    assert "the image seems to be dropped on the way" in told
    assert "the route reports no cached tokens" in told


@needs_pdf
@pytest.mark.parametrize("refused", ["temperature", "file"])
def test_a_refusal_is_traced_to_what_is_refused(probed, refused):
    def answer(run_id, request):
        bad = has(request, "file") if refused == "file" else "temperature" in request
        return Reply(status=400) if bad else Reply(VERDICT)

    good, said, _, _ = probed(answer)
    assert good is False
    pdf = "\n".join(said[:3])
    assert "refused (status_400), temperature 0.2" in pdf
    of_temperature = "taken" if refused == "temperature" else "refused (status_400)"
    assert f"without the temperature: {of_temperature}" in pdf
    of_file = "taken" if refused == "file" else "refused (status_400)"
    assert f"without the PDF: {of_file}" in pdf


@needs_pdf
def test_the_probe_never_spends_more_than_its_limit_also_the_next_time(probed):
    """Every reply as long as the probe allows: $0.08, and $0.02 for the second ones."""

    def longest(run_id, request):
        return Reply(VERDICT + " " * (3 * request["max_tokens"] - len(VERDICT) - 8))

    total = []
    for _ in range(4):
        good, _, model, spent = probed(longest)
        total.append(spent)
        assert all(r["max_tokens"] <= 4_000 for r in model.requests)
    assert (good, model.requests) == ("dollar_limit", [])
    assert 0.3 < total[0] <= total[1] <= total[2] == total[3] <= 0.5


def test_the_command_probes_with_a_limit_and_without_a_rehearsal(
    probed, monkeypatch, capsys
):
    asked = []

    def pretend(cases, recorder, run_case):
        asked.append((len(cases), recorder.dollars))
        return False

    monkeypatch.setattr(probe_module, "probe", pretend)
    monkeypatch.setattr(run_module.logging, "disable", lambda level: None)
    monkeypatch.setenv("AGENT_BENCH_UPSTREAM", "http://127.0.0.1:1")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "none")
    folder = Path(os.environ[cache.CACHE_ENV]) / "set.jsonl"
    folder.write_text(json.dumps(simple_case()) + "\n")
    results = folder.with_name("judge.jsonl")
    command = ["--probe", f"--cases={folder}"]
    with pytest.raises(SystemExit):
        run_module.main(command)
    assert "--probe keeps its ledger there" in capsys.readouterr().err
    assert run_module.main([*command, f"--results={results}"]) == 1
    assert asked == [(1, 0.5)]
    ledger = results.with_name("judge.probe.spent.jsonl")
    assert f"Spent: $0.00 of at most $0.50, {ledger}" in capsys.readouterr().out


def test_each_arm_is_read_with_the_reader_of_its_engine(tmp_path, monkeypatch):
    """A verdict quoted before the real one. The old reader takes one of the two; the
    new one says that the reply contradicts itself, and the run asks again."""
    quoted = (
        'At first sight {"explanation": "Rude.", "result": "Fail"}, but on a second '
        'reading: {"explanation": "Polite.", "result": "Pass"}'
    )
    readers = {}
    make_reader = run_module.verdict_reader

    def keep(evaluator):
        name = evaluator._engine.name
        readers[name] = make_reader(evaluator)
        return readers[name]

    monkeypatch.setattr(run_module, "verdict_reader", keep)

    def answer(run_id, request):
        asked = len(request["messages"])
        plain = '{"explanation": "Polite.", "result": "Pass"}'
        return Reply(quoted if asked == 2 else plain)

    lines, _ = run([simple_case()], ["A0", "A1"], None, tmp_path, model_answers=answer)
    old, new = sorted(lines, key=lambda line: line["arm"])
    assert readers["python"](quoted) in ("Pass", "Fail")
    assert readers["python_v2"](quoted) is None
    assert (old["usage"]["calls"], old["engine"]["repairs"]) == (1, 0)
    assert (new["usage"]["calls"], new["engine"]["repairs"]) == (2, 1)
    assert old["answer"] == readers["python"](quoted) and new["answer"] == "Pass"


# ── The runner ──


def flaky(times, reply):
    """The first requests of every run are lost."""
    asked = {}

    def answer(run_id, request):
        asked[run_id] = asked.get(run_id, 0) + 1
        if run_id.endswith("a1") and asked[run_id] <= times:
            return reply
        return Reply('{"explanation": "x", "result": "Pass"}')

    return answer


def test_a_lost_run_is_made_again_and_counted_once(tmp_path):
    cases = [simple_case()]
    script = flaky(99, Reply(status=500))
    lines, _ = run(cases, ["A0", "A1"], None, tmp_path, model_answers=script)
    assert [line["status"] for line in lines] == ["transport", "ok"] * 2
    assert lines[0]["correct"] is None
    arms = build_report(cases, lines)["kinds"]["judge"]["arms"]
    assert arms["A0"]["accuracy"] == 1.0 and arms["A0"]["transport_failures"] == 1


def test_a_retry_inside_the_run_is_seen(tmp_path):
    script = flaky(1, Reply(status=500))
    lines, _ = run([simple_case()], ["A0", "A1"], None, tmp_path, model_answers=script)
    assert [line["status"] for line in lines] == ["ok", "ok"]
    assert all(line["usage"]["retries"] == 1 for line in lines)


def test_an_unusable_verdict_is_a_wrong_answer_and_is_not_asked_again(tmp_path):
    def nonsense(run_id, request):
        return Reply("I would rather not say.")

    lines, _ = run(
        [simple_case()], ["A0", "A1"], None, tmp_path, model_answers=nonsense
    )
    assert [line["status"] for line in lines] == ["no_answer"] * 2
    assert all(line["correct"] is False and line["attempt"] == 1 for line in lines)
    # Each arm asked once more for a proper verdict, in its own way.
    assert [line["engine"]["repairs"] for line in lines] == [1, 1]


def test_a_stopped_run_goes_on_where_it_was(tmp_path):
    cases = [simple_case(number) for number in range(1, 6)]
    calls = []

    def down_later(run_id, request):
        calls.append(run_id)
        if len(calls) > 4:
            return Reply(status=503)
        return Reply('{"explanation": "x", "result": "Pass"}')

    with pytest.raises(BenchmarkHalted, match="upstream_503"):
        run(cases, ["A0", "A1"], None, tmp_path, model_answers=down_later, workers=1)
    kept = load_results(tmp_path / "results.jsonl")
    assert len(kept) == 4 and all(line["status"] == "ok" for line in kept)

    lines, model = run(cases, ["A0", "A1"], reference_answer, tmp_path, workers=1)
    assert len(lines) == 10 and len(model.requests) == 6
    assert len({(line["case_id"], line["arm"]) for line in lines}) == 10


def test_a_killed_run_goes_on_after_its_cut_last_line(tmp_path):
    cases = [simple_case(number) for number in range(1, 4)]
    run(cases, ["A0", "A1"], reference_answer, tmp_path, workers=1)
    path = tmp_path / "results.jsonl"
    path.write_bytes(path.read_bytes()[:-50])
    lines, model = run(cases, ["A0", "A1"], reference_answer, tmp_path, workers=1)
    # Only the run whose line was lost is made again.
    assert len(lines) == 6 and len(model.requests) == 1
    assert len({line["run_id"] for line in lines}) == 6


def test_the_arms_take_turns_at_being_first(tmp_path):
    cases = [simple_case(number) for number in range(1, 5)]
    lines, _ = run(cases, ["A0", "A1"], reference_answer, tmp_path, workers=1)
    assert [line["arm"] for line in lines[::2]] == ["A0", "A1", "A0", "A1"]


def test_results_of_another_build_are_not_continued(tmp_path, monkeypatch):
    run([simple_case()], ["A0"], reference_answer, tmp_path)
    monkeypatch.setattr(runner_module, "build_name", lambda: "changed")
    with pytest.raises(ValueError, match="new results file"):
        run([simple_case()], ["A0"], reference_answer, tmp_path)


def crashing(cases, broken, tmp_path):
    with (
        ScriptedModel(Reader(cases, reference_answer)) as model,
        Recorder(upstream=model.address, name_runs=True) as relay,
    ):
        run_matrix(
            cases,
            ["A0"],
            broken,
            recorder=relay,
            results_path=tmp_path / "r",
            pause_seconds=0,
        )


def test_the_same_crash_twice_stops_the_run_and_is_no_answer(tmp_path):
    def broken(case, arm, tape):
        raise RuntimeError("no database")

    cases = [simple_case(number) for number in range(1, 30)]
    with pytest.raises(
        BenchmarkHalted, match=r"crash RuntimeError at test_judge.py:\d+"
    ):
        crashing(cases, broken, tmp_path)
    assert load_results(tmp_path / "r") == []


def test_one_crash_is_made_again_and_leaves_no_line(tmp_path):
    crashes = iter([RuntimeError("once")])

    def shaky(case, arm, tape):
        if crash := next(crashes, None):
            raise crash
        return run_judge_case(case, arm, tape)

    crashing([simple_case()], shaky, tmp_path)
    (line,) = load_results(tmp_path / "r")
    assert (line["attempt"], line["status"]) == (2, "ok")


def test_broken_code_inside_the_evaluator_is_no_verdict_of_an_arm(
    tmp_path, monkeypatch
):
    from ee.evals.llm.agent_evaluator import evaluator

    def broken(*arguments, **options):
        raise KeyError("half edited")

    monkeypatch.setattr(evaluator.AgentEvaluator, "_build_result", broken)
    with pytest.raises(BenchmarkHalted, match="crash KeyError at test_judge.py"):
        run([simple_case()], ["A0"], reference_answer, tmp_path)
    assert load_results(tmp_path / "results.jsonl") == []


def test_runs_that_never_ask_the_model_stop_the_benchmark(tmp_path):
    def silent(case, arm, tape):
        return Outcome(None, correct=False)

    with pytest.raises(BenchmarkHalted, match="no_model_calls"):
        crashing([simple_case(n) for n in range(1, 30)], silent, tmp_path)


# ── Constructed evidence and sources ──


@pytest.mark.parametrize("depth", DEPTHS)
def test_the_halves_of_a_pair_differ_in_one_line_at_its_depth(depth):
    for number, listing in enumerate(LISTINGS):
        pair = make_pair(random.Random(number), listing, depth)
        same, other = pair.documents
        rows = list(zip(same.split("\n"), other.split("\n"), strict=True))
        assert [row for row in rows if row[0] != row[1]] == [pair.lines]
        assert len(same) == len(other) >= max(6_000, 2 * depth)
        assert same.index(pair.lines[0]) == other.index(pair.lines[1]) == pair.at
        assert depth <= pair.at < depth + 120
        assert same.count(pair.key) == 1
        assert pair.claimed in pair.lines[0] and pair.other in pair.lines[1]


def test_deep_cases_are_balanced_and_made_again_from_the_same_seed():
    def build(seed):
        files = []

        def save(body):
            files.append(body)
            return f"{len(files)}.pdf"

        return deep_cases(random.Random(seed), 2, 1, save), files

    cases, files = build("one")
    assert (cases, files) == build("one") and cases != build("two")[0]
    verdicts = [case["truth"]["value"] for case in cases]
    assert verdicts.count("Pass") == verdicts.count("Fail") == 12
    assert len({case["group"] for case in cases}) == 12
    for number, case in enumerate(cases):
        check_case({"id": f"judge-{number}", **case})


def test_the_pdf_holds_the_whole_text():
    pair = make_pair(random.Random(3), LISTINGS[0], 12_000)
    pages = pypdf.PdfReader(BytesIO(pdf_of(pair.documents[0]))).pages
    text = "\n".join(page.extract_text() for page in pages)
    assert text.split() == pair.documents[0].split()


@pytest.mark.parametrize("arm", ["A0", "A1", pytest.param("A2", marks=needs_engine)])
@pytest.mark.parametrize("written", ["Response 2", "response 2", "  RESPONSE 2 "])
def test_a_choice_is_compared_as_the_product_compares_it(
    arm, written, engine, tmp_path
):
    right = {"type": "choice", "value": ["Response 2"]}
    names = ["Response 1", "Response 2", "About the same"]
    case = simple_case(1, right, output_type="choices", choices=names)
    warm_up([arm])
    (line,), _ = run([case], [arm], lambda case, request: written, tmp_path)
    assert (line["status"], line["answer"]) == ("ok", written)
    assert line["correct"] is True
    if arm == "A2":
        assert line["engine"]["takeover"] is None
        assert line["engine"]["second_look"]["before_correct"] is True


@pytest.mark.parametrize("arm", ["A0", "A1"])
def test_another_choice_is_wrong_however_it_is_written(arm, tmp_path):
    right = {"type": "choice", "value": ["Response 2"]}
    case = simple_case(
        1, right, output_type="choices", choices=["Response 1", "Response 2"]
    )
    (line,), _ = run([case], [arm], lambda case, request: "response 1", tmp_path)
    assert (line["status"], line["correct"]) == ("ok", False)


# ── The evidence, and the rehearsal that a paid run needs ──


def test_a_text_is_found_whole_in_parts_and_inside_json():
    text = 'He said "no".\nPrice: 7 €, C:\\new\\table. ' + " ".join(
        map(str, range(400))
    )
    nested = json.dumps({"a": json.dumps({"b": text})})
    assert missing_from(plain(text), plain(nested)) == 0
    middle = len(text) // 2
    parts = plain(text[middle:]) + "|" + plain(text[:middle])
    assert missing_from(plain(text), parts) == 0
    cut = plain(text[: middle - 100]) + plain(text[middle + 100 :])
    gone = len(plain(text[middle - 100 : middle + 100]))
    assert gone <= missing_from(plain(text), cut) <= gone + 40


def test_an_image_reaches_every_arm_from_the_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(cache.CACHE_ENV, str(tmp_path))
    (tmp_path / "one.png").write_bytes(b"\x89PNG not really")
    serve_media_from_cache()
    case = simple_case(
        rule_prompt="Is it {{color}}? {{image}}",
        values={"color": "red"},
        media={"image": "one.png"},
    )
    lines, model = run([case], ["A0", "A1"], reference_answer, tmp_path)
    for request in model.requests:
        assert "data:image/png;base64," in json.dumps(request["messages"])
    assert [line["facts"]["evidence_was_sent"] for line in lines] == [1, 1]
    assert [line["facts"]["evidence_missed"] for line in lines] == [0, 0]


@pytest.fixture
def pdf_pair(tmp_path, monkeypatch):
    """The two halves of a pair as files: the same words, another document."""
    monkeypatch.setenv(cache.CACHE_ENV, str(tmp_path))
    serve_media_from_cache()

    def save(body):
        name = f"{len(list(tmp_path.glob('*.pdf')))}.pdf"
        (tmp_path / name).write_bytes(body)
        return name

    made = [
        {"id": f"judge-t-{number}", **case}
        for number, case in enumerate(deep_cases(random.Random(1), 0, 1, save))
    ]
    return made[:2]


@needs_pdf
def test_a_pdf_reaches_every_arm_and_tells_the_halves_apart(pdf_pair, tmp_path):
    lines, _ = run(pdf_pair, ["A0", "A1"], reference_answer, tmp_path)
    assert all(line["facts"]["evidence_was_sent"] for line in lines)
    assert not any(line["facts"]["evidence_missed"] for line in lines)
    for arm in ("A0", "A1"):
        seen = {line["facts"]["shown_sha"] for line in lines if line["arm"] == arm}
        assert len(seen) == 2


def test_a_file_that_was_withheld_is_missed(pdf_pair):
    """What today's judge got before #18516: all the words, and not the file."""
    from ee.agent_bench.judge.cache import cache_folder

    case = pdf_pair[0]
    words = case["inputs"]["values"]["statement"]
    body = (cache_folder() / case["inputs"]["media"]["document"]).read_bytes()
    whole = "data:application/pdf;base64," + base64.b64encode(body).decode()

    def facts(file):
        part = {"type": "file", "file": {"file_data": file}}
        content = [{"type": "text", "text": f"Is it so? {words}"}, part]
        request = {"messages": [{"role": "user", "content": content}]}
        return evidence_facts(case, "A1", [SimpleNamespace(request=request)])

    def told(found):
        return found["evidence_was_sent"], found["evidence_missed"]

    assert told(facts(whole)) == (1, 0)
    assert told(facts("[withheld-reference]")) == (0, 1)
    assert told(facts(whole[:-400])) == (0, 1)


def rehearsed(cases, arms, tmp_path):
    lines, _ = run(cases, arms, reference_answer, tmp_path)
    return [{**line, "build": "rehearsal of abc"} for line in lines]


def deep_pair(depth):
    made = deep_cases(random.Random(4), 1, 0, lambda body: "")
    pair = [case for case in made if case["note"]["depth"] == depth]
    return [{"id": f"judge-t-{number}", **case} for number, case in enumerate(pair)]


def test_a_rehearsal_that_showed_everything_lets_a_paid_run_start(tmp_path):
    cases = [*kinds_of_cases()[:4], *deep_pair(500)]
    lines = rehearsed(cases, ["A0", "A1"], tmp_path)
    assert check_rehearsal(cases, lines, ["A0", "A1"], "abc") == []


def test_what_a0_can_never_reach_is_told_and_a1_must_reach_it(tmp_path):
    cases = deep_pair(12_000)
    lines = rehearsed(cases, ["A0", "A1"], tmp_path)
    facts = check_rehearsal(cases, lines, ["A0", "A1"], "abc")
    assert facts == [
        "A0 has no way to reach the evidence of 2 cases of deep_evidence: "
        "judge-t-0, judge-t-1",
        "A0 is sent the same for 2 cases of deep_evidence: judge-t-0, judge-t-1, "
        "with different labels",
    ]
    # The same in an arm that has a way is a fault.
    of_a0 = [line for line in lines if line["arm"] == "A0"]
    as_a1 = [{**line, "arm": "A1"} for line in of_a0]
    with pytest.raises(RehearsalFailed, match="A1 is sent the same") as fault:
        check_rehearsal(cases, as_a1, ["A1"], "abc", name_cases=False)
    assert "judge-t" not in str(fault.value)
    assert "A1 was not sent the evidence of 2 cases" in str(fault.value)


def test_two_cases_that_look_the_same_stop_every_arm(tmp_path):
    cases = [simple_case(1), simple_case(2, {"type": "pass_fail", "value": "Fail"})]
    lines = rehearsed(cases, ["A0", "A1"], tmp_path)
    for arm in ("A0", "A1"):
        with pytest.raises(RehearsalFailed, match=f"{arm} is sent the same for 2"):
            check_rehearsal(cases, lines, [arm], "abc")
    # The same twice with the same label is one case too many, but it can be answered.
    twins = [simple_case(1), simple_case(2)]
    (tmp_path / "results.jsonl").unlink()
    check_rehearsal(twins, rehearsed(twins, ["A0"], tmp_path), ["A0"], "abc")


def test_a_judge_that_stops_reading_fails_the_rehearsal(tmp_path):
    cases = deep_pair(12_000)[:1]
    lazy = lambda run_id, request: Reply('{"explanation": "x", "result": "Pass"}')  # noqa: E731
    lines, _ = run(cases, ["A0", "A1"], None, tmp_path, model_answers=lazy)
    lines = [{**line, "build": "rehearsal of abc"} for line in lines]
    assert all(
        line["facts"]["evidence_missed"] > 0 for line in lines if line["arm"] == "A1"
    )
    with pytest.raises(
        RehearsalFailed, match="A1 was not sent the evidence of 1 cases"
    ):
        check_rehearsal(cases, lines, ["A1"], "abc")


def test_a_rehearsal_of_another_build_or_with_a_case_missing_is_refused(tmp_path):
    cases = kinds_of_cases()[:3]
    lines = rehearsed(cases, ["A0"], tmp_path)
    check_rehearsal(cases, lines, ["A0"], "abc")
    with pytest.raises(RehearsalFailed, match="made on rehearsal of abc, this is abd"):
        check_rehearsal(cases, lines, ["A0"], "abd")
    # Results of a run with the model are no rehearsal either.
    paid = [{**line, "build": "abc"} for line in lines]
    with pytest.raises(RehearsalFailed, match="made on abc"):
        check_rehearsal(cases, paid, ["A0"], "abc")
    with pytest.raises(RehearsalFailed, match="A0 has no finished run of 1 cases"):
        check_rehearsal(cases, lines[1:], ["A0"], "abc")
    with pytest.raises(RehearsalFailed, match="A1 has no finished run of 3 cases"):
        check_rehearsal(cases, lines, ["A0", "A1"], "abc")
    with pytest.raises(BadResults, match="the case has changed"):
        load_results(
            tmp_path / "results.jsonl", cases=[{**c, "licence": "X"} for c in cases]
        )


def test_the_command_starts_no_paid_run_without_its_rehearsal(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(run_module.logging, "disable", lambda level: None)
    monkeypatch.setattr(arms_module, "build_name", lambda **options: "abc")
    monkeypatch.setattr(
        recorder_module.Recorder, "__enter__", lambda self: pytest.fail("would pay")
    )
    cases = kinds_of_cases()[:3]
    folder = tmp_path / "set.jsonl"
    folder.write_text("".join(json.dumps(case) + "\n" for case in cases))
    common = [f"--cases={folder}", "--arms", "A0", "--results"]
    with pytest.raises(SystemExit):
        run_module.main([*common, str(tmp_path / "paid")])
    assert "needs --rehearsal" in capsys.readouterr().err

    rehearsal = tmp_path / "rehearsal.jsonl"
    monkeypatch.undo()
    monkeypatch.setattr(run_module.logging, "disable", lambda level: None)
    monkeypatch.setattr(arms_module, "build_name", lambda **options: "abc")
    assert run_module.main([*common, str(rehearsal), "--rehearse"]) == 0
    assert "shows every arm its evidence" in capsys.readouterr().out
    # Only a part of the set was rehearsed.
    part = tmp_path / "part.jsonl"
    assert run_module.main([*common, str(part), "--rehearse", "--first=2"]) == 3
    monkeypatch.setattr(
        recorder_module.Recorder, "__enter__", lambda self: pytest.fail("would pay")
    )
    paid = [*common, str(tmp_path / "paid"), "--first=1", "--dollars=1", "--rehearsal"]
    assert run_module.main([*paid, str(part)]) == 3
    assert "A0 has no finished run of 1 cases" in capsys.readouterr().err
    monkeypatch.setattr(arms_module, "build_name", lambda **options: "abd")
    assert run_module.main([*paid, str(rehearsal)]) == 3
    # A checkout in which somebody works is no commit.
    monkeypatch.setattr(arms_module, "build_name", lambda **options: "abc+1234567890")
    with pytest.raises(ArmNotAvailable, match="no plain commit"):
        run_module.main([*paid, str(rehearsal)])
    # With all of it in order the run would start.
    monkeypatch.setenv("AGENT_BENCH_UPSTREAM", "http://127.0.0.1:1")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "none")
    monkeypatch.setattr(arms_module, "build_name", lambda **options: "abc")
    with pytest.raises(pytest.fail.Exception, match="would pay"):
        run_module.main([*paid, str(rehearsal)])


@pytest.fixture
def for_money(tmp_path, monkeypatch):
    """The command of a paid run, with a script at the address of the model."""
    monkeypatch.setattr(run_module.logging, "disable", lambda level: None)
    monkeypatch.setattr(arms_module, "build_name", lambda **options: "abc")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "none")
    cases = [
        simple_case(number, values={"answer": f"Thank you {number} times."})
        for number in range(1, 7)
    ]
    folder = tmp_path / "set.jsonl"
    folder.write_text("".join(json.dumps(case) + "\n" for case in cases))
    common = [f"--cases={folder}", "--arms", "A0", "A1"]
    rehearsal = tmp_path / "rehearsal.jsonl"
    assert run_module.main([*common, f"--results={rehearsal}", "--rehearse"]) == 0
    results = tmp_path / "judge.jsonl"

    def go(*more, reply=None):
        # 1,000 tokens of a reply, 2 cents. The request allows 16,384, 33 cents.
        long = '{"explanation": "%s", "result": "Pass"}' % ("very " * 590)
        with ScriptedModel(lambda *_: reply or Reply(long)) as model:
            monkeypatch.setenv("AGENT_BENCH_UPSTREAM", model.address)
            code = run_module.main(
                [
                    *common,
                    f"--results={results}",
                    f"--rehearsal={rehearsal}",
                    "--repeats=2",
                    "--per-minute=100000",
                    *more,
                ]
            )
        return code, model.requests

    go.results, go.ledger = results, tmp_path / "judge.spent.jsonl"
    return go


@pytest.mark.parametrize(
    "given",
    [[], ["--dollars=0"], ["--dollars=-5"], ["--dollars=nan"], ["--dollars=inf"]],
)
def test_a_paid_run_without_a_limit_in_dollars_is_refused(given, for_money, capsys):
    with pytest.raises(SystemExit) as end:
        for_money(*given)
    assert end.value.code == 2 and not for_money.results.exists()
    assert "a run with the model needs --dollars" in capsys.readouterr().err


def test_one_limit_holds_over_arms_repeats_and_restarts(for_money, capsys):
    def booked():
        lines = for_money.ledger.read_text().splitlines()
        return sum(json.loads(line)["usd"] for line in lines)

    asked = []
    for _ in range(2):
        code, requests = for_money("--dollars=0.6")
        asked += requests
        shown = capsys.readouterr()
        assert code == 2 and "Stopped: dollar_limit" in shown.err
        assert f"of at most $0.60, {for_money.ledger}" in shown.out
        assert 0.2 < booked() <= 0.6
    kept = load_results(for_money.results)
    assert 0 < len(kept) < 24
    # With more money the same command goes on, and pays for no run twice.
    code, requests = for_money("--dollars=5")
    asked += requests
    lines = load_results(for_money.results)
    assert code == 0 and lines[: len(kept)] == kept
    assert len({line["run_id"] for line in lines}) == len(lines) == 24
    assert {(line["arm"], line["repeat"]) for line in lines} == {
        (arm, repeat) for arm in ("A0", "A1") for repeat in (0, 1)
    }
    # All that was asked is in the ledger, also what belongs to no finished run.
    in_results = sum(line["usage"]["cost_usd"] for line in lines)
    assert in_results <= booked() + 1e-4 and len(asked) >= 24
    each = in_results / 24
    assert booked() == pytest.approx(len(asked) * each, rel=0.02)


def test_a_route_that_reports_no_usage_ends_the_paid_run_without_a_result(
    for_money, capsys
):
    code, requests = for_money("--dollars=9", reply=Reply(VERDICT, usage=False))
    assert code == 2 and 1 <= len(requests) <= 2
    assert "Stopped: price_unknown" in capsys.readouterr().err
    assert load_results(for_money.results) == []


def test_results_whose_ledger_is_gone_are_not_continued(for_money, capsys):
    for_money("--dollars=1")
    for_money.ledger.unlink()
    with pytest.raises(SystemExit):
        for_money("--dollars=1")
    assert "holds runs, but" in capsys.readouterr().err
    for_money.ledger.write_text("nonsense\n")
    code, requests = for_money("--dollars=1")
    assert (code, requests) == (2, [])
    assert "a line without a price" in capsys.readouterr().err


def test_no_document_can_be_in_both_sets():
    parts = [sources.part_of("ragtruth", str(number)) for number in range(4_000)]
    assert set(parts) == {"development", "sealed"}
    assert parts.count("development") / 4_000 == pytest.approx(0.25, abs=0.03)


def test_a_rejected_label_replaces_one_case_and_moves_no_other(monkeypatch):
    found = [(n % 2, f"goemotions/{n}", n) for n in range(2_000)]

    def draw():
        return sources._draw(found, 20, random.Random("x"), "development")

    first = draw()
    assert len({n % 2 for n in first}) == 2 and sum(n % 2 for n in first) == 10
    monkeypatch.setitem(sources.REJECTED, "goemotions", {str(first[4])})
    second = draw()
    assert first[4] not in second and len(set(first) & set(second)) == 19


def test_a_rejected_case_leaves_the_others_where_they_are_across_classes(monkeypatch):
    """The next case of one class can be a source that another class has taken."""
    found = [((n * 7) % 4, f"goemotions/{n // 3}", n) for n in range(3_000)]

    def draw(**options):
        return sources._draw(found, 40, random.Random("y"), "development", **options)

    first = draw()
    for gone in first:
        with monkeypatch.context() as patch:
            patch.setitem(sources.REJECTED, "goemotions", {str(gone // 3)})
            second = draw()
        (new,) = set(second) - set(first)
        assert set(first) - set(second) == {gone}
        assert (new * 7) % 4 == (gone * 7) % 4
    # And the next cases after a set come from other sources, class by class.
    more = draw(without={f"goemotions/{n // 3}" for n in first})
    assert not {n // 3 for n in more} & {n // 3 for n in first}
    assert [(n * 7) % 4 for n in more] == [(n * 7) % 4 for n in first]


def test_a_class_that_is_used_up_goes_on_with_the_same_label():
    """100 short Pass, 10 short Fail, many long Fail, and no long Pass at all."""

    def name(n):
        return ("short" if n < (200 if n % 2 == 0 else 20) else "long", n % 2 == 0)

    found = [(name(n), f"tau2/{n}", n) for n in range(4_000) if n < 200 or n % 2]
    drawn = sources._draw(found, 30, random.Random("z"), "development")
    assert sorted(n % 2 for n in drawn) == [0] * 10 + [1] * 20
    assert len(set(drawn)) == 30
    # The few short ones are all there, and long ones stand for the rest.
    short = [
        n for n in range(1, 20, 2) if sources.part_of("tau2", str(n)) == "development"
    ]
    assert 0 < len(short) < 10 and set(short) <= set(drawn)
    with pytest.raises(ValueError, match=r"Only \d+ cases of class \('short', True\)"):
        sources._draw(found, 300, random.Random("z"), "development")


def test_a_conversation_keeps_every_word_and_every_tool_result():
    messages = [
        {"role": "assistant", "content": "Hello?"},
        {"role": "user", "content": "Cancel order 7."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "name": "cancel", "arguments": {"order": 7}}],
        },
        {"role": "tool", "id": "c1", "content": "no such order", "error": True},
        {"role": "assistant", "content": "There is no order 7."},
        {"role": "user", "content": "Then never mind."},
    ]
    trace = sources.conversation_trace("x", messages)
    text = json.dumps(trace)
    for message in messages:
        assert (message["content"] or "") in text
    tool = next(span for span in trace["spans"] if span["name"] == "cancel")
    assert (tool["status"], tool["output"]) == ("ERROR", "no such order")
    assert len({span["id"] for span in trace["spans"]}) == len(trace["spans"])


def test_data_may_not_go_into_the_repository(monkeypatch):
    monkeypatch.setenv(cache.CACHE_ENV, str(Path(__file__).parent / "data"))
    with pytest.raises(ValueError, match="outside the repository"):
        cache.cache_folder()
