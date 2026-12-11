"""Comparing a metric with and without a change: both groups' values, half-widths
and p by the formulas, no gap or p for groups too small to judge, the same days
only, the gap inside each day, the share of the whole metric, the balance check
and its unbalanced flag, the reweighted gap and its own p, the other measures
that moved with the change, the bounded statement that reads an eval through
its trace's LLM spans, a score eval in points, eval rows that score sessions
counted apart from the traces and a window of only those refused, and the API's
licence, project scope and read-only access."""

import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, RowType
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders import why_compare as sql
from tracer.services.why import compare, events
from tracer.views.why import WhyCompareView

COMPARE = "/tracer/why/compare/"
DAY1 = datetime(2026, 11, 24)
DAY2 = DAY1 + timedelta(days=1)
START = datetime(2026, 11, 24, tzinfo=UTC)
END = START + timedelta(days=7)
PROJECT = SimpleNamespace(id="p1")
PASS_RATE = {"type": "eval_metric", "id": "c1", "output": PASS_FAIL}
ERROR_RATE = {"type": "system_metric", "id": "error_rate"}
MODEL = {"kind": "model", "value": "openai/gpt-5"}
PROMPT = {"kind": "prompt", "value": "v-new", "peers": ["v-old", "v-older"]}


def cell(
    day, had, passed, failed, *, member=True, errored=0, spans=0, cost=0.0, **levels
):
    """One balance cell of traces with one pass/fail item each."""
    return {
        "day": day,
        "member": int(member),
        "had": int(had),
        "session_row": 0,
        "traces": passed + failed,
        "m_sum": float(passed + failed),
        "y_sum": 100.0 * passed,
        "m_sq": float(passed + failed),
        "y_sq": 100.0**2 * passed,
        "ym_sum": 100.0 * passed,
        "e_sum": float(errored),
        "s_sum": float(spans),
        "c_sum": cost,
        **levels,
    }


def sessions(day, passed, failed):
    """The row of an eval's rows with no trace, as a session eval writes
    them: in neither group, and kept apart from the traces."""
    return {**cell(day, False, passed, failed, member=False), "session_row": 1}


def reads(cells):
    """Answer the comparison statement with ``cells``, and keep each one."""
    seen: list[tuple[str, dict]] = []

    def run(query, params):
        seen.append((query, params))
        return list(cells)

    return run, seen


def run_compare(cells, dims=(), candidate=MODEL, metric=PASS_RATE):
    run, seen = reads(cells)
    result = compare.compare(PROJECT, metric, START, END, candidate, dims, run)
    return result, seen


def ci(q, n):
    """The spec's half-width of a pass rate in points,
    1.96 * 100 * sqrt(q(1-q)/n)."""
    return 1.96 * 100 * math.sqrt(q * (1 - q) / n)


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


def test_values_half_widths_and_p_follow_the_formulas():
    cells = [cell(DAY1, True, 462, 378), cell(DAY1, False, 144, 16)]
    result, _ = run_compare(cells)
    ci_with, ci_without = ci(462 / 840, 840), ci(144 / 160, 160)
    assert result["with"] == {
        "value": pytest.approx(55.0),
        "n": 840,
        "items": 840,
        "ci": pytest.approx(ci_with),
    }
    assert result["without"]["value"] == pytest.approx(90.0)
    assert result["without"]["ci"] == pytest.approx(ci_without)
    assert result["effect"] == pytest.approx(-35.0)
    # z = |with - without| * 1.96 / sqrt(ci_with^2 + ci_without^2), two-sided.
    z = 35.0 * 1.96 / math.sqrt(ci_with**2 + ci_without**2)
    assert result["p"] == pytest.approx(math.erfc(z / math.sqrt(2)))
    assert result["unit"] == "%" and result["days"] == 1


def test_a_small_gap_has_a_large_p():
    result, _ = run_compare([cell(DAY1, True, 30, 20), cell(DAY1, False, 25, 25)])
    # 60% vs 50% on 50 traces each: z = 10 / (100 * sqrt(0.49 / 50)), about 1.01.
    z = 10 / (100 * math.sqrt(0.49 / 50))
    assert result["p"] == pytest.approx(math.erfc(z / math.sqrt(2)))
    assert result["p"] == pytest.approx(0.312, abs=2e-3)
    expected = compare.p_value(10.0, ci(0.6, 50), ci(0.5, 50))
    assert result["p"] == pytest.approx(expected)


def test_items_of_one_trace_are_not_taken_as_independent():
    # Five traces with 4 spans, 1 an error, and five with 6 spans, 3 errors.
    errors = {
        **cell(DAY1, True, 0, 0),
        "traces": 10,
        "m_sum": 50.0,
        "y_sum": 5 * 100.0 + 5 * 300.0,
        "m_sq": 5 * 4.0**2 + 5 * 6.0**2,
        "y_sq": 5 * 100.0**2 + 5 * 300.0**2,
        "ym_sum": 5 * 100.0 * 4 + 5 * 300.0 * 6,
    }
    result, _ = run_compare([errors, cell(DAY1, False, 0, 10)], metric=ERROR_RATE)
    side = result["with"]
    assert (side["value"], side["n"], side["items"]) == (40.0, 10, 50)
    # sum((y - value * m)^2) over traces: 5 * (100 - 160)^2 + 5 * (300 - 240)^2.
    assert side["ci"] == pytest.approx(1.96 * math.sqrt(36000) / 50)


def test_a_group_with_no_spread_gets_the_narrowest_half_width():
    floor = 1.96 * 100 * math.sqrt(0.001 * 0.999 / 10)
    same, _ = run_compare([cell(DAY1, True, 10, 0), cell(DAY1, False, 10, 0)])
    assert same["with"]["ci"] == pytest.approx(floor)
    assert (same["effect"], same["p"]) == (0.0, 1.0)
    apart, _ = run_compare([cell(DAY1, True, 10, 0), cell(DAY1, False, 0, 10)])
    assert apart["effect"] == 100.0 and apart["without"]["ci"] == pytest.approx(floor)
    assert apart["p"] == pytest.approx(compare.p_value(100.0, floor, floor))


def test_groups_too_small_to_judge_have_no_gap_or_p():
    # One trace each way: each group shows its value, but nothing is tested.
    one, _ = run_compare([cell(DAY1, True, 0, 1), cell(DAY1, False, 1, 0)])
    assert one["effect"] is None and one["p"] is None
    assert one["with"] == {"value": 0.0, "n": 1, "items": 1, "ci": None}
    assert one["without"]["value"] == 100.0
    nine, _ = run_compare([cell(DAY1, True, 0, 9), cell(DAY1, False, 10, 0)])
    assert nine["with"]["ci"] is None and nine["without"]["ci"] is None
    assert nine["effect"] is None and nine["p"] is None
    ten, _ = run_compare([cell(DAY1, True, 0, 10), cell(DAY1, False, 10, 0)])
    assert ten["effect"] == -100.0 and ten["p"] is not None


def test_a_day_with_too_few_traces_of_a_group_is_left_out_of_the_gap():
    cells = [
        cell(DAY1, True, 40, 10),
        cell(DAY1, False, 45, 5),
        # Five traces without the change on the second day are too few to
        # weigh its 5 traces with the change against.
        cell(DAY2, True, 0, 5),
        cell(DAY2, False, 5, 0),
    ]
    result, _ = run_compare(cells)
    # Each group's value is over both days; the gap is over the first only.
    assert result["days"] == 2
    assert result["with"]["value"] == pytest.approx(4000 / 55)
    assert result["effect"] == pytest.approx(80.0 - 90.0)
    assert result["with"]["ci"] == pytest.approx(ci(0.8, 50))
    # When a gap leaves out more than a fifth of the change, it is not given.
    most, _ = run_compare([*cells[:2], cell(DAY2, True, 0, 15), cells[3]])
    assert most["effect"] is None and most["p"] is None


def test_only_days_on_which_both_groups_ran_are_compared():
    cells = [
        cell(DAY1, True, 5, 5),
        cell(DAY1, False, 9, 1),
        # Every session ran the change on the second day.
        cell(DAY2, True, 0, 30),
    ]
    result, _ = run_compare(cells)
    assert result["days"] == 1
    assert (result["with"]["n"], result["with"]["value"]) == (10, 50.0)


def test_the_share_counts_every_item_of_the_metric_on_the_same_days():
    cells = [
        cell(DAY1, True, 5, 5),
        cell(DAY1, False, 9, 1),
        # Traces on neither side, such as another template's: in the whole,
        # never in a group.
        cell(DAY1, False, 10, 10, member=False),
        cell(DAY2, False, 50, 50, member=False),
    ]
    result, _ = run_compare(cells, candidate=PROMPT)
    assert result["without"]["n"] == 10 and result["without"]["value"] == 90.0
    # 10 items had the change, out of 10 + 10 + 20 on that day.
    assert result["share"] == pytest.approx(0.25)


def test_session_rows_are_counted_but_left_out_of_the_groups_and_the_whole():
    cells = [
        cell(DAY1, True, 5, 5),
        cell(DAY1, False, 9, 1),
        # Eval rows with no trace, as a session eval writes them.
        sessions(DAY1, 15, 5),
    ]
    result, _ = run_compare(cells, candidate=PROMPT)
    assert result["with"]["n"] == 10 and result["without"]["value"] == 90.0
    # 10 of the 20 traced items had the change; the 20 session rows are
    # counted apart, not in the whole.
    assert result["share"] == pytest.approx(0.5)
    assert result["skipped_session_rows"] == 20
    plain, _ = run_compare(cells[:2], candidate=PROMPT)
    assert plain["skipped_session_rows"] == 0


def test_a_window_of_session_rows_only_is_not_compared():
    with pytest.raises(compare.SessionsOnly):
        run_compare([sessions(DAY1, 15, 5)])
    # A window with no rows at all is an empty comparison, not a refusal.
    empty, _ = run_compare([])
    assert empty["skipped_session_rows"] == 0 and empty["with"]["n"] == 0


def test_groups_on_different_days_are_not_compared():
    cells = [cell(DAY1, False, 9, 1), cell(DAY2, True, 5, 5)]
    result, seen = run_compare(cells, dims=[sql.DAY])
    # Each group still shows its value, but nothing is compared.
    assert result["with"]["value"] == 50.0 and result["without"]["value"] == 90.0
    assert result["effect"] is None and result["p"] is None
    assert result["share"] is None and result["reweighted_effect"] is None
    assert result["balance"] == {"dimension": [], "balanced": None}
    assert result["days"] == 0 and result["also_moved"] == []
    assert len(seen) == 1


def test_a_change_every_session_had_leaves_the_other_group_empty():
    result, _ = run_compare([cell(DAY1, True, 61, 39)])
    assert result["with"]["n"] == 100
    assert result["without"] == {"value": None, "n": 0, "items": 0, "ci": None}
    assert result["effect"] is None and result["p"] is None


def test_a_ramp_over_the_days_is_reweighted_not_unbalanced():
    # Inside each day both groups score the same; the change ramped up and
    # ran mostly on the worse day.
    cells = [
        cell(DAY1, True, 9, 1, model_set="m"),
        cell(DAY1, False, 81, 9, model_set="m"),
        cell(DAY2, True, 45, 45, model_set="m"),
        cell(DAY2, False, 5, 5, model_set="m"),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    # Each group's value is over both days, but the gap is taken inside each
    # day, so the worse day is not put down to the change.
    assert result["with"]["value"] == pytest.approx(54.0)
    assert result["without"]["value"] == pytest.approx(86.0)
    assert result["effect"] == pytest.approx(0.0)
    assert result["p"] == pytest.approx(1.0)
    # Without the day, the same rows would show a large gap.
    assert compare.p_value(54.0 - 86.0, ci(0.54, 100), ci(0.86, 100)) < 1e-6
    day = result["balance"]["dimension"][0]
    assert day["name"] == "day"
    assert day["with_dist"] == {"2026-11-24": 0.1, "2026-11-25": 0.9}
    assert day["without_dist"] == {"2026-11-24": 0.9, "2026-11-25": 0.1}
    # 0.8 / sqrt((0.1 * 0.9 + 0.9 * 0.1) / 2)
    assert day["smd"] == pytest.approx(0.8 / 0.3, abs=1e-4)
    # The day is reweighted, not judged: the model mix is the same.
    assert result["balance"]["balanced"] is True
    assert result["reweighted_effect"] == pytest.approx(0.0)
    # With the day alone, nothing judges the balance.
    alone, _ = run_compare(cells, dims=[sql.DAY], candidate=PROMPT)
    assert alone["balance"]["balanced"] is None
    assert alone["reweighted_effect"] == pytest.approx(0.0)


def test_groups_with_a_different_model_mix_are_not_balanced():
    # Inside each model both groups score the same; the change ran mostly
    # with the worse model.
    cells = [
        cell(DAY1, True, 9, 1, model_set="a"),
        cell(DAY1, False, 81, 9, model_set="a"),
        cell(DAY1, True, 45, 45, model_set="b"),
        cell(DAY1, False, 5, 5, model_set="b"),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    assert result["effect"] == pytest.approx(54.0 - 86.0)
    by_name = {row["name"]: row for row in result["balance"]["dimension"]}
    assert by_name["model"]["with_dist"] == {"a": 0.1, "b": 0.9}
    assert by_name["model"]["smd"] == pytest.approx(0.8 / 0.3, abs=1e-4)
    assert by_name["day"]["smd"] == 0.0
    assert result["balance"]["balanced"] is False
    # Weighted to the change's own model mix, the gap disappears, and p and
    # the half-widths test that gap, not the one over both mixes.
    assert result["reweighted_effect"] == pytest.approx(0.0)
    assert result["p"] == pytest.approx(1.0)
    # One fail more inside the worse model is a gap of about a point: noise.
    noisy = [*cells[:2], cell(DAY1, True, 44, 46, model_set="b"), cells[3]]
    close, _ = run_compare(noisy, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    assert close["effect"] == pytest.approx(53.0 - 86.0)
    assert close["reweighted_effect"] == pytest.approx(0.9 * (4400 / 90 - 50))
    half_widths = close["with"]["ci"], close["without"]["ci"]
    assert close["p"] == pytest.approx(compare.p_value(-1.0, *half_widths))
    assert close["p"] > 0.5


def test_a_reweighted_gap_on_too_little_of_the_change_is_not_tested():
    # The change ran mostly with a model the other group never used, so the
    # cells both groups share hold too little of it to separate the two.
    cells = [
        cell(DAY1, True, 10, 2, model_set="a"),
        cell(DAY1, False, 80, 10, model_set="a"),
        cell(DAY1, True, 20, 68, model_set="b"),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    assert result["balance"]["balanced"] is False
    assert result["reweighted_effect"] is None
    assert result["effect"] == pytest.approx(30.0 - 8000 / 90)
    # The gap over both mixes is shown, but nothing is tested.
    assert result["p"] is None
    assert result["with"]["ci"] is None and result["without"]["ci"] is None


def mix(scale):
    """Groups of 50 * scale traces each, split 60/40 and 50/50 on the model
    set: an SMD of 0.1 / sqrt(0.245), about 0.2."""
    return [
        cell(DAY1, True, 15 * scale, 15 * scale, model_set="a"),
        cell(DAY1, True, 10 * scale, 10 * scale, model_set="b"),
        cell(DAY1, False, 13 * scale, 12 * scale, model_set="a"),
        cell(DAY1, False, 12 * scale, 13 * scale, model_set="b"),
    ]


def test_a_mix_gap_within_sampling_noise_is_not_called_unalike():
    small, _ = run_compare(mix(1), dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    model = small["balance"]["dimension"][1]
    assert model["smd"] == pytest.approx(0.1 / math.sqrt(0.245), abs=1e-4)
    # On 50 traces each, noise reaches 1.96 * sqrt(2 / 50), about 0.39: unsure.
    assert small["balance"]["balanced"] is None
    assert small["p"] is not None
    # On 500 each it reaches about 0.12, so the same mix is not alike.
    large, _ = run_compare(mix(10), dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    assert large["balance"]["balanced"] is False


def test_groups_with_the_same_mix_are_balanced():
    cells = [
        cell(DAY1, True, 40, 10, model_set="openai/gpt-4o"),
        cell(DAY1, False, 45, 5, model_set="openai/gpt-4o"),
        cell(DAY2, True, 40, 10, model_set=""),
        cell(DAY2, False, 45, 5, model_set=""),
    ]
    result, seen = run_compare(cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    by_name = {row["name"]: row for row in result["balance"]["dimension"]}
    assert by_name["model"]["with_dist"] == {"(not set)": 0.5, "openai/gpt-4o": 0.5}
    assert by_name["day"]["smd"] == 0.0 and by_name["model"]["smd"] == 0.0
    assert result["balance"]["balanced"] is True
    assert result["reweighted_effect"] == pytest.approx(-10.0)
    assert "model_set" in seen[0][0] and "prompt_set" not in seen[0][0]
    # With nothing to balance on, balance is not checked.
    unchecked, _ = run_compare(cells, candidate=PROMPT)
    assert unchecked["balance"] == {"dimension": [], "balanced": None}
    assert unchecked["reweighted_effect"] is None


def test_a_dimension_with_many_levels_shows_the_largest_and_the_rest():
    cells = [
        cell(DAY1, had, 1, 0, model_set=f"m{level:02d}")
        for level in range(12)
        for had in (True, False)
    ]
    result, _ = run_compare(cells, dims=[sql.MODEL], candidate=PROMPT)
    shown = result["balance"]["dimension"][0]["with_dist"]
    assert len(shown) == 11 and shown["(other)"] == pytest.approx(2 / 12, abs=1e-4)


def test_also_moved_reads_other_measures_of_the_same_groups():
    cells = [
        cell(DAY1, True, 5, 5, errored=3, spans=30, cost=2.0),
        cell(DAY1, False, 5, 5, errored=1, spans=50, cost=1.0),
        # A day only one group ran is not compared, nor are other traces.
        cell(DAY2, True, 5, 5, errored=30, spans=30, cost=9.0),
        cell(DAY1, False, 5, 5, member=False, errored=9, spans=9, cost=9.0),
    ]
    result, _ = run_compare(cells)
    assert result["also_moved"] == [
        {
            "metric": "error_rate",
            "label": "Error rate",
            "with": 10.0,
            "without": 2.0,
            "unit": "%",
        },
        {
            "metric": "cost_per_trace",
            "label": "Cost per trace",
            "with": 0.2,
            "without": 0.1,
            "unit": "USD",
        },
    ]
    # The metric being compared is not listed again.
    errors, _ = run_compare(cells, metric=ERROR_RATE)
    assert [row["metric"] for row in errors["also_moved"]] == ["cost_per_trace"]


@pytest.mark.django_db
def test_prompt_peers_are_the_other_versions_of_its_template(
    observe_project, organization, user, workspace
):
    template = PromptTemplate.objects.create(
        name="Support",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    v1, v2, v3 = (
        PromptVersion.objects.create(original_template=template, template_version=v)
        for v in ("v1", "v2", "v3")
    )
    peers = compare.prompt_peers(observe_project, str(v2.id))
    assert peers is not None and set(peers) == {str(v1.id), str(v3.id)}
    elsewhere = Workspace.objects.create(
        name="Elsewhere", organization=organization, created_by=user
    )
    hidden = PromptTemplate.objects.create(
        name="Hidden", organization=organization, workspace=elsewhere, created_by=user
    )
    unseen = PromptVersion.objects.create(
        original_template=hidden, template_version="1"
    )
    assert compare.prompt_peers(observe_project, str(unseen.id)) is None


def test_an_eval_is_split_by_the_versions_its_trace_ran():
    query, params = sql.compare_query("p1", PASS_RATE, START, END, PROMPT, [])
    # Eval rows reach the version through their trace's LLM spans, so a root
    # span that is not the LLM span still splits; no root-span join.
    assert "toString(assumeNotNull(trace_id))) AS trace" in query
    assert "LEFT JOIN" in query and "ON scored.trace = ran.trace_id" in query
    assert "groupUniqArrayIf(toString(assumeNotNull(prompt_version_id))" in query
    assert "parent_span_id" not in query
    assert "has(prompts, %(value)s)" in query
    assert "CAST(%(peers)s, 'Array(String)')" in query
    assert params["value"] == "v-new" and params["peers"] == ["v-old", "v-older"]


def test_eval_rows_with_no_trace_are_read_apart_from_the_traces():
    query, _ = sql.compare_query("p1", PASS_RATE, START, END, MODEL, [])
    # Rows with no trace are read, not dropped, and kept apart, so the
    # comparison can count them and leave them out of the share's whole.
    assert "trace_id IS NOT NULL" not in query
    assert "isNull(trace_id) AS session_row" in query
    assert "GROUP BY trace, session_row" in query
    assert "GROUP BY day, member, had, session_row" in query
    spans, _ = sql.compare_query("p1", ERROR_RATE, START, END, MODEL, [])
    assert "toUInt8(0) AS session_row" in spans


@pytest.mark.parametrize("metric", [PASS_RATE, ERROR_RATE])
def test_the_comparison_read_is_bounded_per_config_and_window(metric):
    query, params = sql.compare_query("p1", metric, START, END, MODEL, [sql.DAY])
    for bound in (
        "project_id = %(project_id)s",
        "start_time < %(end)s",
        "is_deleted = 0",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query
    assert params["project_id"] == "p1" and params["end"] == datetime(2026, 12, 1)
    # The candidate is a bound value, never part of the statement.
    assert "openai/gpt-5" not in query and params["value"] == "openai/gpt-5"
    if metric is PASS_RATE:
        assert "custom_eval_config_id = toUUID(%(config_id)s)" in query
        assert "created_at >= %(start)s AND created_at < %(end)s" in query
        assert "start_time >= %(trace_start)s" in query
        assert params["config_id"] == "c1"
        assert params["trace_start"] == datetime(2026, 11, 23)
        assert "FINAL" not in query and "LIMIT 1 BY id" in query
    else:
        assert "start_time >= %(start)s" in query
        assert "config_id" not in params


def test_a_score_eval_counts_each_finite_score_in_points():
    metric = {"type": "eval_metric", "id": "c1", "output": SCORE}
    query, _ = sql.compare_query("p1", metric, START, END, MODEL, [])
    # A score counts times 100, in the points its series reads; a NaN or
    # infinite score is left out, so no sum is ever non-finite.
    assert "ifNull(output_float, 0) * 100 AS item" in query
    assert "output_float IS NOT NULL AND isFinite(output_float)" in query
    assert "output_bool" not in query


def test_viewers_can_call_the_read_only_compare():
    assert WhyCompareView.workspace_write_exempt is True


def eval_config(project, eval_template, output="Pass/Fail"):
    eval_template.config = {**eval_template.config, "output": output}
    eval_template.save()
    return CustomEvalConfig.objects.create(
        name="Judge",
        project=project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )


def body(project, config, candidate=None, **extra):
    return {
        "project_id": str(project.id),
        "metric": {"type": "eval_metric", "id": str(config.id)},
        "start": "2026-11-24T00:00:00Z",
        "end": "2026-12-01T00:00:00Z",
        "candidate": candidate or {"kind": "model", "value": "openai/gpt-5"},
        **extra,
    }


@pytest.mark.django_db
def test_compare_api_compares_an_eval_with_and_without_a_model(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    cells = [
        cell(DAY1, True, 30, 20, prompt_set="v1"),
        cell(DAY1, False, 25, 25, prompt_set="v1"),
    ]
    run, seen = reads(cells)
    monkeypatch.setattr(events, "connected_rows", run)
    config = eval_config(observe_project, eval_template)
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["with"]["value"] == 60.0 and result["without"]["n"] == 50
    assert result["p"] == pytest.approx(0.312, abs=2e-3)
    assert result["share"] == pytest.approx(0.5)
    # The day and the prompt versions each trace ran, by default.
    names = [row["name"] for row in result["balance"]["dimension"]]
    assert names == ["day", "prompt"]
    assert result["balance"]["balanced"] is True
    assert [row["metric"] for row in result["also_moved"]] == [
        "error_rate",
        "cost_per_trace",
    ]
    assert seen[0][1]["config_id"] == str(config.id)
    assert "custom_eval_config_id" in seen[0][0]


@pytest.mark.django_db
def test_compare_api_compares_a_score_eval_in_points(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    cells = [
        cell(DAY1, True, 30, 20, prompt_set="v1"),
        cell(DAY1, False, 25, 25, prompt_set="v1"),
    ]
    run, seen = reads(cells)
    monkeypatch.setattr(events, "connected_rows", run)
    config = eval_config(observe_project, eval_template, output="score")
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["with"]["value"] == 60.0 and result["without"]["value"] == 50.0
    assert result["unit"] == "%"
    # The statement reads the score, times 100, not a pass/fail verdict.
    assert "ifNull(output_float, 0) * 100 AS item" in seen[0][0]
    assert "output_bool" not in seen[0][0]


TRACED = [
    cell(DAY1, True, 30, 20, prompt_set="v1"),
    cell(DAY1, False, 25, 25, prompt_set="v1"),
]


def eval_task(project, config, row_type):
    task = EvalTask.objects.create(project=project, row_type=row_type)
    task.evals.add(config)
    return task


@pytest.mark.django_db
def test_compare_api_compares_the_traces_of_an_eval_with_mixed_targets(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    run, seen = reads([*TRACED, sessions(DAY1, 15, 5)])
    monkeypatch.setattr(events, "connected_rows", run)
    config = eval_config(observe_project, eval_template)
    eval_task(observe_project, config, RowType.TRACES)
    eval_task(observe_project, config, RowType.SESSIONS)
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    # The rows with a trace are compared; the session rows are counted apart
    # and left out of the share's whole.
    assert result["with"]["value"] == 60.0 and result["without"]["n"] == 50
    assert result["share"] == pytest.approx(0.5)
    assert result["skipped_session_rows"] == 20
    assert len(seen) == 1


@pytest.mark.django_db
def test_compare_api_refuses_a_window_with_only_session_rows(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    run, seen = reads([sessions(DAY1, 15, 5)])
    monkeypatch.setattr(events, "connected_rows", run)
    config = eval_config(observe_project, eval_template)
    # No session task runs the config now; the rows read decide.
    eval_task(observe_project, config, RowType.TRACES)
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert b"only sessions" in response.content
    assert len(seen) == 1


@pytest.mark.django_db
def test_compare_api_compares_an_eval_moved_from_a_trace_task_to_a_session_task(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    run, _ = reads(TRACED)
    monkeypatch.setattr(events, "connected_rows", run)
    config = eval_config(observe_project, eval_template)
    traces = eval_task(observe_project, config, RowType.TRACES)
    # The config moved to a session task after the window, so every row read
    # still has a trace.
    traces.evals.remove(config)
    eval_task(observe_project, config, RowType.SESSIONS)
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["with"]["value"] == 60.0 and result["share"] == pytest.approx(0.5)
    assert result["skipped_session_rows"] == 0


@pytest.mark.django_db
def test_compare_api_counts_session_rows_left_after_the_eval_leaves_a_session_task(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    run, _ = reads([*TRACED, sessions(DAY1, 15, 5)])
    monkeypatch.setattr(events, "connected_rows", run)
    config = eval_config(observe_project, eval_template)
    eval_task(observe_project, config, RowType.TRACES)
    # The session task wrote its rows, then the config was taken off it; the
    # completed session rows stay in the window.
    eval_task(observe_project, config, RowType.SESSIONS).evals.remove(config)
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    # They are counted, not silently dropped from the share's whole.
    assert result["skipped_session_rows"] == 20
    assert result["share"] == pytest.approx(0.5)


@pytest.mark.django_db
def test_compare_api_reads_a_prompt_version_the_project_can_see(
    auth_client,
    observe_project,
    eval_template,
    user,
    workspace,
    licensed,
    monkeypatch,
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    old = PromptVersion.objects.create(original_template=template, template_version="1")
    new = PromptVersion.objects.create(original_template=template, template_version="2")
    config = eval_config(observe_project, eval_template)
    candidate = {"kind": "prompt", "value": str(new.id)}
    response = auth_client.post(
        COMPARE, body(observe_project, config, candidate), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert seen[0][1]["peers"] == [str(old.id)]
    assert response.json()["result"]["with"] == {
        "value": None,
        "n": 0,
        "items": 0,
        "ci": None,
    }

    # A version of another organization, or of another workspace of the same
    # organization, is not found.
    other_org = Organization.objects.create(name="Elsewhere")
    foreign = PromptTemplate.objects.create(name="Foreign", organization=other_org)
    next_door = Workspace.objects.create(
        name="Next door", organization=observe_project.organization, created_by=user
    )
    hidden = PromptTemplate.objects.create(
        name="Hidden",
        organization=observe_project.organization,
        workspace=next_door,
        created_by=user,
    )
    for elsewhere in (foreign, hidden):
        theirs = PromptVersion.objects.create(
            original_template=elsewhere, template_version="1"
        )
        candidate = {"kind": "prompt", "value": str(theirs.id)}
        refused = auth_client.post(
            COMPARE, body(observe_project, config, candidate), format="json"
        )
        assert refused.status_code == status.HTTP_404_NOT_FOUND
    own_lane = body(observe_project, config, {"kind": "prompt", "value": str(new.id)})
    own_lane["balance_on"] = ["day", "prompt"]
    assert auth_client.post(COMPARE, own_lane, format="json").status_code == 400


@pytest.mark.django_db
def test_compare_api_needs_a_project_and_eval_in_scope(
    auth_client,
    observe_project,
    organization,
    user,
    eval_template,
    licensed,
    monkeypatch,
):
    monkeypatch.setattr(events, "connected_rows", lambda *_: [])
    config = eval_config(observe_project, eval_template)
    request = body(observe_project, config)
    elsewhere_org = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere_org):
        hidden = Project.objects.create(
            name="Elsewhere",
            organization=org,
            workspace=Workspace.objects.create(
                name="Other", organization=org, created_by=user
            ),
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        elsewhere = {**request, "project_id": str(hidden.id)}
        response = auth_client.post(COMPARE, elsewhere, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        # The eval config of another project is not found through this one.
        their_config = eval_config(hidden, eval_template)
        theirs = {
            **request,
            "metric": {"type": "eval_metric", "id": str(their_config.id)},
        }
        response = auth_client.post(COMPARE, theirs, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_compare_api_refuses_what_it_cannot_compare(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    monkeypatch.setattr(events, "connected_rows", lambda *_: [])
    config = eval_config(observe_project, eval_template, output="choices")
    request = body(observe_project, config)
    # A choices eval has no single value per trace.
    assert auth_client.post(COMPARE, request, format="json").status_code == 400
    # Cost is a total, not a mean.
    cost = {**request, "metric": {"type": "system_metric", "id": "cost"}}
    assert auth_client.post(COMPARE, cost, format="json").status_code == 400
    errors = {**request, "metric": {"type": "system_metric", "id": "error_rate"}}
    assert auth_client.post(COMPARE, errors, format="json").status_code == 200
    long = {**errors, "start": "2026-10-01T00:00:00Z"}
    assert auth_client.post(COMPARE, long, format="json").status_code == 400
    bad = {**errors, "candidate": {"kind": "prompt", "value": "not-a-uuid"}}
    assert auth_client.post(COMPARE, bad, format="json").status_code == 400

    def too_big(*_):
        raise ReadDeadlineExceeded("budget")

    monkeypatch.setattr(events, "connected_rows", too_big)
    assert auth_client.post(COMPARE, errors, format="json").status_code == 503

    # With no cluster to read, the groups are not empty but unread.
    def no_cluster(*_):
        raise events.NotConnected

    monkeypatch.setattr(events, "connected_rows", no_cluster)
    response = auth_client.post(COMPARE, errors, format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"not_connected" in response.content


@pytest.mark.django_db
def test_templates_without_a_workspace_are_peers_only_in_the_default_workspace(
    observe_project, organization, user
):
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, created_by=user
    )
    PromptTemplate.no_workspace_objects.filter(id=template.id).update(workspace=None)
    old = PromptVersion.objects.create(original_template=template, template_version="1")
    new = PromptVersion.objects.create(original_template=template, template_version="2")
    elsewhere = Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    # The project in the organization's default workspace sees the version,
    # as its prompt lane does; a project in another workspace does not.
    assert compare.prompt_peers(observe_project, str(new.id)) == [str(old.id)]
    assert compare.prompt_peers(elsewhere, str(new.id)) is None


@pytest.mark.django_db
def test_compare_api_is_refused_without_insights(
    auth_client, observe_project, eval_template, licensed
):
    licensed.clear()
    config = eval_config(observe_project, eval_template)
    response = auth_client.post(COMPARE, body(observe_project, config), format="json")
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["error"]["detail"]["feature"] == "insights"
