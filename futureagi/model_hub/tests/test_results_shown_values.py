"""What a results cell shows: a long output as text, and the labels picked."""

import json
from types import SimpleNamespace

import pytest

from model_hub.models.choices import CellStatus
from model_hub.models.experiments import ExperimentRunItem
from model_hub.services import experiment_run_writes, results_grid
from model_hub.services.dataset_preview_promote import _normalize_score_ref
from model_hub.services.external_run_evaluations import StoredEvaluationRunner
from model_hub.services.native_eval_score_sync import _build_score_ref
from model_hub.services.results_grid import (
    assessed_scores,
    result_cell,
    trial_record,
)
from model_hub.tests import test_native_run_binding as native_helpers
from model_hub.tests import test_recorded_score_reasons as recorded
from model_hub.tests import test_results_launch_reads as reads
from model_hub.views.eval_runner import NativeEvaluationRunner

native_world = native_helpers.native_world

METRIC = "33333333-3333-4333-8333-333333333333"
VERSION = "44444444-4444-4444-8444-444444444444"
PIN = {"metric_id": METRIC, "evaluator_version_id": VERSION}
BINDINGS = {METRIC: {**PIN, "output_type_normalized": "deterministic"}}
SCORES = {"Polite": 1, "Slow": 0}
TRACE = "0af7651916cd43dd8448eb211c80319c"
LONG = 'He said "yes".\n' * 1000
CUT = LONG[:4096] + "…"


# ── Outputs ──────────────────────────────────────────────────────────────────


def grid_output(value):
    return results_grid.grid_output(value)


@pytest.mark.parametrize(
    "value",
    ["short", "", 'a "quoted"\nline', {"response": "ok"}, {"a": 1, "b": "x"}, [1], 0],
)
def test_a_short_output_is_sent_as_stored(value):
    shown, cut, _ = grid_output(value)
    assert shown == value and cut is False


def test_no_output_stays_no_output():
    assert grid_output(None) == (None, False, 0)


def test_a_long_text_is_cut_as_text():
    shown, cut, size = grid_output(LONG)
    assert cut is True and size == len(LONG)
    assert shown == CUT


def test_an_agents_long_answer_keeps_its_port():
    shown, cut, _ = grid_output({"response": LONG})
    assert cut is True
    assert shown == {"response": CUT}


def test_other_scripts_are_counted_and_cut_as_written():
    # 1000 characters are 3000 bytes: they fit, and used to be cut at 700.
    assert grid_output("こ" * 1000) == ("こ" * 1000, False, 3000)
    shown, cut, _ = grid_output("こ" * 2000)
    assert cut is True and shown == "こ" * 1365 + "…"


def test_any_other_long_value_is_cut_as_its_json():
    shown, cut, _ = grid_output({"a": "ह" * 3000, "b": 1})
    assert cut is True
    assert shown.startswith('{"a":"हहह') and shown.endswith("…")


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_the_grid_reads_a_long_output_as_text_and_the_row_in_full(
    auth_client, organization, workspace, user
):
    dataset, version, examples = reads.seed(organization, workspace, user, 2)
    run = reads.run_for(version, examples)
    stored = {}
    for example, output in zip(examples, (LONG, {"response": LONG}), strict=True):
        item = reads.record(run, example)
        ExperimentRunItem.no_workspace_objects.filter(pk=item.pk).update(output=output)
        stored[str(example.example_id)] = output
    query = {"runs": str(run.id), "baseline": "none"}
    grid = reads.result(reads.read(auth_client, dataset, **query))
    for row in grid["rows"]:
        cell = row["results"][str(run.id)]
        whole = stored[row["example_id"]]
        assert cell["output"] == (CUT if whole == LONG else {"response": CUT})
        assert cell["output_truncated"] is True
        full = reads.result(
            reads.read(
                auth_client, dataset, **query, example_id=row["example_id"], full=True
            )
        )
        assert full["rows"][0]["results"][str(run.id)]["output"] == whole


# ── The labels an evaluator picked ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"score": 0.5, "choices": ["Polite", "Slow"]}, "Polite, Slow"),
        ({"score": 1, "choice": "Polite"}, "Polite"),
        (json.dumps({"score": 0.5, "choices": ["Polite", "Slow"]}), "Polite, Slow"),
        ({"score": 1, "choice": "a\x00b\ud800"}, "ab?"),
        ({"score": 1, "choices": ["x" * 5000]}, "x" * 1000),
        ({"score": 0, "choices": []}, None),
        ({"score": 0, "choice": None}, None),
        ({"score": 0.4}, None),
        ("Passed", None),
        ("0.5", None),
        (0.5, None),
        (None, None),
    ],
)
def test_the_labels_a_score_keeps(value, expected):
    kept = experiment_run_writes.picked_labels(value)
    assert kept == ({"display": expected} if expected else {})


def test_every_runner_of_recorded_runs_keeps_the_labels():
    value = {"score": 0.5, "choices": ["Polite", "Slow"]}
    synced = _build_score_ref(
        pin=PIN,
        value=json.dumps(value),
        response={"reason": "r"},
        status=CellStatus.PASS.value,
        choice_scores=SCORES,
    )
    promoted = _normalize_score_ref(
        PIN, {"reason": "r"}, CellStatus.PASS.value, value, SCORES
    )
    runner = SimpleNamespace(
        _pair=PIN,
        dataset=SimpleNamespace(id=1),
        user_eval_metric=SimpleNamespace(config={"mapping": {}}),
        _process_eval_result=lambda row, mappings: (
            {"reason": "r"},
            CellStatus.PASS.value,
            value,
        ),
        _effective_choice_scores=lambda: SCORES,
    )
    item = SimpleNamespace(id=1, input={}, expected=None, output="x")
    stored = StoredEvaluationRunner.evaluate(runner, item)
    for ref in (synced, promoted, stored):
        assert (ref["status"], ref["value"]) == ("assessed", 0.5)
        assert ref["display"] == "Polite, Slow"


def test_an_endpoint_runs_score_keeps_the_labels_and_can_be_sent_again(monkeypatch):
    from model_hub.services import http_experiment_source as source
    from model_hub.services import http_run_recording as recording

    context = {"experiment_id": 1, "source_id": 2, "admission_id": 3}
    run = SimpleNamespace(
        evaluator_versions=[{**PIN, "explicit_pin": True}],
        metadata={"native_identity": {}},
    )
    evidence = {"evaluations": {}}
    item = SimpleNamespace(
        status="running",
        metadata={recording._RUN_KEY: {"http": evidence}},
        save=lambda **fields: None,
    )
    experiment = SimpleNamespace(dataset=None)
    row = SimpleNamespace(pk=4)
    monkeypatch.setattr(
        source, "_http_execution", lambda *ids: (experiment, 0, row, 0, None)
    )
    binding = SimpleNamespace(snapshot=None)
    for name, answer in {
        "_bound": (binding, run, None),
        "native_workspace": None,
        "native_evaluator_pins": None,
        "_claimed_item": item,
        "_seal": None,
    }.items():
        monkeypatch.setattr(recording, name, lambda *a, _r=answer, **k: _r)
    runner = SimpleNamespace(
        source_configs={"http_context": context},
        user_eval_metric_id=METRIC,
        user_eval_metric=SimpleNamespace(pinned_version_id=VERSION),
        _resolved_version=SimpleNamespace(pk=VERSION),
        _effective_choice_scores=lambda: SCORES,
    )
    value = {"score": 0.5, "choices": ["Polite", "Slow"]}
    for _ in range(2):
        recording.record_http_evaluation(
            runner, row, {"reason": "r"}, value, CellStatus.PASS.value
        )
    stored = item.metadata[recording._RUN_KEY]["http"]["evaluations"][METRIC]
    assert (stored["value"], stored["display"]) == (0.5, "Polite, Slow")


def score_ref(value=0.5, **extra):
    return {**PIN, "status": "assessed", "value": value, **extra}


def tries(*refs, status="completed"):
    run = SimpleNamespace(status="completed")
    return [
        trial_record(
            SimpleNamespace(
                id=number,
                metadata={},
                error=None,
                status=status,
                score_refs=[ref],
                output="echo",
                cost=None,
                latency_ms=1,
                token_usage=None,
                trace_id=None,
            ),
            number,
            run,
            BINDINGS,
        )
        for number, ref in enumerate(refs, 1)
    ]


def test_a_cell_names_the_labels_its_tries_agree_on():
    both = score_ref(display="Polite, Slow")
    assert result_cell(tries(both))["scores"][METRIC]["display"] == "Polite, Slow"
    assert result_cell(tries(both, both))["scores"][METRIC]["display"] == "Polite, Slow"
    mixed = result_cell(tries(both, score_ref(1, display="Polite")))
    assert "display" not in mixed["scores"][METRIC]
    each = [trial["scores"][METRIC]["display"] for trial in mixed["trials_detail"]]
    assert each == ["Polite, Slow", "Polite"]


def test_a_score_recorded_before_labels_were_kept_reads_as_before():
    (trial,) = tries(score_ref())
    assert set(trial["scores"][METRIC]) == {
        "value",
        "status",
        "passed",
        "evaluator_version_id",
        "explanation",
        "reason",
    }
    assert "display" not in result_cell([trial])["scores"][METRIC]
    # One old try and one new one: nothing says the old one picked the same.
    old_and_new = result_cell(tries(score_ref(), score_ref(display="Polite, Slow")))
    assert "display" not in old_and_new["scores"][METRIC]


def test_a_failed_try_shows_no_label():
    (trial,) = tries(score_ref(display="Polite"), status="failed")
    assert trial["scores"][METRIC]["value"] is None
    assert "display" not in trial["scores"][METRIC]


def test_a_score_carries_its_evaluators_own_trace_when_it_has_one():
    scores = assessed_scores([score_ref(trace_id=TRACE)], BINDINGS)
    # The form the trace view looks a trace up in.
    assert scores[METRIC]["eval_trace_id"] == "0af76519-16cd-43dd-8448-eb211c80319c"
    for empty in (None, "", " "):
        without = assessed_scores([score_ref(trace_id=empty)], BINDINGS)
        assert "eval_trace_id" not in without[METRIC]


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_a_prompt_runs_picked_labels_reach_the_grid_and_the_row(
    native_world, auth_client, monkeypatch
):
    monkeypatch.setattr(
        NativeEvaluationRunner, "_effective_choice_scores", lambda self: SCORES
    )
    run, link, key, outcome = recorded.scored(
        native_world,
        monkeypatch,
        {"reason": "Kind, but late."},
        value={"score": 0.5, "choices": ["Polite", "Slow"]},
    )
    assert (outcome["value"], outcome["display"]) == (0.5, "Polite, Slow")
    item = recorded.finish(native_world, run, link, outcome)
    assert item.score_refs[0]["display"] == "Polite, Slow"
    example = str(item.example_id)
    listed = recorded.page(auth_client, native_world, run)[example]
    assert listed["scores"][key]["value"] == 0.5
    assert listed["scores"][key]["display"] == "Polite, Slow"
    whole = recorded.page(
        auth_client, native_world, run, example_id=example, full=True
    )[example]
    assert whole["trials_detail"][0]["scores"][key]["display"] == "Polite, Slow"
