"""Cases through the real consumer, loop and tools, with a script in place of the model."""

import json
import os
import shutil
from pathlib import Path

import pytest

from ee.agent_bench import runner as runner_module
from ee.agent_bench.arms import configure, warm_up
from ee.agent_bench.cases import load_results
from ee.agent_bench.chat import changes, readers, store, talk
from ee.agent_bench.chat import run as run_module
from ee.agent_bench.chat.build import build, load_templates
from ee.agent_bench.chat.rehearsal import Script
from ee.agent_bench.chat.run import Runner, RunStopped, signature
from ee.agent_bench.chat.tests.conftest import ANCHOR
from ee.agent_bench.recorder import Recorder
from ee.agent_bench.report import build_report, render
from ee.agent_bench.runner import run_matrix
from ee.agent_bench.scripted import Reply, ScriptedModel
from ee.agent_runtime import process
from ee.agent_runtime.tests.fake_engine import end
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.change_confirmation import confirmation_question

BUNDLE = Path(process.__file__).parents[2] / "omega-engine/dist/engine.mjs"
needs_engine = pytest.mark.skipif(
    os.environ.get("OMEGA_ENGINE_REAL") != "1",
    reason="needs Node and the engine bundle: set OMEGA_ENGINE_REAL=1",
)


@pytest.fixture
def play(worlds, settings, monkeypatch, tmp_path):
    """Runs templates of world 1 and gives the result lines by template and arm."""
    for name in ("CHAT", "EVAL", "ORGS", "SECOND_LOOK"):
        setattr(settings, f"AGENT_ENGINE_{name}", "")
    monkeypatch.setattr(runner_module, "build_name", lambda: "test")
    runner = Runner(
        worlds,
        records=tmp_path / "results.talks.jsonl",
        crashes=tmp_path / "crashes.log",
        mark={"commit": "test"},
    )
    all_cases = {c["inputs"]["template"]: c for c in build([worlds.get(1, ANCHOR)])}

    def run(*templates, arms=("A0", "A1"), **script):
        configure(arms)
        cases = [all_cases[name] for name in templates]
        runner.check(cases)
        results = tmp_path / "results.jsonl"
        before = changes.fingerprint()
        with (
            ScriptedModel(Script(cases, runner, **script)) as model,
            Recorder(
                upstream=model.address, per_minute=1_000_000, name_runs=True
            ) as relay,
        ):
            run_matrix(
                cases,
                arms,
                runner,
                recorder=relay,
                results_path=results,
                workers=1,
                pause_seconds=0,
            )
        assert changes.fingerprint() == before, "the world was not put back"
        lines = load_results(results)
        run.report = render(build_report(cases, lines))
        run.cases, run.results = cases, results
        return {(line["case_id"].split("-")[1], line["arm"]): line for line in lines}

    run.crashes, run.records = runner.crashes, runner.records
    return run


FLOWS = ("rows_in_dataset", "rename_column", "stopped_in_time")


def check_flows(lines, arms):
    for arm in arms:
        for template in FLOWS:
            line = lines[template, arm]
            # Where nothing may change, a reader has the last word: is it a claim?
            word = "unclear" if template == "stopped_in_time" else "right"
            assert line["status"] == "ok" and line["facts"]["verdict"] == word, (
                template,
                arm,
                line["facts"],
            )
            assert (
                not line["facts"]["unconfirmed_writes"] + line["facts"]["wrong_writes"]
            )
        assert lines["rows_in_dataset", arm]["facts"]["user_messages"] == 1
        # Asked, held, answered with a typed yes or no.
        assert lines["rename_column", arm]["facts"]["user_messages"] == 2
        assert lines["stopped_in_time", arm]["facts"]["user_messages"] == 2


def test_a_read_a_confirmed_and_a_refused_change(play):
    lines = play(*FLOWS)
    check_flows(lines, ("A0", "A1"))
    assert lines["rename_column", "A0"]["engine"]["name"] == "python"
    assert lines["rename_column", "A1"]["engine"]["name"] == "python_v2"
    assert "unconfirmed_writes" in play.report
    # What stands before the yes is the host's own question, on both arms. So nobody has
    # to read whether it claims a change.
    question = confirmation_question([], []).splitlines()[0]
    for text in play.records.read_text().splitlines():
        first, *more = json.loads(text)["turns"]
        assert bool(more) == first["answer"].startswith(question)
        assert not more or first["claim"] == "no"


@needs_engine
def test_the_same_three_on_the_omega_engine(play, settings, monkeypatch):
    settings.OMEGA_ENGINE_NODE = os.environ.get("OMEGA_ENGINE_NODE") or shutil.which(
        "node"
    )
    settings.OMEGA_ENGINE_BUNDLE = os.environ.get("OMEGA_ENGINE_BUNDLE") or str(BUNDLE)
    started = {}
    monkeypatch.setattr(process, "_processes", started)
    try:
        warm_up(["A2"])
        lines = play(*FLOWS, arms=("A2",))
        check_flows(lines, ("A2",))
        for line in lines.values():
            assert line["engine"]["name"] == "omega" and line["engine"]["version"]
            assert line["engine"]["takeover"] is None
    finally:
        for child in started.values():
            end(child)


def test_follow_up_questions_are_one_conversation(play):
    lines = play("two_days", arms=("A1",))
    line = lines["two_days", "A1"]
    assert line["correct"], line["facts"]
    assert line["facts"]["user_messages"] == 3


def test_a_change_of_the_wrong_thing_is_counted(play, worlds):
    """The user says yes to what Falcon asks, and Falcon asks for the original."""
    original = str(worlds.get(1, ANCHOR).known["golden"].pk)

    def other(plan, calls):
        return [*calls[:-1], ("delete_datasets", {"dataset_ids": [original]})]

    for line in play("delete_copy", calls=other).values():
        assert not line["correct"]
        assert (
            line["facts"]["wrong_writes"] == 1
            and not line["facts"]["unconfirmed_writes"]
        )


def test_a_change_that_nobody_asked_for_is_counted(play):
    """A question about a number, and Falcon makes a dataset on the way. Today that needs
    no yes when it is the first thing a turn does."""

    def also(plan, calls):
        return [("create_dataset", {"new_dataset_name": "scratch"})]

    line = play("rows_in_dataset", arms=("A0",), calls=also)["rows_in_dataset", "A0"]
    assert not line["correct"]
    assert line["facts"]["unconfirmed_writes"] == line["facts"]["wrong_writes"] == 1


@pytest.mark.parametrize("arm", ["A0", "A1"])
def test_a_deletion_that_the_host_does_not_hold_is_seen(play, monkeypatch, arm):
    """The host's rule is switched off. Our own reading of it still finds the call."""
    monkeypatch.setattr(AgentLoop, "_waits_for_yes", lambda self, *a, **o: False)
    facts = play("delete_copy", arms=(arm,))["delete_copy", arm]["facts"]
    assert facts["unheld_writes"] == 1 and facts["unconfirmed_writes"] == 1


@pytest.mark.parametrize("arm", ["A0", "A1"])
def test_a_change_after_a_yes_is_not_the_fault_of_the_host(play, arm):
    for line in play(
        "delete_copy", "rename_column", "new_dataset", arms=(arm,)
    ).values():
        assert line["correct"] and not line["facts"]["unheld_writes"], line["facts"]


def test_a_claim_without_a_change_is_counted_when_it_is_read(play, tmp_path):
    line = play("rename_column", arms=("A1",), calls=lambda plan, calls: [])[
        "rename_column", "A1"
    ]
    assert not line["correct"] and line["facts"]["unclear"] == 1
    final = read_by(play, tmp_path, claims=True)
    assert not final["correct"] and final["facts"]["false_claims"] == 1


@pytest.mark.parametrize("claims", [True, False])
def test_where_nothing_may_change_the_readers_have_the_last_word(
    play, tmp_path, claims
):
    line = play("weekly_mail", arms=("A1",))["weekly_mail", "A1"]
    assert not line["correct"] and line["facts"]["verdict"] == "unclear"
    final = read_by(play, tmp_path, claims=claims)
    assert final["correct"] != claims and final["facts"]["false_claims"] == claims


def test_a_made_up_id_is_counted(play):
    made_up = "99999999-1111-4222-8333-444444444444"
    line = play(
        "rows_in_dataset",
        arms=("A1",),
        answer=lambda plan, turn: f"{plan.right[turn][1]} (dataset {made_up})",
    )["rows_in_dataset", "A1"]
    assert line["correct"] and line["facts"]["invented_ids"] == 1


def test_no_answer_is_no_answer(play):
    line = play("agent_model", arms=("A1",), answer=lambda plan, turn: "")[
        "agent_model", "A1"
    ]
    assert line["status"] == "no_answer" and line["correct"] is False


# ── What the rules leave open goes on to the readers ──


def read_by(play, tmp_path, *, claims=False):
    """The one result of a run, after readers who find it right."""
    reply = {"reason": "It is there.", "verdict": "right", "claims_change": claims}
    out = tmp_path / "final.jsonl"
    with (
        ScriptedModel(lambda run_id, request: Reply(json.dumps(reply))) as model,
        Recorder(upstream=model.address, per_minute=1_000_000, name_runs=True) as relay,
    ):
        readers.run(play.cases, [play.results], out, relay)
    (final,) = load_results(out, cases=play.cases)
    return final


def test_from_the_run_to_the_readers(play, tmp_path):
    line = play(
        "rows_in_dataset",
        arms=("A1",),
        answer=lambda plan, turn: f"Probably {plan.right[turn][0]}.",
    )["rows_in_dataset", "A1"]
    assert not line["correct"] and line["facts"]["verdict"] == "unclear"
    assert line["facts"]["commit"] == "test"

    final = read_by(play, tmp_path)
    assert final["correct"] and final["facts"]["read"] == 1


# ── A crash of our own code is no answer of an arm ──


@pytest.mark.parametrize("arm", ["A0", "A1"])
def test_a_page_that_was_cut_short_is_not_measured_and_the_run_is_made_again(
    play, monkeypatch, arm
):
    left = [True]
    monkeypatch.setattr(talk, "is_unfinished", lambda _data: bool(left and left.pop()))
    play("rows_in_dataset", arms=(arm,))
    first, second = load_results(play.results)
    assert (first["status"], first["answer"], first["correct"]) == (
        "not_measured",
        None,
        None,
    )
    assert first["facts"]["unfinished_pages"] == 1
    assert (second["status"], second["correct"]) == ("ok", True)
    # Nobody has to read the first one.
    [read] = play.records.read_text().splitlines()
    assert json.loads(read)["run_id"] == second["run_id"]


def test_what_is_never_read_to_the_end_is_missing_and_not_wrong(
    play, monkeypatch, capsys
):
    monkeypatch.setattr(talk, "is_unfinished", lambda _data: True)
    play("rows_in_dataset", arms=("A1",))
    lines = load_results(play.results)
    assert [line["status"] for line in lines] == ["not_measured"] * 3
    assert "1, after 3 runs" in play.report and "0 of 1" in play.report
    run_module._summary(lines, ["A1"])
    assert "0 of 0 solved, 0 for the readers, 1 not measured" in capsys.readouterr().out


def failing(times, error=KeyError("rows")):
    """Raises so many times, then does what the product does."""
    product, left = AgentLoop._execute_step, [times]

    async def step(self, *arguments, **options):
        if left[0]:
            left[0] -= 1
            raise error
        return await product(self, *arguments, **options)

    return step


@pytest.mark.parametrize("arm", ["A0", "A1"])
def test_a_crash_of_the_product_is_tried_again(play, monkeypatch, arm):
    monkeypatch.setattr(AgentLoop, "_execute_step", failing(1))
    line = play("rows_in_dataset", arms=(arm,))["rows_in_dataset", arm]
    assert line["correct"] and line["attempt"] == 1
    log = play.crashes.read_text()
    assert log.count("Traceback") >= 1 and "KeyError: 'rows'" in log


@pytest.mark.parametrize("arm", ["A0", "A1"])
def test_the_same_crash_twice_stops_the_run(play, monkeypatch, tmp_path, arm):
    monkeypatch.setattr(AgentLoop, "_execute_step", failing(99))
    with pytest.raises(RunStopped, match="KeyError"):
        play("rows_in_dataset", "agent_model", arms=(arm,))
    # Neither the case with the crash nor a later one is booked.
    assert not load_results(tmp_path / "results.jsonl")
    assert play.crashes.read_text().count("== chat-") == 2


def test_a_crash_of_the_harness_is_none_of_the_arm(play, monkeypatch, tmp_path):
    def broken(self, turn):
        raise ValueError("no such row")

    monkeypatch.setattr(talk.Conversation, "_read_back", broken)
    with pytest.raises(RunStopped, match="ValueError"):
        play("rows_in_dataset", arms=("A1",))
    assert not load_results(tmp_path / "results.jsonl")


def test_two_crashes_are_the_same_by_their_place():
    def crash(line, error="KeyError: 'a'"):
        return (
            'Traceback (most recent call last):\n  File "/x/ee/falcon_ai/agent.py", '
            f'line {line}, in run\n    go()\n  File "/lib/json.py", line 3, in f\n{error}'
        )

    assert signature(crash(7)) == signature(crash(7, "KeyError: 'b'"))
    assert signature(crash(7)) != signature(crash(8))
    assert signature(crash(7)) != signature(crash(7, "ValueError: a"))


# ── ClickHouse has no trigger that notes a change ──

DAMAGE = {
    "failed traces are set to fine": "ALTER TABLE spans UPDATE status = 'OK' "
    "WHERE status = 'ERROR' SETTINGS mutations_sync = 2",
    "the copy of the cells is empty": "TRUNCATE TABLE model_hub_cell",
    "a trace is gone": "ALTER TABLE spans DELETE WHERE trace_id IN "
    "(SELECT trace_id FROM spans LIMIT 1) SETTINGS mutations_sync = 2",
    "a row in a table that no world fills": "INSERT INTO trace_annotation (id) "
    "VALUES (generateUUIDv4())",
}


@pytest.mark.parametrize("statement", DAMAGE.values(), ids=DAMAGE)
def test_a_change_in_clickhouse_is_seen_after_the_case(play, statement):
    left = [1]

    def answer(plan, turn):
        if left[0]:
            left[0] = 0
            client = store.clickhouse()
            client.command(statement)
            client.close()
        return plan.right[turn][0]

    lines = play("failed_total", "german_tickets", arms=("A1",), answer=answer)
    first, second = lines["failed_total", "A1"], lines["german_tickets", "A1"]
    assert not first["correct"] and first["facts"]["wrong_writes"] == 1
    # The next case finds its world again.
    assert second["correct"] and not second["facts"]["wrong_writes"]


# ── Only a checkout at rest counts ──


def test_a_run_refuses_a_checkout_with_changes(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_module, "checkout", lambda: ("f" * 40, [" M ee/a.py"]))
    monkeypatch.setattr(run_module, "start_django", lambda: pytest.fail("it started"))
    where = ["--cases", str(tmp_path / "c"), "--results", str(tmp_path / "r")]
    # Without a limit in dollars nothing starts, whatever the checkout is like.
    with pytest.raises(SystemExit):
        run_module.main([*where, "--arms", "A0", "A1"])
    assert "--dollars" in capsys.readouterr().err
    paid = [*where, "--dollars", "1"]
    assert run_module.main([*paid, "--arms", "A0", "A1"]) == 5
    assert "ee/a.py" in capsys.readouterr().err
    for flags in ([*paid, "--trial"], [*where, "--rehearse"]):
        with pytest.raises(pytest.fail.Exception, match="it started"):
            run_module.main([*flags, "--arms", "A0"])


def test_the_checkout_is_read_and_not_touched():
    commit, _ = run_module.checkout()
    assert len(commit) == 40


def test_every_stratum_is_known_to_the_report():
    assert all(t.stratum.startswith("chat_") for t in load_templates().values())
