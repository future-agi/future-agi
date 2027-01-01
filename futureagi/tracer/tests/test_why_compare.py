"""Comparing a metric with and without a change: both groups' values, half-widths
and p by the formulas, no gap or p for groups too small to judge, the same days
only, the gap inside each day, the share of the whole metric, the balance check
and its unbalanced flag, the reweighted gap and its own p, the other measures
that moved with the change, the bounded statement that reads an eval through
its trace's LLM spans, the grid of both groups by the other lane, what each
group ran on the candidate's own lane, a score eval
in points, eval rows that score sessions counted apart from the traces and a
window of only those refused, the result's serializer, and the API's licence,
project scope and read-only access."""

import math
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, RowType
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders import why_compare as sql
from tracer.services.why import compare, events, explain, lanes
from tracer.views.why import (
    WhyCompareResponseSerializer,
    WhyCompareResultSerializer,
    WhyCompareView,
)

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
    day,
    had,
    passed,
    failed,
    *,
    member=True,
    errored=0,
    spans=0,
    cost=0.0,
    latency=0.0,
    rooted=None,
    llm=0,
    tokens=0,
    tools=0,
    by_hour=None,
    own=None,
    **levels,
):
    """One balance cell of traces with one pass/fail item each; the other
    measures are the cell's sums over its traces, and every trace has a root
    span unless ``rooted`` says how many do. Each lane's set is empty unless
    given. ``by_hour`` is its items by hour (``hours``), ``own`` whether they
    ran the change or what it replaced: a trace of either group, unless
    said."""
    return {
        "item_hours": by_hour,
        "own_hours": by_hour if (member if own is None else own) else None,
        "side_levels": [],
        "model_set": "",
        "prompt_set": "",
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
        "l_sum": latency,
        "r_sum": float(passed + failed if rooted is None else rooted),
        "g_sum": float(llm),
        "o_sum": float(tokens),
        "t_sum": float(tools),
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


def run_compare(cells, dims=(), candidate=MODEL, metric=PASS_RATE, after=None):
    run, seen = reads(cells)
    result = compare.compare(PROJECT, metric, START, END, candidate, dims, run, after)
    return result, seen


def hours(day, first, last, each):
    """``each`` items in every hour of the UTC ``day`` from ``first`` up to
    ``last``, as the statement returns a cell's items by hour."""
    at = int(day.replace(tzinfo=UTC).timestamp())
    return ([at + 3600 * h for h in range(first, last)], [each] * (last - first))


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
        "daily": [
            {
                "t": "2026-11-24T00:00:00+00:00",
                "value": pytest.approx(55.0),
                "n": 840,
                "items": 840,
            }
        ],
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
    # One trace is under MIN_TRACES, so the day is not one of the group's own.
    assert one["with"] == {
        "value": 0.0,
        "n": 1,
        "items": 1,
        "ci": None,
        "daily": [],
    }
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
    # Nobody said which stretch of time the level after the change is over.
    assert result["later_share"] is None


def test_the_later_share_is_counted_by_the_hour_over_the_level_after():
    """What the change held over a stretch of time: every item of it by the
    hour, in or out of either group, whatever ran before or after it."""
    cells = [
        # Shipped at 06:00 of the first day to every session, and taken back
        # at 18:00 of the next.
        cell(DAY1, True, 900, 900, by_hour=hours(DAY1, 6, 24, 100)),
        cell(DAY1, False, 540, 60, by_hour=hours(DAY1, 0, 6, 100)),
        cell(DAY2, True, 900, 900, by_hour=hours(DAY2, 0, 18, 100)),
        cell(DAY2, False, 540, 60, by_hour=hours(DAY2, 18, 24, 100)),
        # Traces in neither group.
        cell(DAY2, False, 600, 0, member=False, by_hour=hours(DAY2, 0, 24, 25)),
    ]

    def held(*after):
        stretches = [
            (START + timedelta(hours=since), START + timedelta(hours=until))
            for since, until in after
        ]
        return run_compare(cells, after=stretches)[0]["later_share"]

    # Every item from the hour it shipped, then 100 of 125 an hour.
    assert held((6, 24)) == 1.0
    assert held((30, 42)) == pytest.approx(0.8)
    assert held((6, 48)) == pytest.approx(3600 / 4800)
    # It was gone by then, and what it replaced ran again.
    assert held((42, 48)) == 0.0
    # Of two stretches, the one it held more of.
    assert held((6, 48), (6, 24)) == 1.0
    assert held((48, 72)) is None and held() is None


def test_a_stretch_neither_the_change_nor_what_it_replaced_ran_in_is_not_read():
    """A model took another's place on a Friday, the agent has no traffic at
    the weekend, and another agent's job ran on the Saturday: the Saturday
    says nothing of how far the switch reached, so it is not a share of 0.
    With the model it replaced back on that day, it is."""
    saturday = [(START + timedelta(days=1), START + timedelta(days=2))]

    def later(own):
        cells = [
            cell(DAY1, True, 300, 300, by_hour=hours(DAY1, 12, 24, 50)),
            cell(DAY1, False, 540, 60, by_hour=hours(DAY1, 0, 12, 50)),
            cell(DAY2, False, 90, 10, by_hour=hours(DAY2, 2, 3, 100), own=own),
        ]
        switched = {**MODEL, "replaces": "openai/gpt-4o"}
        found, seen = run_compare(cells, candidate=switched, after=saturday)
        assert "openai/gpt-4o" in seen[0][1]["own_models"]
        assert found["share"] == pytest.approx(0.5)
        return found["later_share"]

    assert later(own=False) is None
    assert later(own=True) == 0.0


@pytest.mark.parametrize("hour", [1, 18])
def test_a_model_that_took_over_is_credited_the_same_whatever_the_hour(hour):
    """A model took another's place on one day of a busy project, and 62% of
    sessions passing became 89%. What it explains is what it held from then
    on, not the part of that one day left after the switch."""
    per_hour = 100
    had, left = per_hour * (24 - hour), per_hour * hour
    before, since = hours(DAY1, 0, hour, per_hour), hours(DAY1, hour, 24, per_hour)
    all_day = hours(DAY2, 0, 24, per_hour)
    good, fair = round(0.89 * had), round(0.62 * left)
    cells = [
        cell(DAY1, True, good, had - good, by_hour=since),
        cell(DAY1, False, fair, left - fair, by_hour=before),
        cell(DAY2, True, 2136, 264, by_hour=all_day),
        # Sessions that name no model.
        cell(DAY2, False, 24, 24, member=False, by_hour=hours(DAY2, 0, 24, 2)),
    ]
    at = START + timedelta(hours=hour)
    found, _ = run_compare(cells, after=[(at, START + timedelta(days=2))])
    assert found["share"] == pytest.approx((24 - hour) / 24)
    assert found["later_share"] == pytest.approx((had + 2400) / (had + 2448))

    switch = lanes.event("model", "b", at, "a → b", "from spans", "b")
    switch["diff"] = {"replaces": "a", "model": "b"}
    moved = {
        "onset": {"t": at, "direction": "up", "delta": 27.0, "p": 1e-6},
        "segments": [
            {"start": at - timedelta(days=7), "end": at, "mean": 62.0},
            {"start": at, "end": at + timedelta(days=1), "mean": 89.0},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }
    sources = lanes.source_states({"model": "from spans"})
    result = explain.explain(moved, sources, [switch], {switch["id"]: found}, unit="%")
    assert result["cause_event_id"] == switch["id"]
    [part] = [step for step in result["waterfall"] if step["kind"] == "step"]
    assert part["d"] == pytest.approx(26.65, abs=0.1)
    # So is any other kind of change: a model that took no other's place, or a
    # prompt version, whose diff is a list of lines.
    lines = [{"kind": "add", "text": "Check the policy first."}]
    for kind, diff in (("model", None), ("prompt", lines)):
        other = {**switch, "kind": kind, "diff": diff}
        connected = lanes.source_states({kind: "from spans"})
        result = explain.explain(
            moved, connected, [other], {other["id"]: found}, unit="%"
        )
        [part] = [step for step in result["waterfall"] if step["kind"] == "step"]
        assert part["d"] == pytest.approx(26.65, abs=0.1)
        # With no later share read, what it held on the same days stands in.
        unread = {other["id"]: {**found, "later_share": None}}
        result = explain.explain(moved, connected, [other], unread, unit="%")
        [part] = [step for step in result["waterfall"] if step["kind"] == "step"]
        assert part["d"] == pytest.approx(27 * (24 - hour) / 24, abs=0.3)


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
    # With no same day, neither group has days of its own to draw.
    assert result["with"]["daily"] == [] and result["without"]["daily"] == []
    assert len(seen) == 1


def test_a_change_every_session_had_leaves_the_other_group_empty():
    result, _ = run_compare([cell(DAY1, True, 61, 39)])
    assert result["with"]["n"] == 100
    assert result["without"] == {
        "value": None,
        "n": 0,
        "items": 0,
        "ci": None,
        "daily": [],
    }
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
    assert "session_row, model_set\n" in seen[0][0]
    # With nothing to balance on, balance is not checked.
    unchecked, seen = run_compare(cells, candidate=PROMPT)
    assert unchecked["balance"] == {"dimension": [], "balanced": None}
    assert unchecked["reweighted_effect"] is None
    assert "GROUP BY day, member, had, session_row\n" in seen[0][0]
    assert "model_set" not in seen[0][0]


def test_a_dimension_with_many_levels_shows_the_largest_and_the_rest():
    cells = [
        cell(DAY1, had, 1, 0, model_set=f"m{level:02d}")
        for level in range(12)
        for had in (True, False)
    ]
    result, _ = run_compare(cells, dims=[sql.MODEL], candidate=PROMPT)
    shown = result["balance"]["dimension"][0]["with_dist"]
    assert len(shown) == 11 and shown["(other)"] == pytest.approx(2 / 12, abs=1e-4)


OTHER_MEASURES = [
    "cost_per_trace",
    "mean_latency",
    "llm_calls_per_trace",
    "output_tokens_per_trace",
    "tool_calls_per_trace",
]


def moved(metric, label, with_value, without_value, unit):
    return {
        "metric": metric,
        "label": label,
        "with": with_value,
        "without": without_value,
        "unit": unit,
    }


def test_also_moved_reads_other_measures_of_the_same_groups():
    cells = [
        cell(
            DAY1,
            True,
            5,
            5,
            errored=3,
            spans=30,
            cost=2.0,
            latency=12000.0,
            llm=20,
            tokens=3000,
            tools=5,
        ),
        cell(
            DAY1,
            False,
            5,
            5,
            errored=1,
            spans=50,
            cost=1.0,
            latency=8000.0,
            llm=10,
            tokens=1000,
        ),
        # A day only one group ran is not compared, nor are other traces.
        cell(DAY2, True, 5, 5, errored=30, spans=30, cost=9.0, latency=9e5, tools=90),
        cell(
            DAY1,
            False,
            5,
            5,
            member=False,
            errored=9,
            spans=9,
            cost=9.0,
            llm=90,
            tokens=9e5,
        ),
    ]
    result, _ = run_compare(cells)
    # Each side's value of every other measure, per trace on the same days.
    assert result["also_moved"] == [
        moved("error_rate", "Error rate", 10.0, 2.0, "%"),
        moved("cost_per_trace", "Cost per trace", 0.2, 0.1, "USD"),
        moved("mean_latency", "Mean latency", 1200.0, 800.0, "ms"),
        moved("llm_calls_per_trace", "LLM calls per trace", 2.0, 1.0, "calls"),
        moved(
            "output_tokens_per_trace", "Output tokens per trace", 300.0, 100.0, "tokens"
        ),
        moved("tool_calls_per_trace", "Tool calls per trace", 0.5, 0.0, "calls"),
    ]
    # The metric being compared is not listed again.
    errors, _ = run_compare(cells, metric=ERROR_RATE)
    assert [row["metric"] for row in errors["also_moved"]] == OTHER_MEASURES


def test_mean_latency_is_over_the_traces_with_a_root_span():
    cells = [
        # Ten traces, of which four have their root span in the window.
        cell(DAY1, True, 5, 5, latency=4000.0, rooted=4),
        cell(DAY1, False, 5, 5, latency=8000.0),
    ]
    result, _ = run_compare(cells)
    latency = next(r for r in result["also_moved"] if r["metric"] == "mean_latency")
    assert (latency["with"], latency["without"]) == (1000.0, 800.0)
    # A group with no root span in the window has no mean latency.
    rootless = [cell(DAY1, True, 5, 5, latency=0.0, rooted=0), cells[1]]
    result, _ = run_compare(rootless)
    latency = next(r for r in result["also_moved"] if r["metric"] == "mean_latency")
    assert latency["with"] is None and latency["without"] == 800.0


def grid_cells(small=False):
    """A prompt change on two models, plus a third model with one trace;
    with ``small``, the change's peers ran only five traces on model b."""
    without_b = cell(DAY1, False, 4, 1, model_set="b") if small else None
    return [
        cell(DAY1, True, 45, 5, model_set="a"),
        cell(DAY1, False, 40, 10, model_set="a"),
        cell(DAY1, True, 20, 30, model_set="b"),
        without_b or cell(DAY1, False, 8, 2, model_set="b"),
        cell(DAY1, True, 1, 0, model_set="c"),
    ]


def test_grid_cells_show_each_groups_value_by_model():
    result, _ = run_compare(grid_cells(), dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    grid = result["interaction_grid"]
    assert grid["by"] == "model"
    # The two models with the most traces, the most first.
    assert [column["level"] for column in grid["columns"]] == ["a", "b"]
    a, b = grid["columns"]
    assert a["with"] == {
        "value": 90.0,
        "n": 50,
        "items": 50,
        "ci": pytest.approx(ci(0.9, 50)),
    }
    assert a["without"]["value"] == pytest.approx(80.0)
    assert b["with"]["value"] == pytest.approx(40.0)
    assert b["without"] == {
        "value": 80.0,
        "n": 10,
        "items": 10,
        "ci": pytest.approx(ci(0.8, 10)),
    }


def errors_cell(had, traces, spans, errored, model_set):
    """Error-rate traces of ``spans`` spans each, ``errored`` of each
    trace's spans in error."""
    return {
        **cell(DAY1, had, 0, 0, model_set=model_set),
        "traces": traces,
        "m_sum": float(traces * spans),
        "y_sum": 100.0 * traces * errored,
        "m_sq": float(traces * spans**2),
        "y_sq": 100.0**2 * traces * errored**2,
        "ym_sum": 100.0 * traces * errored * spans,
    }


def test_grid_cells_add_up_to_each_side_by_items():
    # The error rate is a mean over spans, and the models' traces have
    # different numbers of spans, so a cell weighs by its items, not traces.
    cells = [
        errors_cell(True, 10, 2, 1, "a"),
        errors_cell(True, 20, 5, 1, "b"),
        errors_cell(False, 30, 2, 0, "a"),
        errors_cell(False, 10, 6, 3, "b"),
    ]
    result, _ = run_compare(
        cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT, metric=ERROR_RATE
    )
    a, b = result["interaction_grid"]["columns"]
    assert (a["level"], b["level"]) == ("a", "b")
    assert (a["with"]["value"], a["with"]["n"], a["with"]["items"]) == (50.0, 10, 20)
    assert (b["with"]["value"], b["with"]["n"], b["with"]["items"]) == (20.0, 20, 100)
    assert (a["without"]["value"], a["without"]["items"]) == (0.0, 60)
    assert (b["without"]["value"], b["without"]["items"]) == (50.0, 60)
    for side in ("with", "without"):
        parts = [column[side] for column in (a, b)]
        group = result[side]
        assert sum(part["n"] for part in parts) == group["n"]
        assert sum(part["items"] for part in parts) == group["items"]
        mean = sum(part["value"] * part["items"] for part in parts) / group["items"]
        assert mean == pytest.approx(group["value"])
    # The with group's 30 errors over 120 spans: 25%, which a mean of the
    # cells weighted by traces (30%) would miss.
    assert result["with"]["value"] == pytest.approx(25.0)


def test_grid_columns_are_the_levels_with_the_most_traces():
    cells = [
        # Model z leads on traffic only through the group without the change,
        # in two rows; a has more rows and the most traces with the change.
        cell(DAY1, True, 3, 2, model_set="z"),
        cell(DAY1, False, 30, 10, model_set="z"),
        cell(DAY1, True, 9, 1, model_set="a"),
        cell(DAY1, False, 8, 2, model_set="a"),
        cell(DAY2, True, 5, 5, model_set="a"),
        cell(DAY2, False, 5, 5, model_set="a"),
        cell(DAY1, True, 10, 5, model_set="m"),
        cell(DAY2, False, 10, 5, model_set="m"),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    # z: 45 traces, a: 40, m: 30.
    columns = result["interaction_grid"]["columns"]
    assert [column["level"] for column in columns] == ["z", "a"]
    assert columns[0]["without"]["n"] == 40 and columns[0]["with"] is None
    assert columns[1]["with"]["n"] == 20 and columns[1]["without"]["n"] == 20


def test_a_grid_cell_under_the_minimum_traces_is_null():
    result, _ = run_compare(
        grid_cells(small=True), dims=[sql.DAY, sql.MODEL], candidate=PROMPT
    )
    _, b = result["interaction_grid"]["columns"]
    assert b["level"] == "b"
    # Five traces are too few to show; the change's own 50 still show.
    assert b["without"] is None
    assert b["with"]["n"] == 50


def test_a_model_change_is_gridded_by_prompt_version():
    cells = [
        cell(DAY1, True, 45, 5, prompt_set="v1"),
        cell(DAY1, False, 40, 10, prompt_set="v1"),
        cell(DAY1, True, 20, 10, prompt_set="v2"),
        cell(DAY1, False, 15, 15, prompt_set=""),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.PROMPT], candidate=MODEL)
    grid = result["interaction_grid"]
    assert grid["by"] == "prompt"
    # v2 and "(not set)" tie at 30 traces; the set level takes the column.
    assert [column["level"] for column in grid["columns"]] == ["v1", "v2"]
    v1, v2 = grid["columns"]
    assert v1["with"]["value"] == 90.0 and v1["without"]["value"] == 80.0
    assert v2["with"]["n"] == 30 and v2["without"] is None


def test_no_grid_without_the_other_lane_or_a_shared_day():
    # A prompt change balanced on the day alone has no model level per row.
    day_only, _ = run_compare(grid_cells(), dims=[sql.DAY], candidate=PROMPT)
    assert day_only["interaction_grid"] is None
    # A model change's other lane is the prompt, so the models are no grid.
    models, _ = run_compare(grid_cells(), dims=[sql.DAY, sql.MODEL], candidate=MODEL)
    assert models["interaction_grid"] is None
    apart = [cell(DAY1, True, 45, 5, model_set="a"), cell(DAY2, False, 40, 10)]
    split, _ = run_compare(apart, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    assert split["days"] == 0 and split["interaction_grid"] is None


def test_the_sides_name_what_each_group_ran_on_the_candidate_lane():
    both = "openai/gpt-4o, openai/gpt-5"
    cells = [
        cell(DAY1, True, 35, 15, side_levels=[("openai/gpt-5", 40, 0), (both, 10, 0)]),
        cell(
            DAY1,
            False,
            35,
            15,
            side_levels=[("openai/gpt-4o", 0, 40), ("anthropic/claude", 0, 10)],
        ),
        cell(DAY2, False, 99, 0),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.PROMPT])
    assert result["with"]["n"] == 50 and result["without"]["n"] == 50
    assert result["sides"] == {
        "by": "model",
        "with_dist": {
            "openai/gpt-5": 0.8,
            both: 0.2,
            "openai/gpt-4o": 0.0,
            "anthropic/claude": 0.0,
        },
        "without_dist": {
            "openai/gpt-5": 0.0,
            both: 0.0,
            "openai/gpt-4o": 0.8,
            "anthropic/claude": 0.2,
        },
    }
    # With no day both groups ran, there is nothing to set side by side.
    apart = [cells[0], {**cells[1], "day": DAY2}]
    split, _ = run_compare(apart)
    assert split["days"] == 0 and split["sides"] is None


def test_the_sides_keep_the_smaller_groups_only_set():
    # A wide rollout on twelve sets; the control group ran one set that is
    # small next to every one of them.
    sets = [f"openai/gpt-5-{n:02d}" for n in range(12)]
    cells = [
        cell(DAY1, True, 120, 120, side_levels=[(one, 20, 0) for one in sets[:10]]),
        cell(DAY1, False, 10, 0, side_levels=[("openai/gpt-4o", 0, 10)]),
    ]
    result, _ = run_compare(cells)
    sides = result["sides"]
    assert sides["without_dist"]["openai/gpt-4o"] == 1.0
    assert "(other)" not in sides["without_dist"]
    assert sides["with_dist"]["openai/gpt-4o"] == 0.0
    # The larger group still shows its ten largest sets and the rest.
    assert sides["with_dist"]["(other)"] == pytest.approx(40 / 240, abs=1e-4)
    assert sum(1 for level in sides["with_dist"] if level in sets) == 10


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
    assert query.count("LEFT JOIN") == 1
    assert "groupUniqArrayIf(toString(assumeNotNull(latest_prompt_version_id))" in query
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


def test_the_comparison_read_gets_its_own_longer_cap():
    # One statement reads every span of the window, so it gets more than
    # the lanes' cap, and only while it runs.
    caps = []

    def run(query, params):
        caps.append(events.read_cap_ms())
        return [cell(DAY1, True, 30, 20), cell(DAY1, False, 25, 25)]

    compare.compare(PROJECT, PASS_RATE, START, END, MODEL, (), run)
    assert caps == [compare.READ_CAP_MS]
    assert compare.READ_CAP_MS > events.READ_CAP_MS
    assert events.read_cap_ms() == events.READ_CAP_MS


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
    # Spans are pruned to the window's hours, then the window and liveness
    # apply to each span's newest version.
    assert "toStartOfHour(start_time) < %(end_hour)s" in query
    assert "WHERE latest_is_deleted = 0" in query
    assert "latest_start_time < %(end)s" in query
    assert params["end_hour"] == datetime(2026, 12, 1)
    if metric is PASS_RATE:
        assert "custom_eval_config_id = toUUID(%(config_id)s)" in query
        assert "created_at >= %(start)s AND created_at < %(end)s" in query
        assert "toStartOfHour(start_time) >= %(trace_start_hour)s" in query
        assert "latest_start_time >= %(trace_start)s" in query
        assert params["config_id"] == "c1"
        assert params["trace_start"] == datetime(2026, 11, 23)
        assert params["trace_start_hour"] == datetime(2026, 11, 23)
        assert "FINAL" not in query and "LIMIT 1 BY id" in query
    else:
        assert "toStartOfHour(start_time) >= %(start_hour)s" in query
        assert "latest_start_time >= %(start)s" in query
        assert params["start_hour"] == datetime(2026, 11, 24)
        assert "config_id" not in params


@pytest.mark.parametrize("metric", [PASS_RATE, ERROR_RATE])
def test_each_trace_carries_the_other_measures_in_the_same_bounded_read(metric):
    query, params = sql.compare_query(
        "p1", metric, START, END, PROMPT, [sql.DAY, sql.MODEL]
    )
    for per_trace in (
        "AS latency_root",
        "toFloat64(countIf((latest_parent_span_id IS NULL OR "
        "latest_parent_span_id = '')) > 0) AS rooted",
        "toFloat64(countIf(latest_observation_type = 'llm')) AS llm_n",
        "toFloat64(ifNull(usage_metrics.5, 0)) AS output_tokens_sum",
        "toFloat64(countIf(latest_observation_type = 'tool')) AS tool_n",
        # Each span's newest version, by its whole storage key.
        "argMax(tuple(start_time, parent_span_id, name, status,",
        "GROUP BY project_id, observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id",
        # Output tokens follow the materialized trace usage rule.
        "AS trace_usage_metrics",
        "ARRAY JOIN trace_usage_metrics AS usage_metrics",
        "usage_metrics.5 AS usage_completion_tokens",
    ):
        assert per_trace in query
    assert "AS usage_spans" not in query
    assert "AS repeated_usage_ids" not in query
    assert "AS billable_usage_spans" not in query
    for total in (
        "sum(latency_root) AS l_sum",
        "sum(rooted) AS r_sum",
        "sum(llm_n) AS g_sum",
        "sum(output_tokens_sum) AS o_sum",
        "sum(tool_n) AS t_sum",
    ):
        assert total in query
    if metric is PASS_RATE:
        # The eval's traces carry them through from the spans they joined.
        for column in ("latency_root", "rooted", "llm_n", "output_tokens_sum"):
            assert f"ran.{column} AS {column}" in query
        assert "ran.tool_n AS tool_n" in query
    # The measures ride on the one statement; its bounds and caps are the same.
    assert query.count("FROM spans PREWHERE") == 2
    assert "has(attrs_string.keys, 'fi.usage.contribution')" in query
    assert query.count("SETTINGS") == 1
    for bound in (
        "project_id = %(project_id)s",
        "start_time < %(end)s",
        "is_deleted = 0",
        "max_bytes_to_read = %(read_bytes)s",
        "read_overflow_mode = 'throw'",
        "max_result_rows = %(result_rows)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query
    if metric is PASS_RATE:
        assert "custom_eval_config_id = toUUID(%(config_id)s)" in query
        assert "created_at >= %(start)s AND created_at < %(end)s" in query
        assert "start_time >= %(trace_start)s" in query
    else:
        assert "start_time >= %(start)s" in query
    # The groups are still defined by the LLM spans' linked versions.
    assert "latest_prompt_version_id IS NOT NULL) AS prompts" in query
    assert params["read_bytes"] == 4 * 1024**3 and params["result_rows"] == 50_000


@pytest.mark.parametrize("metric", [PASS_RATE, ERROR_RATE])
@pytest.mark.parametrize("minutes,extra_hours", [(0, 0), (15, 1)])
def test_span_storage_bound_ends_at_the_hour_ceiling(metric, minutes, extra_hours):
    end = END + timedelta(minutes=minutes)
    query, params = sql.compare_query("p1", metric, START, end, PROMPT, [])
    assert "toStartOfHour(start_time) < %(end_hour)s" in query
    assert params["end_hour"] == END.replace(tzinfo=None) + timedelta(hours=extra_hours)
    assert params["end"] == end.replace(tzinfo=None)


def test_the_result_matches_its_serializer():
    cells = grid_cells(small=True)
    cells[0]["side_levels"] = [("", 101, 55)]
    result, _ = run_compare(
        cells,
        dims=[sql.DAY, sql.MODEL],
        candidate=PROMPT,
    )
    assert set(result) == set(WhyCompareResultSerializer().get_fields())
    # A grid with a null cell, and no grid or sides at all, fit the contract.
    assert result["interaction_grid"]["columns"][1]["without"] is None
    empty = {**result, "interaction_grid": None, "sides": None}
    for checked in (result, empty):
        response = WhyCompareResponseSerializer(
            data={"status": True, "result": checked}
        )
        assert response.is_valid(), response.errors
    shown = WhyCompareResultSerializer(result).data
    assert shown["interaction_grid"]["columns"][1]["without"] is None
    assert shown["interaction_grid"]["columns"][0]["with"]["n"] == 50
    assert shown["interaction_grid"]["columns"][0]["with"]["items"] == 50
    assert shown["sides"]["by"] == "prompt"
    assert shown["sides"]["with_dist"] == {"(not set)": 1.0}
    assert [row["metric"] for row in shown["also_moved"]] == [
        "error_rate",
        *OTHER_MEASURES,
    ]


def test_a_score_eval_counts_each_finite_score_in_points():
    metric = {"type": "eval_metric", "id": "c1", "output": SCORE}
    query, _ = sql.compare_query("p1", metric, START, END, MODEL, [])
    # A score counts times 100, in the points its series reads; a NaN or
    # infinite score, or an errored or pending row, is left out, so no sum is
    # ever non-finite.
    assert "assumeNotNull(output_float) * 100 AS item" in query
    assert (
        "output_float IS NOT NULL AND isFinite(output_float) AND row_completed" in query
    )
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
        *OTHER_MEASURES,
    ]
    # Both cells of the one prompt version have 50 traces each way.
    grid = result["interaction_grid"]
    assert grid["by"] == "prompt"
    assert grid["columns"] == [
        {
            "level": "v1",
            "with": {
                "value": 60.0,
                "n": 50,
                "items": 50,
                "ci": pytest.approx(ci(0.6, 50)),
            },
            "without": {
                "value": 50.0,
                "n": 50,
                "items": 50,
                "ci": pytest.approx(ci(0.5, 50)),
            },
        }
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
    assert "assumeNotNull(output_float) * 100 AS item" in seen[0][0]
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
        "daily": [],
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
def test_compare_api_reads_only_a_workspace_the_caller_may_read(
    user, organization, workspace, observe_project, licensed, monkeypatch
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.filter(user=member).update(is_active=False)
    resolved_workspace = None
    initial = APIView.initial

    def resolve_scope(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = resolved_workspace
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", resolve_scope)

    def post(caller):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=caller)
        errors = {
            "project_id": str(observe_project.id),
            "metric": {"type": "system_metric", "id": "error_rate"},
            "start": "2026-11-24T00:00:00Z",
            "end": "2026-12-01T00:00:00Z",
            "candidate": {"kind": "model", "value": "openai/gpt-5"},
        }
        return client.post(COMPARE, errors, format="json")

    # A member of no workspace is refused before anything is read.
    response = post(member)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert seen == []
    # An owner reads every workspace of the organization.
    response = post(user)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(seen) == 1
    # A workspace grant applies when the request selects that workspace.
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
        },
    )
    assert post(member).status_code == status.HTTP_404_NOT_FOUND
    assert len(seen) == 1
    resolved_workspace = workspace
    assert post(member).status_code == status.HTTP_200_OK
    assert len(seen) == 2

    Project.no_workspace_objects.filter(pk=observe_project.pk).update(workspace=None)
    assert post(member).status_code == status.HTTP_200_OK
    assert post(user).status_code == status.HTTP_200_OK
    grant = WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    )
    grant.update(is_active=False)
    assert post(member).status_code == status.HTTP_404_NOT_FOUND
    grant.update(is_active=True)
    resolved_workspace = None
    assert post(member).status_code == status.HTTP_404_NOT_FOUND
    assert len(seen) == 4
    assert post(user).status_code == status.HTTP_200_OK

    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_default=False)
    assert post(member).status_code == status.HTTP_404_NOT_FOUND
    assert len(seen) == 5
    assert post(user).status_code == status.HTTP_200_OK

    Project.no_workspace_objects.filter(pk=observe_project.pk).update(
        workspace=workspace
    )
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    resolved_workspace = workspace
    assert post(member).status_code == status.HTTP_404_NOT_FOUND
    resolved_workspace = None
    assert post(user).status_code == status.HTTP_404_NOT_FOUND
    assert len(seen) == 6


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
def test_compare_api_compares_an_agent_release_by_the_release_its_spans_name(
    auth_client, observe_project, licensed, monkeypatch
):
    asked = []

    def compared(project, metric, start, end, candidate, balance_on, run=None):
        asked.append((candidate, balance_on))
        found = compare.summarise(metric, [], candidate["kind"], balance_on)
        return {**found, "skipped_session_rows": 0}

    monkeypatch.setattr(compare, "compare", compared)
    request = {
        "project_id": str(observe_project.id),
        "metric": ERROR_RATE,
        "start": "2026-11-24T00:00:00Z",
        "end": "2026-12-01T00:00:00Z",
        "candidate": {"kind": "agent", "value": "Agent 1.9"},
    }
    response = auth_client.post(COMPARE, request, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    # The agent lane's release is read as the release its spans carry, and
    # balanced on the model, as an explanation compares it.
    candidate, balance_on = asked[0]
    assert candidate == {"kind": sql.RELEASE, "value": "Agent 1.9"}
    assert balance_on == ["day", "model"]
    # Any other kind is still refused.
    other = {**request, "candidate": {"kind": "tool", "value": "refund.create"}}
    assert auth_client.post(COMPARE, other, format="json").status_code == 400


@pytest.mark.django_db
def test_compare_api_refuses_an_ask_answer_before_any_read(
    auth_client, observe_project, licensed, monkeypatch
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    answer = {
        "type": "ask_answer",
        "task_id": str(uuid.uuid4()),
        "config_id": str(uuid.uuid4()),
        "label": "No",
    }
    request = {
        "project_id": str(observe_project.id),
        "metric": answer,
        "start": "2026-11-24T00:00:00Z",
        "end": "2026-12-01T00:00:00Z",
        "candidate": {"kind": "model", "value": "openai/gpt-5"},
    }
    response = auth_client.post(COMPARE, request, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert b"An Ask answer cannot be compared." in response.content
    assert seen == []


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
