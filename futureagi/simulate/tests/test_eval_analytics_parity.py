"""Every analytics surface grades each stored evaluation cell as run results do.

The eval summary, the KPI evaluation averages, SDK analytics and the execution
aggregate (through both of its callers) are compared with run results on the
same rows. Numbers come from ``build_run_analytics`` for live configs and
harness columns, and from the scan port of the read model's config-less score
for any other key. Label distributions, key names and shapes are display
contracts and are asserted as literal values.
"""

import json
from datetime import timedelta
from itertools import zip_longest
from typing import Any

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import CallExecution, Scenarios, SimulateEvalConfig, TestExecution
from simulate.models.run_test import RunTest
from simulate.serializers.response.run_test_evals import EvalSummaryResponseSerializer
from simulate.services.eval_analytics import kpi_eval_rows
from simulate.services.run_results_v3_queries import build_run_analytics
from simulate.services.run_results_v3_scan import _EvalScore, _loads
from simulate.services.run_results_v3_scoring import (
    judge_stored_eval,
    live_eval_specs,
    resolve_eval_scoring_spec,
)
from simulate.tests.eval_corpus import (
    _ABSENT,
    CORPUS_OUTPUT_TYPES,
    CORPUS_SPECS,
    _corpus_entries,
    corpus_id,
)
from simulate.utils.agent_optimiser import prepare_simulation_analysis_input
from simulate.utils.test_execution import (
    calculate_aggregate_metrics,
    get_test_execution_results,
)

pytestmark = [pytest.mark.integration, pytest.mark.api]

KPI_URL = "/simulate/test-executions/{}/kpis/"
SUMMARY_URL = "/simulate/run-tests/{}/eval-summary/"
SDK_URL = "/sdk/api/v1/simulation/analytics/"
# System metrics every aggregate carries, whatever its evaluations hold.
SYSTEM_METRICS = {"total_calls", "success_rate", "calls_attempted", "failed_calls"}


@pytest.fixture
def make_run(db, organization, workspace):
    """A new run test with one completed execution and a scenario for its calls."""

    def make(name: str = "Parity run") -> tuple[TestExecution, Scenarios]:
        run_test = RunTest.objects.create(
            name=name, organization=organization, workspace=workspace
        )
        execution = TestExecution.objects.create(
            run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
        )
        scenario = Scenarios.objects.create(
            name=f"{name} scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        return execution, scenario

    return make


@pytest.fixture
def run(make_run):
    return make_run()


@pytest.fixture
def sdk_client(api_client, organization, user):
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key="eval_parity_api_key",
        secret_key="eval_parity_secret_key",
        name="Eval parity key",
        enabled=True,
        type="user",
    )
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return api_client


def _config(execution, organization, name, *, binding=None, **template):
    eval_template = EvalTemplate.objects.create(
        name=name, organization=organization, **template
    )
    return SimulateEvalConfig.objects.create(
        name=name,
        run_test=execution.run_test,
        eval_template=eval_template,
        config=binding or {},
    )


def _cell(output, output_type, *, status="completed", **extra) -> dict[str, Any]:
    return {"status": status, "output": output, "output_type": output_type, **extra}


def _calls(execution, scenario, *outputs) -> list[CallExecution]:
    """One completed call per ``eval_outputs`` value."""
    return CallExecution.objects.bulk_create(
        CallExecution(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs=eval_outputs,
        )
        for eval_outputs in outputs
    )


def _summary(client, execution) -> list[dict[str, Any]]:
    response = client.get(
        SUMMARY_URL.format(execution.run_test_id),
        {"execution_id": str(execution.id)},
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _summary_bindings(summary) -> dict[str, tuple[dict, dict]]:
    return {
        binding["id"]: (template, binding)
        for template in summary
        for binding in template["result"]
    }


def _only_binding(summary) -> tuple[dict, dict]:
    (template,) = summary
    (binding,) = template["result"]
    return template, binding


def _kpis(client, execution) -> dict[str, Any]:
    response = client.get(KPI_URL.format(execution.id))
    assert response.status_code == 200, response.content
    return response.json()


def _sdk(client, execution) -> dict[str, Any]:
    response = client.get(
        SDK_URL, {"execution_id": str(execution.id), "summary": "false"}
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _aggregate(execution) -> dict[str, Any]:
    return calculate_aggregate_metrics(
        CallExecution.objects.filter(test_execution=execution),
        live_evals=live_eval_specs(execution.run_test_id),
    )


def _run_results(execution) -> dict[str, dict[str, Any]]:
    return {
        figures["id"]: figures
        for figures in build_run_analytics(execution)["evaluations"]
    }


def _scan_mean(execution, key) -> float | None:
    """The read model's config-less score, scan port, averaged over the cells.

    Each call's outputs are read back as the scan reads stored JSON text."""
    score = _EvalScore(key, None)
    values = [
        value
        for eval_outputs in CallExecution.objects.filter(
            test_execution=execution
        ).values_list("eval_outputs", flat=True)
        if (value := score(_loads(json.dumps(eval_outputs)))) is not None
    ]
    return sum(values) / len(values) if values else None


def _field(name) -> str:
    return f"avg_{name.lower().replace(' ', '_')}"


def _assert_percent(actual, mean, places, label) -> None:
    """``actual`` is the unrounded ``mean`` times 100, within the surface's rounding."""
    if mean is None:
        assert actual is None, label
    else:
        tolerance = 0.5 * 10**-places + 1e-9
        assert actual == pytest.approx(mean * 100, abs=tolerance), label


# --- T1 --------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("output_type", CORPUS_OUTPUT_TYPES, ids=corpus_id)
def test_every_stored_shape_grades_like_run_results(
    auth_client, sdk_client, run, organization, output_type
):
    execution, scenario = run
    configs = [
        _config(execution, organization, name, **dict(template))
        for name, template in CORPUS_SPECS
    ]
    eval_ids = [str(config.id) for config in configs]
    entries = _corpus_entries(output_type)
    first = eval_ids[0]
    # Call shapes whose eval_outputs is not an object.
    outputs: list[Any] = [None, {}, [], "text", [first], first, 3]
    for index, entry in enumerate(entries):
        cells = dict.fromkeys(eval_ids, entry)
        # Config-less keys: harness columns in run results, because some of
        # their cells carry the harness source marker.
        cells["native"] = entries[(index * 7 + 3) % len(entries)]
        cells["loose"] = entries[(index * 11 + 5) % len(entries)]
        outputs.append(cells)
    _calls(execution, scenario, *outputs)

    oracle = _run_results(execution)
    summary = _summary_bindings(_summary(auth_client, execution))
    kpis = _kpis(auth_client, execution)
    sdk = _sdk(sdk_client, execution)["eval_averages"]
    aggregate = _aggregate(execution)
    assert aggregate["total_calls"] == len(outputs)
    assert SYSTEM_METRICS <= set(aggregate)

    for config in configs:
        eval_id = str(config.id)
        figures = oracle[eval_id]
        mean = figures["average_score"]
        template, binding = summary[eval_id]
        family = template["output_type"]
        if family == "Pass/Fail":
            assert binding["output"]["pass_count"] == figures["passed"], eval_id
            assert binding["output"]["fail_count"] == figures["failed"], eval_id
            assert binding["total_cells"] == figures["measured"], eval_id
            assert template["total_pass_rate"] == figures["pass_rate"], eval_id
        elif family == "score":
            assert binding["total_cells"] == figures["measured"], eval_id
            _assert_percent(binding["avg_score"], mean, 2, eval_id)
            _assert_percent(template["total_avg"], mean, 2, eval_id)
        else:
            assert family == "choices", eval_id
            _assert_percent(binding["avg_score"], mean, 2, eval_id)

        key = _field(config.name)
        if mean is None:
            if family == "choices":
                # Nothing graded: a choices binding lists its labels only.
                assert key not in kpis and key not in sdk, key
            else:
                assert kpis[key] is None, key
                # SDK eval_averages reports an unmeasured scalar as None.
                assert sdk[key] is None, key
            assert key not in aggregate, key
        else:
            for value in (kpis[key], sdk[key], aggregate[key]):
                _assert_percent(value, mean, 1, key)

    for key in ("native", "loose"):
        field = f"avg_metric_{key}"
        if output_type is _ABSENT:
            # A config-less key with no stored output_type is not listed, while
            # run results list it as a harness column.
            assert key in oracle
            assert field not in kpis and field not in sdk and field not in aggregate
            continue
        mean = oracle[key]["average_score"]
        if mean is None:
            assert kpis[field] is None and sdk[field] is None, field
            assert field not in aggregate, field
        else:
            for value in (kpis[field], sdk[field], aggregate[field]):
                _assert_percent(value, mean, 1, field)


# --- T2 --------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["valid", "invalid", "percent_threshold"])
def test_raw_verdict_follows_threshold_validity(
    auth_client, sdk_client, run, organization, case
):
    execution, scenario = run
    if case == "percent_threshold":
        config = _config(
            execution,
            organization,
            "Coverage",
            binding={"pass_threshold": 70},
            output_type_normalized="percentage",
        )
        cells = [_cell(0.8, "score"), _cell(0.6, "score")]
    else:
        config = _config(
            execution,
            organization,
            "Gate",
            binding={"pass_threshold": True} if case == "invalid" else None,
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
        )
        # A raw verdict, then a final one.
        cells = [_cell("Pass", "Pass/Fail"), _cell("Failed", "Pass/Fail")]
    eval_id = str(config.id)
    _calls(execution, scenario, *({eval_id: cell} for cell in cells))

    figures = _run_results(execution)[eval_id]
    template, binding = _only_binding(_summary(auth_client, execution))
    kpis = _kpis(auth_client, execution)
    sdk = _sdk(sdk_client, execution)["eval_averages"]
    aggregate = _aggregate(execution)
    key = _field(config.name)

    if case == "percent_threshold":
        # 70 is outside [0, 1], so no raw score is graded on any surface.
        assert (figures["average_score"], figures["measured"]) == (None, 0)
        assert (binding["total_cells"], binding["avg_score"]) == (0, None)
        assert binding["output"] == {}
        assert template["total_avg"] is None
        assert kpis[key] is None
        assert sdk[key] is None
        assert key not in aggregate
        assert aggregate["total_calls"] == 2
        assert SYSTEM_METRICS <= set(aggregate)
        return

    expected = 50.0 if case == "valid" else 0.0
    assert figures["pass_rate"] == expected
    assert binding["output"]["pass"] == expected
    assert template["total_pass_rate"] == expected
    assert kpis[key] == expected
    assert sdk[key] == expected
    assert aggregate[key] == expected


# --- T3 --------------------------------------------------------------------

UNMEASURED_CASES = {
    "skipped pass": ([("skipped", "Passed"), ("completed", "Failed")], 0.0),
    "skipped fail": ([("skipped", "Failed"), ("completed", "Passed")], 100.0),
    # The read model trims spaces only, so this status reads as measured.
    "padded skip": ([("skipped ", "Passed"), ("completed", "Failed")], 50.0),
}


def _gate_value(surface, execution, auth_client, sdk_client):
    if surface == "summary":
        template, binding = _only_binding(_summary(auth_client, execution))
        assert binding["output"]["pass"] == template["total_pass_rate"]
        return template["total_pass_rate"]
    if surface == "kpi":
        return _kpis(auth_client, execution)["avg_gate"]
    if surface == "sdk":
        return _sdk(sdk_client, execution)["eval_averages"]["avg_gate"]
    if surface == "aggregate":
        result = get_test_execution_results(execution.id)
        assert "error" not in result
        return result["aggregate_metrics"]["avg_gate"]
    prepared = prepare_simulation_analysis_input(str(execution.id))
    assert prepared is not None
    return prepared["aggregate_metrics"]["avg_gate"]


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["summary", "kpi", "sdk", "aggregate", "optimiser"])
def test_unmeasured_status_adds_nothing(
    auth_client, sdk_client, make_run, organization, surface
):
    for case, (cells, expected) in UNMEASURED_CASES.items():
        execution, scenario = make_run(case)
        config = _config(
            execution,
            organization,
            "Gate",
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
        )
        eval_id = str(config.id)
        _calls(
            execution,
            scenario,
            *(
                {eval_id: _cell(output, "Pass/Fail", status=status)}
                for status, output in cells
            ),
        )
        figures = _run_results(execution)[eval_id]
        assert figures["pass_rate"] == expected, case
        assert _gate_value(surface, execution, auth_client, sdk_client) == expected
        if case == "padded skip":
            # The per-call cell trims every whitespace, so it reads the same
            # status as skipped: analytics and the call rows differ here.
            spec = resolve_eval_scoring_spec(config)
            (padded,) = [
                call.eval_outputs[eval_id]
                for call in CallExecution.objects.filter(test_execution=execution)
                if call.eval_outputs[eval_id]["status"] == "skipped "
            ]
            assert judge_stored_eval(padded, spec).outcome is None


# --- T4 --------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("order", ["score_first", "choices_first"])
def test_empty_selection_keeps_the_measured_score(
    auth_client, run, organization, order
):
    execution, scenario = run
    config = _config(
        execution,
        organization,
        "Rating",
        output_type_normalized="deterministic",
        pass_threshold=0.5,
    )
    eval_id = str(config.id)
    cells = [
        _cell(0.8, "score"),
        _cell({"choices": []}, "choices"),
        _cell([], "choices"),
    ]
    if order == "choices_first":
        cells = cells[1:] + cells[:1]
    _calls(execution, scenario, *({eval_id: cell} for cell in cells))

    mean = _run_results(execution)[eval_id]["average_score"]
    assert mean == pytest.approx(0.8)
    template, binding = _only_binding(_summary(auth_client, execution))
    _assert_percent(binding["avg_score"], mean, 2, "summary")
    # No label is made up from an empty selection.
    assert (binding["total_cells"], binding["output"]) == (0, {})
    assert template["total_choices_avg"] is None
    kpis = _kpis(auth_client, execution)
    _assert_percent(kpis["avg_rating"], mean, 1, "kpi")
    assert "rating" not in kpis


# --- T5 --------------------------------------------------------------------


@pytest.mark.django_db
def test_kpi_accepts_config_less_keys_that_are_not_ids(auth_client, run):
    execution, scenario = run
    _calls(
        execution,
        scenario,
        {"tone-check": _cell("warm", "choices", name="Tone check")},
        {"tone-check": _cell(3, "choices", status="skipped", name="Tone check")},
    )

    response = auth_client.get(KPI_URL.format(execution.id))

    assert response.status_code == 200, response.content
    data = response.json()
    assert data["tone_check"] == {"warm": 1, "choices": ["warm"]}
    # The skipped number is not graded, and the measured label is not a score,
    # so the read model grades nothing and no average is listed.
    assert _scan_mean(execution, "tone-check") is None
    assert "avg_tone_check" not in data


# --- T6 --------------------------------------------------------------------


@pytest.mark.django_db
def test_kpi_choice_labels_come_from_this_run_tests_configs(auth_client, run):
    execution, scenario = run
    other_organization = Organization.objects.create(name="Other organization")
    other_run_test = RunTest.objects.create(
        name="Other run", organization=other_organization, workspace=None
    )
    other_config = SimulateEvalConfig.objects.create(
        name="Mood",
        run_test=other_run_test,
        eval_template=EvalTemplate.objects.create(
            name="Mood", organization=other_organization, config={}
        ),
        config={"run_config": {"choices": ["Hidden A", "Hidden B"]}},
    )
    _calls(
        execution,
        scenario,
        {str(other_config.id): _cell("calm", "choices", name="Mood")},
    )

    data = _kpis(auth_client, execution)

    assert data["mood"] == {"calm": 1, "choices": ["calm"]}


# --- T7 --------------------------------------------------------------------


@pytest.mark.django_db
def test_kpi_error_body_is_fixed_text(auth_client, run, monkeypatch, capsys):
    execution, _scenario = run
    marker = "kpi-detail-7f3a9c"

    def fail(*args, **kwargs):
        raise RuntimeError(marker)

    monkeypatch.setattr("simulate.views.run_test.get_kpi_metrics_query", fail)
    with capture_logs() as logs:
        response = auth_client.get(KPI_URL.format(execution.id))

    assert response.status_code == 500
    assert marker not in response.content.decode()
    assert marker not in repr(logs)
    assert marker not in capsys.readouterr().err
    assert any(entry.get("error_type") == "RuntimeError" for entry in logs)


# --- T8 --------------------------------------------------------------------


@pytest.mark.django_db
def test_binding_with_only_unmeasured_cells_keeps_its_typed_shape(
    auth_client, run, organization
):
    execution, scenario = run
    config = _config(
        execution,
        organization,
        "Gate",
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )
    eval_id = str(config.id)
    _calls(
        execution,
        scenario,
        {eval_id: _cell(None, "Pass/Fail", status="failed")},
        {eval_id: _cell(None, "Pass/Fail", status="skipped")},
    )

    template, binding = _only_binding(_summary(auth_client, execution))

    assert binding["total_cells"] == 0
    assert binding["output"] == {
        "pass": None,
        "fail": None,
        "pass_count": 0,
        "fail_count": 0,
        "not_applicable_count": 0,
        "inconclusive_count": 0,
    }
    assert template["total_pass_rate"] is None


# --- T9 --------------------------------------------------------------------


@pytest.mark.django_db
def test_aggregate_uses_binding_settings_for_both_callers(
    run, organization, monkeypatch
):
    execution, scenario = run
    reversed_score = str(
        _config(
            execution,
            organization,
            "Reversed",
            binding={"pass_threshold": 0.5, "reverse_output": True},
            output_type_normalized="percentage",
        ).id
    )
    safety = str(
        _config(
            execution,
            organization,
            "Safety",
            output_type_normalized="deterministic",
            pass_threshold=0.5,
            choice_scores={"safe": 1.0, "unsafe": 0.0},
        ).id
    )
    gate = str(
        _config(
            execution,
            organization,
            "Gate",
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
        ).id
    )
    _calls(
        execution,
        scenario,
        {
            reversed_score: _cell(0.9, "score"),
            safety: _cell("safe", "choices"),
            gate: _cell("Passed", "Pass/Fail", status="skipped"),
        },
        {
            safety: _cell("safe", "choices"),
            gate: _cell(None, "Pass/Fail", status="failed"),
        },
        {safety: _cell("unsafe", "choices")},
    )
    safety_mean = _run_results(execution)[safety]["average_score"]
    assert safety_mean == pytest.approx(2 / 3)

    results = get_test_execution_results(execution.id)
    assert "error" not in results
    prepared = prepare_simulation_analysis_input(str(execution.id))
    assert prepared is not None
    for aggregate in (results["aggregate_metrics"], prepared["aggregate_metrics"]):
        assert aggregate["avg_reversed"] == 10.0
        assert aggregate["avg_safety"] == round(safety_mean * 100, 1) == 66.7
        # Only unmeasured cells: no field, and the system metrics stay.
        assert "avg_gate" not in aggregate
        assert aggregate["total_calls"] == 3
        assert SYSTEM_METRICS <= set(aggregate)

    marker = "aggregate-detail-41c2"

    def fail(*args, **kwargs):
        raise RuntimeError(marker)

    monkeypatch.setattr(
        "simulate.utils.test_execution.CallExecutionDetailSerializer", fail
    )
    with capture_logs() as logs:
        failed = get_test_execution_results(execution.id)

    assert failed == {"error": "Failed to retrieve test execution results."}
    assert marker not in repr(logs)
    assert any(entry.get("error_type") == "RuntimeError" for entry in logs)


# --- T12 -------------------------------------------------------------------


def _two_bindings(execution, scenario, organization, template_fields, first, second):
    template = EvalTemplate.objects.create(
        name="Pooled", organization=organization, **template_fields
    )
    configs = [
        SimulateEvalConfig.objects.create(
            name=name, run_test=execution.run_test, eval_template=template
        )
        for name in ("First", "Second")
    ]
    ids = [str(config.id) for config in configs]
    _calls(
        execution,
        scenario,
        *(
            {
                eval_id: cell
                for eval_id, cell in zip(ids, pair, strict=True)
                if cell is not None
            }
            for pair in zip_longest(first, second)
        ),
    )
    return ids


TOTALS_TEMPLATES = {
    "pass_fail": {"output_type_normalized": "pass_fail", "pass_threshold": 0.5},
    "score": {"output_type_normalized": "percentage", "pass_threshold": 0.5},
    "choices": {"config": {"output": "choices"}},
}
TOTAL_KEYS = {
    "pass_fail": "total_pass_rate",
    "score": "total_avg",
    "choices": "total_choices_avg",
}


def _totals_cells(family):
    pf, score, choices = "Pass/Fail", "score", "choices"
    if family == "pass_fail":
        first = [
            _cell("Passed", pf),
            _cell("Passed", pf),
            _cell("Failed", pf),
            _cell("Passed", pf, status="skipped"),
            _cell("Not applicable", pf),
        ]
        second = [
            _cell("Failed", pf),
            _cell("Failed", pf, status="skipped"),
            _cell("Failed", pf, status="skipped"),
            _cell("Inconclusive", pf),
        ]
    elif family == "score":
        first = [
            _cell(0.8, score),
            _cell(0.6, score),
            _cell(0.1, score, status="skipped"),
            _cell("Not applicable", score),
        ]
        second = [_cell(0.2, score), _cell(0.9, score, status="skipped")]
    else:
        first = [
            _cell("warm", choices),
            _cell("cold", choices),
            _cell("warm", choices, status="skipped"),
        ]
        second = [
            _cell("calm", choices),
            _cell("warm", choices),
            _cell("Not applicable", choices),
        ]
    return first, second


@pytest.mark.django_db
@pytest.mark.parametrize("family", ["pass_fail", "score", "choices"])
def test_template_totals_pool_graded_cells_only(
    auth_client, make_run, organization, family
):
    execution, scenario = make_run(f"Pooled {family}")
    first, second = _totals_cells(family)
    ids = _two_bindings(
        execution, scenario, organization, TOTALS_TEMPLATES[family], first, second
    )
    oracle = _run_results(execution)
    (template,) = _summary(auth_client, execution)
    bindings = {binding["id"]: binding for binding in template["result"]}

    if family == "pass_fail":
        passed = sum(oracle[eval_id]["passed"] for eval_id in ids)
        measured = sum(oracle[eval_id]["measured"] for eval_id in ids)
        assert (passed, measured) == (2, 4)
        assert template["total_pass_rate"] == round(passed / measured * 100, 2)
        assert bindings[ids[0]]["output"]["not_applicable_count"] == 1
        assert bindings[ids[1]]["output"]["inconclusive_count"] == 1
    elif family == "score":
        measured = sum(oracle[eval_id]["measured"] for eval_id in ids)
        weighted = sum(
            oracle[eval_id]["average_score"] * oracle[eval_id]["measured"]
            for eval_id in ids
        )
        assert measured == 3
        _assert_percent(template["total_avg"], weighted / measured, 2, "total_avg")
    else:
        assert bindings[ids[0]]["total_cells"] == 2
        assert bindings[ids[1]]["total_cells"] == 3
        assert template["total_choices_avg"] == {
            "warm": 40.0,
            "cold": 20.0,
            "calm": 20.0,
            "Not applicable": 20.0,
        }

    # Nothing graded or labelled: the total is null.
    empty, scenario = make_run(f"Pooled {family} unmeasured")
    skipped = [dict(cell, status="skipped") for cell in first + second]
    _two_bindings(
        empty, scenario, organization, TOTALS_TEMPLATES[family], skipped, skipped
    )
    (template,) = _summary(auth_client, empty)
    assert template[TOTAL_KEYS[family]] is None


# --- T13 -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["summary", "kpi"])
def test_template_type_sets_family_and_output_type_together(
    auth_client, make_run, organization, surface
):
    cases = {
        # Normalized type unset; the config output names the family.
        "choices": (
            {"config": {"output": "choices"}},
            [_cell("warm", "choices"), _cell("cold", "choices")],
        ),
        # Nothing declares a type: score, whatever the cells store.
        "untyped": (
            {"config": {}},
            [_cell("warm", "choices"), _cell(0.4, "choices")],
        ),
        # Lowercase config output, read as the scoring spec reads it.
        "pass_fail": (
            {"config": {"output": "pass/fail"}},
            [_cell("Passed", "Pass/Fail"), _cell("Failed", "Pass/Fail")],
        ),
    }
    for case, (template_fields, cells) in cases.items():
        execution, scenario = make_run(f"Typed {case}")
        config = _config(execution, organization, "Tone", **template_fields)
        eval_id = str(config.id)
        _calls(execution, scenario, *({eval_id: cell} for cell in cells))
        figures = _run_results(execution)[eval_id]
        mean = figures["average_score"]

        if surface == "kpi":
            kpis = _kpis(auth_client, execution)
            _assert_percent(kpis.get("avg_tone"), mean, 1, case)
            if case == "choices":
                distribution = dict(kpis["tone"])
                assert sorted(distribution.pop("choices")) == ["cold", "warm"]
                assert distribution == {"warm": 1, "cold": 1}
            else:
                assert "tone" not in kpis
            continue

        template, binding = _only_binding(_summary(auth_client, execution))
        if case == "choices":
            assert template["output_type"] == "choices"
            assert binding["output"] == {"warm": 50.0, "cold": 50.0}
            assert template["total_choices_avg"] == {"warm": 50.0, "cold": 50.0}
            assert "total_avg" not in template
            _assert_percent(binding.get("avg_score"), mean, 2, case)
        elif case == "untyped":
            assert template["output_type"] == "score"
            _assert_percent(binding["avg_score"], mean, 2, case)
            _assert_percent(template["total_avg"], mean, 2, case)
            assert "total_choices_avg" not in template
        else:
            assert template["output_type"] == "Pass/Fail"
            assert figures["pass_rate"] == 50.0
            assert template["total_pass_rate"] == figures["pass_rate"]


# --- T14 -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["kpi", "sdk", "aggregate"])
def test_kpi_names_are_never_null_or_blank(
    auth_client, sdk_client, run, organization, surface
):
    execution, scenario = run
    template = EvalTemplate.objects.create(
        name="Gate",
        organization=organization,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )
    unnamed, blank = (
        SimulateEvalConfig.objects.create(
            name=name, run_test=execution.run_test, eval_template=template
        )
        for name in (None, "")
    )
    _calls(
        execution,
        scenario,
        {
            str(unnamed.id): _cell("Passed", "Pass/Fail", name="Stored Gate"),
            str(blank.id): _cell("Passed", "Pass/Fail", name=None),
        },
    )

    if surface == "kpi":
        values = _kpis(auth_client, execution)
    elif surface == "sdk":
        values = _sdk(sdk_client, execution)["eval_averages"]
    else:
        values = _aggregate(execution)
        assert SYSTEM_METRICS <= set(values)
    expected = {"avg_stored_gate": 100.0, f"avg_metric_{blank.id}": 100.0}
    assert {key: values.get(key) for key in expected} == expected

    # The summary keeps the names as the configs store them.
    summary = _summary(auth_client, execution)
    names = {
        binding_id: binding["name"]
        for binding_id, (_template, binding) in _summary_bindings(summary).items()
    }
    assert names == {str(unnamed.id): None, str(blank.id): ""}
    serializer = EvalSummaryResponseSerializer(data={"status": True, "result": summary})
    assert serializer.is_valid(), serializer.errors


# --- T15 -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["kpi", "sdk"])
def test_kpi_response_reads_one_population(
    auth_client, sdk_client, run, organization, surface
):
    execution, scenario = run
    config = _config(
        execution,
        organization,
        "Gate",
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )
    eval_id = str(config.id)
    _live, removed = _calls(
        execution,
        scenario,
        {eval_id: _cell("Passed", "Pass/Fail")},
        {eval_id: _cell("Failed", "Pass/Fail")},
    )
    CallExecution.all_objects.filter(pk=removed.pk).update(deleted=True)

    if surface == "kpi":
        data = _kpis(auth_client, execution)
        total, average = data["total_calls"], data["avg_gate"]
    else:
        result = _sdk(sdk_client, execution)
        total = result["system_summary"]["total_calls"]
        average = result["eval_averages"]["avg_gate"]

    # Both halves of one response read the same calls: the soft-deleted call is
    # left out of the call count and of the evaluation average alike.
    assert (total, average) == (1, 100.0)


@pytest.mark.django_db
def test_soft_deleted_and_other_workspace_calls_count_as_in_run_results(
    auth_client, sdk_client, run, organization, user
):
    execution, scenario = run
    config = _config(
        execution,
        organization,
        "Gate",
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )
    eval_id = str(config.id)
    _passed, _failed, removed = _calls(
        execution,
        scenario,
        {eval_id: _cell("Passed", "Pass/Fail")},
        {eval_id: _cell("Failed", "Pass/Fail")},
        {eval_id: _cell("Failed", "Pass/Fail")},
    )
    CallExecution.all_objects.filter(pk=removed.pk).update(deleted=True)
    # A run in another workspace of the same organization stores verdicts
    # under the same key.
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other parity workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_run_test = RunTest.no_workspace_objects.create(
        name="Other run", organization=organization, workspace=other_workspace
    )
    other = TestExecution.no_workspace_objects.create(
        run_test=other_run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    passed = {eval_id: _cell("Passed", "Pass/Fail")}
    _calls(other, scenario, passed, passed, passed)

    figures = _run_results(execution)[eval_id]
    # Run results read neither the soft-deleted call nor the other run's calls.
    # Counting the soft-deleted call would give 33.3, the other run's calls
    # 80.0, and both 66.7.
    assert (figures["passed"], figures["failed"]) == (1, 1)
    mean = figures["average_score"]
    _assert_percent(_kpis(auth_client, execution)["avg_gate"], mean, 1, "kpi")
    sdk = _sdk(sdk_client, execution)["eval_averages"]
    _assert_percent(sdk["avg_gate"], mean, 1, "sdk")
    # Handed the calls of both runs, the KPI rows still read only this run's
    # organization and workspace.
    both_runs = CallExecution.objects.filter(test_execution__in=[execution, other])
    rows = kpi_eval_rows(execution, both_runs)
    assert [row[:3] for row in rows] == [(eval_id, "Gate", "Pass/Fail")]
    _assert_percent(float(rows[0][3]), mean, 1, "rows")


# --- T16 -------------------------------------------------------------------


@pytest.mark.django_db
def test_config_less_keys_take_family_from_measured_cells_and_one_name(
    auth_client, sdk_client, run
):
    execution, scenario = run
    old, new = _calls(
        execution,
        scenario,
        {
            # (a) The only choices-typed cell is skipped.
            "mixed-key": _cell(7, "choices", status="skipped", name="Mixed"),
            # (b) The older call's stored name.
            "renamed-key": _cell(0.5, "score", name="Old Name"),
            # (c) Typed outside the three family names; nothing graded.
            "typed-x": _cell("Passed", "x", status="skipped"),
        },
        {
            "mixed-key": _cell(0.6, "score", name="Mixed"),
            "renamed-key": _cell(0.7, "score", name="New Name"),
            "typed-x": _cell("Passed", "x", status="skipped"),
            "typed-pass": _cell("Passed", "pass_fail"),
        },
    )
    now = timezone.now()
    CallExecution.objects.filter(pk=old.pk).update(created_at=now - timedelta(1))
    CallExecution.objects.filter(pk=new.pk).update(created_at=now)

    kpis = _kpis(auth_client, execution)
    sdk = _sdk(sdk_client, execution)["eval_averages"]
    aggregate = _aggregate(execution)

    # (a) Score family: the skipped number neither averages nor makes a row.
    _assert_percent(kpis["avg_mixed"], _scan_mean(execution, "mixed-key"), 1, "a")
    assert kpis["avg_mixed"] == 60.0
    assert "mixed" not in kpis
    # (b) One key, named from the latest call.
    _assert_percent(kpis["avg_new_name"], _scan_mean(execution, "renamed-key"), 1, "b")
    assert "avg_old_name" not in kpis and "avg_old_name" not in sdk
    assert "avg_old_name" not in aggregate
    # (c) Both keys are listed, each with one scalar row.
    assert kpis["avg_metric_typed-x"] is None
    assert sdk["avg_metric_typed-x"] is None
    assert "avg_metric_typed-x" not in aggregate
    assert SYSTEM_METRICS <= set(aggregate)
    assert _scan_mean(execution, "typed-pass") == 1.0
    for values in (kpis, sdk, aggregate):
        assert values["avg_metric_typed-pass"] == 100.0


# --- T17 -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["summary", "kpi", "sdk"])
def test_repeated_label_counts_once_per_cell_in_summary_and_per_selection_in_kpi(
    auth_client, sdk_client, run, organization, surface
):
    execution, scenario = run
    config = _config(
        execution,
        organization,
        "Mood",
        binding={"run_config": {"choices": ["warm", "cold"]}},
        config={"output": "choices"},
    )
    eval_id = str(config.id)
    _calls(
        execution,
        scenario,
        {eval_id: _cell(["warm", "warm"], "choices")},
        {eval_id: _cell(["cold"], "choices")},
        {eval_id: _cell(["warm"], "choices", status="skipped")},
    )

    if surface == "summary":
        template, binding = _only_binding(_summary(auth_client, execution))
        assert binding["total_cells"] == 2
        assert binding["output"] == {"warm": 50.0, "cold": 50.0}
        assert template["total_choices_avg"] == {"warm": 50.0, "cold": 50.0}
    elif surface == "kpi":
        assert _kpis(auth_client, execution)["mood"] == {
            "warm": 2,
            "cold": 1,
            "choices": ["warm", "cold"],
        }
    else:
        sdk = _sdk(sdk_client, execution)["eval_averages"]
        assert sdk["mood"] == {"warm": 2, "cold": 1}
