"""Splitting a metric change by segment: contributions that add up to the
change after rounding, mix and behaviour, the even rule, bounded reads with a
bound attribute key, a cost change as tokens per trace times cost per token
with the traces on each side, and the API's keys, licence, project scope and
read-only access."""

import json
import math
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.apps import apps
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import query_service
from tracer.services.clickhouse.v2.query_builders import why_decompose
from tracer.services.why import decompose, events
from tracer.views.why import WhyDecomposeView

DECOMPOSE = "/tracer/why/decompose/"
T0 = datetime(2026, 11, 20, tzinfo=UTC)
BEFORE = (T0, T0 + timedelta(days=7))
AFTER = (T0 + timedelta(days=7), T0 + timedelta(days=11))
ERROR_RATE = {"type": "system_metric", "id": "error_rate"}
COST = {"type": "system_metric", "id": "cost"}
MEAN_SCORE = {"type": "eval_metric", "id": "c1", "output": SCORE}
PASS_RATE = {"type": "eval_metric", "id": "c1", "output": PASS_FAIL}


def seg(value, n0, mean0, n1, mean1, sd=0.0):
    """One read row: ``n`` units per side at a mean, spread by ``sd``. A value
    of None is the units without the attribute."""
    return {
        "has_value": int(value is not None),
        "segment": value or "",
        "n0": n0,
        "s0": n0 * mean0,
        "q0": n0 * (mean0**2 + sd**2),
        "n1": n1,
        "s1": n1 * mean1,
        "q1": n1 * (mean1**2 + sd**2),
    }


def rate(value, n0, pct0, n1, pct1):
    """One read row of a 0/100 metric: ``n`` units per side, ``pct`` percent
    of them at 100 and the rest at 0."""
    return {
        **seg(value, n0, pct0, n1, pct1),
        "q0": 100.0 * n0 * pct0,
        "q1": 100.0 * n1 * pct1,
    }


ROWS = [
    seg("email", 100, 20, 120, 60, sd=40),
    seg("chat", 200, 10, 150, 15, sd=30),
    seg("phone", 50, 30, 30, 28),
    seg("web", 0, 0, 25, 40),
    seg("fax", 40, 50, 0, 0),
    seg("sms", 10, 40, 10, 39),
    seg(None, 20, 25, 15, 30),
]


def split(rows, metric=ERROR_RATE, top=decompose.TOP):
    """The split of ``rows``, read for ``metric``. Error rate is a 0/100
    metric, so its rows' ranges are Wilson ranges."""
    project = SimpleNamespace(id="p1")
    return decompose.build(
        project, metric, BEFORE, AFTER, "attr:channel", top, run=lambda *_: rows
    )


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


@pytest.fixture
def reads(monkeypatch):
    """Every read the API makes, answered with ROWS."""
    seen = []

    def rows(sql, params):
        seen.append((sql, params))
        return ROWS

    monkeypatch.setattr(events, "connected_rows", rows)
    return seen


def body(project, **changes):
    return {
        "project_id": str(project.id),
        "metric": ERROR_RATE,
        "before": {"start": "2026-11-20T00:00:00Z", "end": "2026-11-27T00:00:00Z"},
        "after": {"start": "2026-11-27T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        "segment_key": "attr:channel",
        **changes,
    }


def test_contributions_add_up_to_the_change_exactly_after_rounding():
    result = split(ROWS)
    n0 = sum(row["n0"] for row in ROWS)
    n1 = sum(row["n1"] for row in ROWS)
    before = sum(row["s0"] for row in ROWS) / n0
    after = sum(row["s1"] for row in ROWS) / n1
    assert result["unit"] == "%"
    assert result["before"] == pytest.approx(before)
    assert result["delta"] == pytest.approx(after - before)
    rows = result["segments"]
    # The four rows carrying most of the change, then Other for the rest.
    assert len(rows) == 5 and rows[-1]["kind"] == decompose.OTHER
    assert rows[-1]["key"] is None
    assert sum(r["contribution"] for r in rows) == pytest.approx(result["delta"])
    parts = result["mix_part"] + result["behaviour_part"]
    assert parts == pytest.approx(result["delta"])
    assert sum(r["mix"] for r in rows) == pytest.approx(result["mix_part"])
    assert result["folded"] is False
    # Had the units come in the before window's proportions.
    counterfactual = result["counterfactual_value"]
    assert counterfactual == pytest.approx(after - result["mix_part"])
    assert counterfactual == pytest.approx(before + result["behaviour_part"])
    # Displayed in whole points or tenths, the rows add up to the displayed
    # change exactly.
    scale = 10 ** result["digits"]
    shown = [round(r["contribution_display"] * scale) for r in rows]
    assert sum(shown) == round(result["delta_display"] * scale)
    assert result["delta_display"] == pytest.approx(result["delta"], abs=0.5)
    # The change rose, so the rows carrying most of the rise come first.
    values = [r["contribution"] for r in rows[:-1]]
    assert values == sorted(values, reverse=True)


def test_rounding_gives_the_missing_units_to_the_largest_remainders():
    assert decompose.largest_remainder([1.4, 1.4, 1.4], 4.2, 0) == ([2, 1, 1], 4)
    # Mixed signs: every part rounds to its nearest whole, and they still add up.
    parts, total = decompose.largest_remainder([-2.6, -1.7, 0.6], -3.7, 0)
    assert (parts, total) == ([-3, -2, 1], -4)
    parts, total = decompose.largest_remainder([0.05, 0.05, -0.02], 0.08, 1)
    assert (parts, total) == ([0.1, 0.0, 0.0], 0.1)
    # An exact half rounds away from zero, either way.
    assert decompose.largest_remainder([6.25, 6.25], 12.5, 0) == ([7, 6], 13)
    assert decompose.largest_remainder([-6.25, -6.25], -12.5, 0) == ([-6, -7], -13)


def test_a_split_where_every_row_moves_with_the_whole_is_even():
    result = split([seg("plus", 100, 80, 100, 70, 20), seg("free", 100, 60, 100, 50)])
    assert result["delta"] == pytest.approx(-10)
    assert result["even"] is True and result["score"] == pytest.approx(0)
    assert result["worst"] is None
    assert not any(row["worst"] for row in result["segments"])


def test_one_row_far_from_the_whole_change_is_uneven():
    rows = [seg("email", 1000, 80, 1000, 50), seg("chat", 1000, 60, 1000, 58)]
    result = split(rows)
    assert result["even"] is False and result["worst"] == "email"
    email = result["segments"][0]
    assert email["key"] == "email" and email["worst"] is True
    assert email["change"] == pytest.approx(-30)
    assert [row["worst"] for row in result["segments"]] == [True, False]
    # Chat sits as far from the whole change, the other way; read in either
    # order, the row moving further with the change is the worst.
    result = split(rows[::-1])
    assert result["worst"] == "email"


def test_the_worst_row_is_the_one_that_moved_furthest_the_change_s_way():
    # A drop of 10: a fell 16 and b rose 2. b sits further from the whole
    # change, but a moved with it.
    result = split([seg("a", 2000, 80, 2000, 64), seg("b", 1000, 50, 1000, 52)])
    assert result["delta"] == pytest.approx(-10)
    assert result["even"] is False and result["worst"] == "a"
    # a rose 10, further from the whole change than b, which fell 25.
    result = split([seg("a", 300, 40, 300, 50), seg("b", 400, 70, 400, 45)])
    assert result["delta"] == pytest.approx(-10)
    assert result["worst"] == "b"
    # Every uneven row moved against the drop, a rose 10 and c 2, so the
    # furthest is the worst.
    rows = [seg("a", 1000, 50, 1000, 60), seg("c", 1000, 50, 1000, 52)]
    rows.append({**seg(None, 1000, 80, 1000, 38), "rest": 1})
    result = split(rows)
    assert result["delta"] == pytest.approx(-10)
    assert result["even"] is False and result["worst"] == "a"
    c = next(row for row in result["segments"] if row["key"] == "c")
    assert abs(c["change"] + 10) > c["range"]


def test_a_row_thin_before_the_change_counts_on_its_units_after_it():
    # 20 units before and 400 after, 30 points down while the segments fell 5
    # on the whole, and further off than its own range.
    rows = [seg("email", 20, 80, 400, 50, 40), seg("chat", 2000, 60, 2000, 60)]
    result = split(rows)
    assert result["delta"] == pytest.approx(-1.865, abs=0.001)
    assert result["even"] is False and result["worst"] == "email"


def test_small_rows_and_rows_inside_their_own_range_keep_a_split_even():
    small = split([seg("fax", 20, 80, 20, 50), seg("chat", 500, 60, 500, 59)])
    assert small["even"] is True
    # About 10 points off the whole change, but its own 95% range is wider.
    noisy = split([seg("sms", 40, 50, 40, 38, 40), seg("chat", 500, 60, 500, 59)])
    assert noisy["even"] is True
    sms = next(row for row in noisy["segments"] if row["key"] == "sms")
    # Error rate is a rate: each side reaches as far as its Wilson interval.
    assert sms["range"] == pytest.approx(21.40, abs=0.01)


def test_segments_on_one_side_only_are_all_mix():
    result = split([seg("chat", 100, 80, 100, 80), seg("voice", 0, 0, 100, 40)])
    assert result["delta"] == pytest.approx(-20)
    assert result["mix_part"] == pytest.approx(-20)
    assert result["behaviour_part"] == pytest.approx(0)
    # Last week's kinds of requests were all chat, which held at 80.
    assert result["counterfactual_value"] == pytest.approx(80)
    voice = result["segments"][0]
    assert voice["key"] == "voice" and voice["r0"] is None and voice["change"] is None
    # Chat never moved, so the drop is not uneven and chat is not the worst.
    assert result["even"] is True and result["worst"] is None
    assert not any(row["worst"] for row in result["segments"])


def test_a_change_that_is_all_mix_is_even():
    # Each segment holds its mean; only their shares move, so the whole rises
    # 20 points with no segment moving at all.
    result = split([seg("a", 100, 50, 500, 50), seg("b", 900, 0, 500, 0)])
    assert result["delta"] == pytest.approx(20)
    assert result["mix_part"] == pytest.approx(20)
    assert result["behaviour_part"] == pytest.approx(0)
    assert result["even"] is True and result["worst"] is None
    assert result["score"] == pytest.approx(0)
    assert not any(row["worst"] for row in result["segments"])


def test_mix_and_behaviour_split_rows_whose_share_and_mean_both_move():
    # Both segments rose, a by 2 and b by 5, but the units moved to b, which
    # sits far lower, so the whole fell 19.6.
    result = split([seg("a", 800, 90, 200, 92), seg("b", 200, 50, 800, 55)])
    assert result["before"] == pytest.approx(82)
    assert result["delta"] == pytest.approx(-19.6)
    # mix = (0.2 - 0.8) * 90 + (0.8 - 0.2) * 50; behaviour = 0.2 * 2 + 0.8 * 5.
    assert result["mix_part"] == pytest.approx(-24)
    assert result["behaviour_part"] == pytest.approx(4.4)
    assert result["counterfactual_value"] == pytest.approx(86.4)
    rows = {row["key"]: row for row in result["segments"]}
    assert rows["a"]["mix"] == pytest.approx(-4.8)
    assert rows["a"]["behaviour"] == pytest.approx(0.4)
    assert rows["b"]["mix"] == pytest.approx(-19.2)
    assert rows["b"]["behaviour"] == pytest.approx(4.0)
    # Within segments the change is a rise of 4.4 on the whole, and both rows
    # sit within 3 points of it, so the split is even though the whole fell.
    assert result["even"] is True and result["worst"] is None
    assert result["score"] == pytest.approx(0.2 * 2.4**2 + 0.8 * 0.6**2)


def test_the_worst_row_follows_the_segments_way_when_mix_turns_the_whole():
    # Within segments the change is a rise of 4: a rose 12, b fell 20. The new
    # segment at 20 turns the whole into a drop of 16.4. a is the row that
    # moved furthest the segments' way; b only sits the other side of it.
    rows = [seg("a", 5000, 50, 3000, 62), seg("b", 5000, 50, 1000, 30)]
    rows.append(seg("c", 0, 0, 6000, 20))
    result = split(rows)
    assert result["delta"] == pytest.approx(-16.4)
    assert result["even"] is False and result["worst"] == "a"
    assert [row["key"] for row in result["segments"] if row["worst"]] == ["a"]
    # a rose 10 and b fell 10, so within segments nothing moved on the whole;
    # the new segment makes the whole a drop, and b moved furthest down.
    rows = [seg("a", 1000, 50, 1000, 60), seg("b", 1000, 50, 1000, 40)]
    rows.append(seg("c", 0, 0, 1000, 20))
    result = split(rows)
    assert result["delta"] == pytest.approx(-10)
    assert result["behaviour_part"] == pytest.approx(0)
    assert result["even"] is False and result["worst"] == "b"


def test_a_side_with_too_few_units_has_no_range_and_keeps_a_split_even():
    # One span before the change, at 0, and 40 after it at 20: a single unit
    # has no spread to measure, so the row cannot make the split uneven.
    thin = {**seg("beta", 1, 0, 40, 20, sd=40), "q0": 0.0}
    result = split([thin, seg("flat", 10000, 5, 10000, 5)])
    assert result["even"] is True and result["worst"] is None
    beta = next(row for row in result["segments"] if row["key"] == "beta")
    assert beta["change"] == pytest.approx(20) and beta["range"] is None
    # Two passes before and 80% of 30 after: no spread before either.
    thin = {**seg("beta", 2, 100, 30, 80, sd=40), "q0": 2 * 100.0**2}
    result = split([thin, seg("flat", 10000, 95, 10000, 95)])
    assert result["even"] is True and result["worst"] is None


@pytest.mark.parametrize("metric", [ERROR_RATE, PASS_RATE])
@pytest.mark.parametrize("n0", [10, 15, 29])
def test_a_rate_side_all_at_zero_still_has_a_range(n0, metric):
    # No errors on 10 to 29 spans before the change and 5% of 400 after (or
    # no passes and 5% passing). Every unit before is at 0, but 0 of 15 is
    # still consistent with a rate near 20%, so the 5-point move sits inside
    # the row's range.
    rows = [rate("beta", n0, 0, 400, 5), rate("flat", 10000, 5, 10000, 5)]
    result = split(rows, metric)
    assert result["even"] is True and result["worst"] is None
    beta = next(row for row in result["segments"] if row["key"] == "beta")
    assert beta["range"] > beta["change"] > decompose.MIN_POINTS


def test_a_rate_side_has_a_range_from_ten_units():
    # No errors before the change and 60% of 400 after it. Nine units before
    # have no range, so the row cannot make the split uneven; ten have one.
    flat = rate("flat", 10000, 5, 10000, 5)
    result = split([rate("beta", 9, 0, 400, 60), flat])
    beta = next(row for row in result["segments"] if row["key"] == "beta")
    assert beta["range"] is None
    assert result["even"] is True and result["worst"] is None
    result = split([rate("beta", 10, 0, 400, 60), flat])
    beta = next(row for row in result["segments"] if row["key"] == "beta")
    assert beta["range"] == pytest.approx(28.18, abs=0.01)
    assert result["even"] is False and result["worst"] == "beta"
    # Clearly uneven: no errors on 200 spans before and 20% of 400 after.
    result = split([rate("beta", 200, 0, 400, 20), flat])
    assert result["even"] is False and result["worst"] == "beta"


def test_a_mean_score_keeps_the_normal_range_and_a_wilson_one_for_equal_values():
    # A mean score is not a rate: about 10 points off the whole change, inside
    # half the normal 95% interval of each side.
    rows = [seg("sms", 40, 50, 40, 38, 40), seg("chat", 500, 60, 500, 59, 10)]
    result = split(rows, MEAN_SCORE)
    sms = next(row for row in result["segments"] if row["key"] == "sms")
    assert sms["range"] == pytest.approx(17.53, abs=0.01)
    assert result["even"] is True
    # Every row scored 50 before the change: no spread is seen, so that side
    # takes the Wilson reach at 50 on 15 units (22.58) and the row stays
    # within it, though it fell 10.
    thin = {**seg("beta", 15, 50, 400, 40, 20), "q0": 15 * 50.0**2}
    result = split([thin, seg("flat", 10000, 50, 10000, 50, 10)], MEAN_SCORE)
    beta = next(row for row in result["segments"] if row["key"] == "beta")
    assert beta["change"] == pytest.approx(-10)
    assert beta["range"] == pytest.approx(22.66, abs=0.01)
    assert result["even"] is True and result["worst"] is None


def test_a_mean_score_side_all_at_one_value_still_bounds_a_large_move():
    # m2 scored 80 (sd 10) on 500 rows before and 0 on all 500 after. The
    # after side has no spread, but on 500 units its Wilson reach at 0 is
    # under a point, so a fall of 80 is far outside the row's range. The flat
    # row is large enough to stay within 3 points of the typical change, so
    # only m2 can make the split uneven.
    flat = seg("flat", 100000, 50, 100000, 50, 10)
    m2 = {**seg("m2", 500, 80, 500, 0, sd=10), "q1": 0.0}
    result = split([m2, flat], MEAN_SCORE)
    row = next(row for row in result["segments"] if row["key"] == "m2")
    assert row["range"] == pytest.approx(1.16, abs=0.01)
    assert result["even"] is False and result["worst"] == "m2"
    # A 0/1 score at 100 points on every one of 1000 rows after behaves alike.
    top = {**seg("m3", 500, 40, 1000, 100, sd=10), "q1": 1000 * 100.0**2}
    result = split([top, flat], MEAN_SCORE)
    assert result["even"] is False and result["worst"] == "m3"


def test_rows_that_tie_resolve_the_same_whatever_the_read_order():
    # a and b each went from no errors on 200 spans to 10% of 200: the same
    # change, contribution and size, and both uneven.
    rows = [rate("a", 200, 0, 200, 10), rate("b", 200, 0, 200, 10)]
    flat = rate("flat", 10000, 5, 10000, 5)
    for order in ([*rows, flat], [rows[1], rows[0], flat]):
        result = split(order, top=1)
        assert result["even"] is False and result["worst"] == "a"
        shown = result["segments"]
        assert [row["key"] for row in shown] == ["a", None]
        assert shown[0]["worst"] is True and shown[1]["kind"] == decompose.OTHER
    # c and d each went from no errors on 200 spans to 2% of 200: tied, and
    # within 3 points of the whole, so neither is the worst. The one top place
    # goes to c by its key, in either read order.
    rows = [rate("c", 200, 0, 200, 2), rate("d", 200, 0, 200, 2)]
    for order in ([*rows, flat], [rows[1], rows[0], flat]):
        result = split(order, top=1)
        assert result["even"] is True and result["worst"] is None
        assert [row["key"] for row in result["segments"]] == ["c", None]
    # The read orders rows of the same size by their segment too.
    for sql, _ in (
        why_decompose.span_segments_query(
            "p1", "error_rate", BEFORE, AFTER, "attr:channel"
        ),
        why_decompose.eval_segments_query(
            "p1", "c1", PASS_FAIL, BEFORE, AFTER, "attr:channel"
        ),
    ):
        assert "ORDER BY n0 + n1 DESC, rest, has_value, segment" in sql


def test_the_worst_row_is_shown_and_named_even_when_it_carries_little():
    rows = [seg(f"v{i}", 1000, 50, 1000, 48) for i in range(4)]
    # It fell 40 points while the rest fell 2, but it carries the least of the
    # change.
    rows.append(seg("rare", 30, 50, 30, 10))
    result = split(rows)
    assert result["even"] is False and result["worst"] == "rare"
    shown = result["segments"]
    # It takes the last top place, and the row it displaced goes to Other.
    assert len(shown) == 5 and shown[-1]["kind"] == decompose.OTHER
    assert shown[-1]["n0"] == 1000
    assert [row["key"] for row in shown if row["worst"]] == ["rare"]
    scale = 10 ** result["digits"]
    total = sum(round(row["contribution_display"] * scale) for row in shown)
    assert total == round(result["delta_display"] * scale)


def test_segments_the_read_merged_only_ever_go_to_other():
    rows = [seg("chat", 1000, 50, 1000, 40), seg("email", 5, 50, 5, 40)]
    # Many small segments the read folded into one row: 50 units a side and
    # far from the whole change, but never shown on its own or worst.
    rows.append({**seg(None, 50, 50, 50, 10), "rest": 1})
    result = split(rows)
    kinds = [row["kind"] for row in result["segments"]]
    assert kinds == [decompose.VALUE, decompose.VALUE, decompose.OTHER]
    assert result["segments"][-1]["n1"] == 50
    assert result["even"] is True and result["worst"] is None
    assert result["folded"] is True


def test_attribute_segments_never_show_skill_file_read_evidence():
    path = "/srv/skills/pdf-tools/SKILL.md"
    evidence = json.dumps({"files_read": {"path": path}})
    rows = [
        seg("email", 100, 20, 120, 60),
        seg(evidence, 50, 30, 30, 28),
        # Cut short by the read, so it cannot be shown free of evidence.
        seg(evidence[:30], 10, 40, 10, 39),
        seg(None, 20, 25, 15, 30),
    ]
    result = decompose.build(
        SimpleNamespace(id="p1"),
        ERROR_RATE,
        BEFORE,
        AFTER,
        "attr:x.fi.skill",
        run=lambda *_: rows,
    )
    assert path not in str(result)
    assert "files_read" not in str(result)
    by_key = {row["key"]: row for row in result["segments"]}
    assert set(by_key) == {"email", "{}", None}
    # The value that cannot be shown joins the units without one.
    assert by_key[None]["kind"] == decompose.NOT_SET
    assert (by_key[None]["n0"], by_key[None]["n1"]) == (30, 25)


def test_a_key_with_too_many_segments_is_refused():
    rows = [seg(f"v{i}", 30, 50, 30, 50) for i in range(why_decompose.MAX_SEGMENTS)]
    rows.append(seg(None, 1, 0, 1, 0))
    with pytest.raises(decompose.TooManySegments):
        split(rows)


def test_a_non_finite_mean_has_no_change_to_split():
    result = split([seg("chat", 10, float("nan"), 10, 50)])
    assert result["delta"] is None and result["segments"] == []


@pytest.mark.parametrize("n0, n1", [(10, 0), (0, 10)])
def test_a_side_without_units_has_no_change_to_split(n0, n1):
    result = split([seg("chat", n0, 50, n1, 60)])
    assert result["before"] is None and result["after"] is None
    assert result["delta"] is None and result["segments"] == []


def cost(n0=100, s0=68.0, k0=1_000_000, n1=50, s1=41.5, k1=545_000, u0=0, u1=0):
    """The cost read's one row: traces, their cost and their tokens per side,
    and the traces with usage of unknown price. By default $0.68 a trace
    before and $0.83 after, on 10,000 tokens a trace before and 10,900 after,
    all priced."""
    return {
        "n0": n0,
        "s0": s0,
        "k0": k0,
        "u0": u0,
        "n1": n1,
        "s1": s1,
        "k1": k1,
        "u1": u1,
    }


def test_a_cost_change_splits_into_factors_that_multiply_to_it():
    seen = []

    def rows(sql, *_):
        seen.append(sql)
        return [cost()]

    project = SimpleNamespace(id="p1")
    result = decompose.build(project, COST, BEFORE, AFTER, "attr:channel", run=rows)
    assert result["unit"] == "USD/trace"
    assert result["traces"] == {"before": 100, "after": 50}
    assert result["before"] == pytest.approx(0.68)
    assert result["after"] == pytest.approx(0.83)
    assert result["delta"] == pytest.approx(0.15)
    # Cost is not split by segment, so there are no rows to show.
    assert result["segments"] == [] and result["delta_display"] is None
    factors = result["factors"]
    tokens = factors[decompose.TOKENS_PER_TRACE]
    price = factors[decompose.COST_PER_TOKEN]
    assert (tokens["before"], tokens["after"]) == pytest.approx((10_000, 10_900))
    assert tokens["change"] == pytest.approx(0.09)
    assert price["before"] == pytest.approx(0.68 / 10_000)
    assert price["after"] == pytest.approx(0.83 / 10_900)
    assert price["change"] == pytest.approx(0.1198, abs=1e-4)
    # The two multiply to the after/before ratio, so their logs add up to it.
    ratio = result["after"] / result["before"]
    assert (1 + tokens["change"]) * (1 + price["change"]) == pytest.approx(ratio)
    logs = math.log1p(tokens["change"]) + math.log1p(price["change"])
    assert logs == pytest.approx(math.log(ratio))
    # One read: the traces and their sums, never the segment read.
    assert len(seen) == 1 and "trace_usage_metrics" in seen[0]
    assert "segment_rows" not in seen[0]


def test_more_traffic_at_the_same_cost_per_trace_moves_no_factor():
    # Twice the traces, each with the same tokens at the same price: the
    # series' total cost doubles, the split's cost per trace does not.
    row = cost(n0=100, s0=68.0, k0=1_000_000, n1=200, s1=136.0, k1=2_000_000)
    project = SimpleNamespace(id="p1")
    result = decompose.build(project, COST, BEFORE, AFTER, None, run=lambda *_: [row])
    assert result["delta"] == pytest.approx(0.0)
    factors = result["factors"]
    assert factors[decompose.TOKENS_PER_TRACE]["change"] == pytest.approx(0.0)
    assert factors[decompose.COST_PER_TOKEN]["change"] == pytest.approx(0.0)
    # The traces read on each side give back each side's total cost.
    traces = result["traces"]
    assert traces == {"before": 100, "after": 200}
    totals = (result["before"] * traces["before"], result["after"] * traces["after"])
    assert totals == pytest.approx((68.0, 136.0))


@pytest.mark.parametrize(
    "row",
    [
        cost(k0=0),
        cost(k1=0),
        cost(k0=0, k1=0),
        cost(s0=0.0),
        cost(s1=0.0),
        cost(k0=None, s0=None),
    ],
)
def test_a_window_without_tokens_or_cost_gives_no_factors(row):
    project = SimpleNamespace(id="p1")
    result = decompose.build(
        project, COST, BEFORE, AFTER, "attr:channel", run=lambda *_: [row]
    )
    assert result["factors"] is None
    # Cost per trace is still read on both sides.
    assert result["before"] is not None and result["after"] is not None


@pytest.mark.parametrize(
    "row, before, after",
    [
        (cost(n0=0, s0=0.0, k0=0), None, 0.83),
        (cost(n1=0), 0.68, None),
        (None, None, None),
    ],
)
def test_a_window_without_traces_has_no_change_and_no_factors(row, before, after):
    project = SimpleNamespace(id="p1")
    found = [row] if row else []
    result = decompose.build(
        project, COST, BEFORE, AFTER, "attr:channel", run=lambda *_: found
    )
    assert result["factors"] is None and result["delta"] is None
    assert result["segments"] == [] and result["unit"] == "USD/trace"
    # The side with traces keeps its own cost per trace.
    for name, expected in (("before", before), ("after", after)):
        if expected is None:
            assert result[name] is None
        else:
            assert result[name] == pytest.approx(expected)


@pytest.mark.parametrize(
    "unknown, known, missing, value",
    [("u0", "after", "before", 0.83), ("u1", "before", "after", 0.68)],
)
def test_usage_of_unknown_price_withholds_that_side_and_the_factors(
    unknown, known, missing, value
):
    # One trace on a side has usage of unknown price, so that side's cost is
    # not known; the other side keeps its own.
    row = cost(**{unknown: 1})
    project = SimpleNamespace(id="p1")
    result = decompose.build(project, COST, BEFORE, AFTER, None, run=lambda *_: [row])
    assert result["factors"] is None and result["delta"] is None
    assert result[missing] is None
    assert result[known] == pytest.approx(value)
    assert result["traces"] == {"before": 100, "after": 50}


def test_a_known_zero_cost_is_not_unknown():
    # The provider priced every call before the change at zero.
    row = cost(s0=0.0)
    project = SimpleNamespace(id="p1")
    result = decompose.build(project, COST, BEFORE, AFTER, None, run=lambda *_: [row])
    assert result["before"] == 0.0 and result["after"] == pytest.approx(0.83)
    assert result["delta"] == pytest.approx(0.83)
    assert result["factors"] is None


@pytest.mark.parametrize(
    "row",
    [
        # A price per token too small to divide by.
        cost(s0=5e-324),
        # Tokens per trace too small to divide by, and a price too large.
        cost(k0=5e-324),
        # A change in price too large to hold.
        cost(s0=1e-300, s1=1e300, k1=1),
    ],
)
def test_a_factor_too_small_or_large_to_divide_by_gives_no_factors(row):
    project = SimpleNamespace(id="p1")
    result = decompose.build(project, COST, BEFORE, AFTER, None, run=lambda *_: [row])
    assert result["factors"] is None
    assert result["before"] is not None


# A cost change that two changes landing together carry: a prompt version
# and a model switch, in one joint step of the waterfall.
JOINT = [
    {"kind": "anchor", "label": "Before", "value": 0.10},
    {
        "kind": "joint",
        "label": "Prompt v2.4 + claude-haiku-5-5",
        "d": 0.022,
        "event_ids": ["prompt:v24", "model:haiku"],
        "sources": ["prompt", "model"],
    },
    {"kind": "anchor", "label": "After", "value": 0.122},
]


def cost_split(tokens=0.09, price=0.12, key="split"):
    factors = {
        decompose.TOKENS_PER_TRACE: {"before": 1000, "after": 1090, "change": tokens},
        decompose.COST_PER_TOKEN: {"before": 1e-4, "after": 1.12e-4, "change": price},
    }
    return {"segment_key": None, key: {"before": 0.1, "factors": factors}}


def named(saved, key="split"):
    factors = saved[key]["factors"]
    return {
        name: (factor.get("event_id"), factor.get("lane"))
        for name, factor in factors.items()
    }


def test_changes_that_landed_together_each_name_the_factor_they_can_move():
    found = decompose.attribute_factors(cost_split(), JOINT)
    # The prompt moves the tokens a run takes, the model the price per token.
    assert named(found) == {
        decompose.TOKENS_PER_TRACE: ("prompt:v24", "prompt"),
        decompose.COST_PER_TOKEN: ("model:haiku", "model"),
    }
    # The factors' numbers are kept as saved.
    tokens = found["split"]["factors"][decompose.TOKENS_PER_TRACE]
    assert tokens["change"] == 0.09 and tokens["after"] == 1090
    # A topic's cost keeps its factors beside its split, under "factors".
    topic = decompose.attribute_factors(cost_split(key="factors"), JOINT)
    assert named(topic, "factors")[decompose.COST_PER_TOKEN][1] == "model"


def test_a_factor_two_changes_could_move_or_one_that_barely_moved_is_unnamed():
    two_models = [
        {
            "kind": "joint",
            "event_ids": ["model:a", "gateway:b"],
            "sources": ["model", "gateway"],
        }
    ]
    found = decompose.attribute_factors(cost_split(), two_models)
    # Two changes can move the price, and none the tokens.
    assert named(found) == {
        decompose.TOKENS_PER_TRACE: (None, None),
        decompose.COST_PER_TOKEN: (None, None),
    }
    # Tokens per run that moved under 1% moved with no change.
    found = decompose.attribute_factors(cost_split(tokens=0.004), JOINT)
    assert named(found)[decompose.TOKENS_PER_TRACE] == (None, None)
    assert named(found)[decompose.COST_PER_TOKEN] == ("model:haiku", "model")


@pytest.mark.django_db
def test_the_verdict_of_changes_that_landed_together_saves_the_named_factors(
    observe_project, monkeypatch
):
    from tracer.models.why import WhyExplanation
    from tracer.services.why import explain, explanations

    def overlap(*args, **kwargs):
        return {"verdict": {"kind": explain.OVERLAP}, "waterfall": JOINT}

    monkeypatch.setattr(explain, "explain", overlap)
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=explanations.request_for(
            COST, "Cost", T0, T0 + timedelta(days=11), "day"
        ),
        result={"decompose": cost_split()},
    )
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    assert named(explanation.result["decompose"]) == {
        decompose.TOKENS_PER_TRACE: ("prompt:v24", "prompt"),
        decompose.COST_PER_TOKEN: ("model:haiku", "model"),
    }


def test_without_changes_that_landed_together_or_a_cost_split_nothing_is_named():
    one = [{"kind": "step", "event_id": "prompt:v24", "source": "prompt", "d": 1}]
    assert decompose.attribute_factors(cost_split(), one) is None
    assert decompose.attribute_factors(None, JOINT) is None
    assert decompose.attribute_factors({"split": {"segments": []}}, JOINT) is None


@pytest.mark.parametrize("metric", [ERROR_RATE, MEAN_SCORE, PASS_RATE])
def test_other_metrics_have_no_factors(metric):
    result = split(ROWS, metric)
    assert result["factors"] is None and len(result["segments"]) == 5
    assert result["traces"] is None


def test_the_cost_read_is_bounded():
    sql, params = why_decompose.cost_factors_query("p1", BEFORE, AFTER)
    for bound in (
        "project_id = %(project_id)s",
        # The storage hours the windows touch, then each span's newest version
        # held to the exact windows.
        "toStartOfHour(start_time) >= %(start_hour)s",
        "toStartOfHour(start_time) < %(end)s",
        "latest_start_time >= %(start)s AND latest_start_time < %(end)s",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "max_rows_to_group_by = %(group_rows)s",
        "group_by_overflow_mode = 'throw'",
        "max_result_bytes = %(result_bytes)s",
        "trace_usage.4 + trace_usage.5 AS trace_tokens",
        # A trace counts once, on the side its earliest root starts.
        "minIf(latest_start_time, latest_parent_span_id = '') AS root_start",
        "GROUP BY trace_id",
        "ORDER BY _version DESC",
        "LIMIT 1 BY observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id",
        "WHERE latest_is_deleted = 0",
        "AS u0",
        "AS u1",
    ):
        assert bound in sql
    # Each span keeps its newest version before it is held to the windows and
    # deleted spans are left out.
    assert sql.index("LIMIT 1 BY") < sql.index("WHERE latest_is_deleted = 0")
    assert sql.index("LIMIT 1 BY") < sql.index("latest_start_time >= %(start)s")
    assert "AND is_deleted = 0" not in sql and "FINAL" not in sql
    assert "start_time >= %(start)s AND start_time" not in sql
    assert params["project_id"] == "p1"
    assert params["start"] == params["start_hour"] == datetime(2026, 11, 20)
    assert params["end"] == datetime(2026, 12, 1)
    assert params["before_end"] == params["after_start"] == datetime(2026, 11, 27)
    assert params["group_rows"] == why_decompose.MAX_GROUPS
    assert params["result_bytes"] == why_decompose.MAX_RESULT_BYTES


def test_the_cost_read_keeps_fractional_seconds_at_every_bound():
    half = timedelta(milliseconds=500)
    before = (BEFORE[0] + half, BEFORE[1] + half)
    after = (AFTER[0] + 3 * half, AFTER[1] + half)
    sql, params = why_decompose.cost_factors_query("p1", before, after)
    for name in ("start", "before_end", "after_start", "end"):
        assert f"fromUnixTimestamp64Micro(%({name}_exact_us)s, 'UTC')" in sql
        assert f"%({name})s" not in sql
    assert params["start_exact_us"] % 1_000_000 == 500_000
    assert params["after_start_exact_us"] % 1_000_000 == 500_000
    # The storage hours read start on the hour.
    assert params["start_hour"] == datetime(2026, 11, 20)


@pytest.mark.parametrize("key", ["attr:channel", "service_name"])
def test_decompose_reads_are_bounded(key):
    span_sql, params = why_decompose.span_segments_query(
        "p1", "error_rate", BEFORE, AFTER, key
    )
    for bound in (
        "project_id = %(project_id)s",
        "start_time < %(end)s",
        "is_deleted = 0",
        "max_bytes_to_read = %(read_bytes)s",
        "max_rows_to_group_by = %(group_rows)s",
        "max_result_bytes = %(result_bytes)s",
        "substringUTF8(",
    ):
        assert bound in span_sql
    assert params["start"] == datetime(2026, 11, 20)
    assert params["before_end"] == params["after_start"] == datetime(2026, 11, 27)
    if key == "service_name":
        assert "JOIN" not in span_sql
    else:
        # A span without the attribute takes its trace's earliest value; the
        # trace read is bounded the same way.
        assert "LEFT JOIN" in span_sql and "argMin(" in span_sql
        assert "start_time >= %(trace_start)s" in span_sql
        assert params["trace_start"] == datetime(2026, 11, 19)
    eval_sql, params = why_decompose.eval_segments_query(
        "p1", "c1", PASS_FAIL, BEFORE, AFTER, key
    )
    assert "custom_eval_config_id = toUUID(%(config_id)s)" in eval_sql
    assert "FINAL" not in eval_sql and "LIMIT 1 BY id" in eval_sql
    # The trace read is narrowed to the project and those eval rows' traces
    # before the attribute map is read.
    assert "project_id = %(project_id)s" in eval_sql
    assert "AND trace_id IN (SELECT trace_key" in eval_sql
    assert params["trace_start"] == datetime(2026, 11, 19)
    assert params["config_id"] == "c1" and params["project_id"] == "p1"
    # However many values the key has, the rows come back folded and capped.
    for sql in (span_sql, eval_sql):
        assert "row_number() OVER" in sql and "LIMIT %(segment_rows)s" in sql
        assert "c1 < %(min_units)s" in sql
    assert params["segment_rows"] == why_decompose.MAX_SEGMENTS + 1
    assert params["kept_segments"] == why_decompose.KEPT_SEGMENTS
    assert params["min_units"] == decompose.MIN_UNITS
    assert params["value_chars"] == why_decompose.MAX_VALUE_CHARS


def test_a_segment_read_never_reads_the_project_s_whole_history():
    # Newer versions outside the windows are looked for a day either side. With
    # no bound on them the read costs as much as the project is old, and a
    # project with a long history is refused for any window.
    reach = {
        "start": ("start_reach", datetime(2026, 11, 19)),
        "trace_start": ("trace_start_reach", datetime(2026, 11, 18)),
    }
    for sql, params, starts in (
        (
            *why_decompose.span_segments_query(
                "p1", "error_rate", BEFORE, AFTER, "attr:channel"
            ),
            ("start", "trace_start"),
        ),
        (
            *why_decompose.span_segments_query(
                "p1", "error_rate", BEFORE, AFTER, "service_name"
            ),
            ("start",),
        ),
        (
            *why_decompose.eval_segments_query(
                "p1", "c1", PASS_FAIL, BEFORE, AFTER, "attr:channel"
            ),
            ("trace_start",),
        ),
    ):
        assert sql.count("AND NOT (") == len(starts)
        assert params["end_reach"] == datetime(2026, 12, 2)
        for start in starts:
            name, value = reach[start]
            assert params[name] == value
            assert (
                f"start_time >= %({name})s AND start_time < %(end_reach)s "
                f"AND NOT (start_time >= %({start})s" in sql
            )


def test_attribute_keys_are_bound_never_written_into_the_statement():
    key = "x'] OR 1=1) --"
    for sql, params in (
        why_decompose.span_segments_query(
            "p1", "error_rate", BEFORE, AFTER, f"attr:{key}"
        ),
        why_decompose.eval_segments_query(
            "p1", "c1", PASS_FAIL, BEFORE, AFTER, f"attr:{key}"
        ),
    ):
        assert key not in sql and "1=1" not in sql
        assert "attrs_string[%(attribute_key)s]" in sql
        assert params["attribute_key"] == key


@pytest.mark.parametrize(
    "key", ["attr:", "attr:\ud800", "attr:" + "é" * 2100, "channel", "topic"]
)
def test_keys_outside_the_attribute_check_are_refused(key):
    with pytest.raises(ValueError):
        decompose.parse_segment_key(key)


def test_a_cause_owns_its_lane_attributes_and_the_key_it_names():
    keys = decompose.own_keys({"kind": "prompt", "key": "attr:plan"})
    assert keys == {
        "attr:gen_ai.prompt.template.name",
        "attr:gen_ai.prompt.template.version",
        "attr:gen_ai.prompt.template.label",
        "attr:plan",
    }
    # Every alias of the model name, the OpenLLMetry one included.
    model = decompose.own_keys({"kind": "model"})
    assert {"attr:llm.model_name", "attr:llm.request.model"} <= model
    assert decompose.own_keys({"kind": "traffic"}) == set()


def test_viewers_can_call_the_read_only_post():
    assert WhyDecomposeView.workspace_write_exempt is True


@pytest.mark.django_db
def test_decompose_api_splits_a_project_metric(
    auth_client, observe_project, licensed, reads, monkeypatch
):
    response = auth_client.post(DECOMPOSE, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert len(result["segments"]) == 5 and result["unit"] == "%"
    _, params = reads[0]
    assert params["attribute_key"] == "channel"
    assert params["start"] == datetime(2026, 11, 20)
    assert params["after_start"] == datetime(2026, 11, 27)
    assert params["end"] == datetime(2026, 12, 1)

    for refused in (
        {"metric": {"type": "system_metric", "id": "latency_p95"}},
        {"after": {"start": "2026-11-26T00:00:00Z", "end": "2026-12-01T00:00:00Z"}},
        {"before": {"start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}},
        {"top": 0},
    ):
        request = body(observe_project, **refused)
        bad = auth_client.post(DECOMPOSE, request, format="json")
        assert bad.status_code == status.HTTP_400_BAD_REQUEST, refused
    assert len(reads) == 1

    def too_big(*_):
        raise ReadDeadlineExceeded("budget")

    monkeypatch.setattr(events, "connected_rows", too_big)
    busy = auth_client.post(DECOMPOSE, body(observe_project), format="json")
    assert busy.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.django_db
def test_decompose_api_splits_a_cost_change_into_factors(
    auth_client, observe_project, licensed, monkeypatch
):
    seen = []

    def rows(sql, params):
        seen.append(params)
        return [cost()] if "trace_usage_metrics" in sql else ROWS

    monkeypatch.setattr(events, "connected_rows", rows)
    request = body(observe_project, metric=COST)
    response = auth_client.post(DECOMPOSE, request, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["unit"] == "USD/trace" and result["segments"] == []
    assert result["before"] == pytest.approx(0.68)
    assert result["traces"] == {"before": 100, "after": 50}
    factors = result["factors"]
    assert set(factors) == {"tokens_per_trace", "cost_per_token"}
    assert factors["tokens_per_trace"]["change"] == pytest.approx(0.09)
    assert set(factors["cost_per_token"]) == {"before", "after", "change"}
    assert seen[0]["project_id"] == str(observe_project.id)
    assert seen[0]["after_start"] == datetime(2026, 11, 27)
    # Cost reads no segment: it needs no key, and a candidate that owns the
    # key sent is not refused.
    request.pop("segment_key")
    response = auth_client.post(DECOMPOSE, request, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    agent = {"kind": "agent", "key": "attr:channel"}
    owned = body(observe_project, metric=COST, candidate=agent)
    response = auth_client.post(DECOMPOSE, owned, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(seen) == 3
    # Other metrics answer with no factors and no traces, and need a key.
    response = auth_client.post(DECOMPOSE, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["factors"] is None
    assert response.json()["result"]["traces"] is None
    keyless = body(observe_project)
    keyless.pop("segment_key")
    response = auth_client.post(DECOMPOSE, keyless, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert len(seen) == 4


@pytest.mark.django_db
def test_a_cost_read_past_its_limits_answers_as_unavailable(
    auth_client, observe_project, licensed, monkeypatch
):
    def too_big(*_):
        raise ReadDeadlineExceeded("budget")

    monkeypatch.setattr(events, "connected_rows", too_big)
    request = body(observe_project, metric=COST)
    response = auth_client.post(DECOMPOSE, request, format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.django_db
@pytest.mark.parametrize("enabled, per_query", [(False, True), (True, False)])
def test_a_split_with_no_cluster_to_read_is_not_an_empty_split(
    auth_client, observe_project, licensed, monkeypatch, enabled, per_query
):
    class Service:
        def __init__(self):
            self.ch_client = SimpleNamespace(
                is_enabled=enabled, is_configured=True, is_available=True
            )
            self.supports_per_query_read_settings = per_query

        def execute_ch_query(self, *_args, **_kwargs):
            raise AssertionError("a read without a cluster")

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    response = auth_client.post(DECOMPOSE, body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"not_connected" in response.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key",
    ["attr:", "attr:" + "é" * 2100, "channel", "attr:a" + "b" * 4100, " service_name"],
)
def test_decompose_api_refuses_bad_keys_before_any_read(
    auth_client, observe_project, licensed, reads, key
):
    response = auth_client.post(
        DECOMPOSE, body(observe_project, segment_key=key), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert reads == []


@pytest.mark.django_db
def test_decompose_api_refuses_a_key_with_too_many_segments(
    auth_client, observe_project, licensed, monkeypatch
):
    many = [seg(f"v{i}", 30, 50, 30, 50) for i in range(why_decompose.MAX_SEGMENTS)]
    many.append(seg(None, 1, 0, 1, 0))
    monkeypatch.setattr(events, "connected_rows", lambda *_: many)
    response = auth_client.post(DECOMPOSE, body(observe_project), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert b"too many values" in response.content


@pytest.mark.django_db
def test_topic_splits_are_refused_for_now(
    auth_client, observe_project, licensed, reads
):
    response = auth_client.post(
        DECOMPOSE, body(observe_project, segment_key="topic"), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert b"topic" in response.content and reads == []


@pytest.mark.django_db
def test_decompose_api_refuses_an_ask_answer_before_any_read(
    auth_client, observe_project, licensed, reads
):
    answer = {
        "type": "ask_answer",
        "task_id": str(uuid.uuid4()),
        "config_id": str(uuid.uuid4()),
        "label": "No",
    }
    response = auth_client.post(
        DECOMPOSE, body(observe_project, metric=answer), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert b"An Ask answer does not split into segments." in response.content
    assert reads == []


@pytest.mark.django_db
def test_the_cause_s_own_attribute_is_left_out(
    auth_client, observe_project, licensed, reads
):
    prompt = {"kind": "prompt", "value": "v2.4"}
    own = body(
        observe_project,
        segment_key="attr:gen_ai.prompt.template.version",
        candidate=prompt,
    )
    assert auth_client.post(DECOMPOSE, own, format="json").status_code == 400
    named = body(observe_project, candidate={"kind": "agent", "key": "attr:channel"})
    assert auth_client.post(DECOMPOSE, named, format="json").status_code == 400
    alias = body(
        observe_project,
        segment_key="attr:llm.request.model",
        candidate={"kind": "model", "value": "gpt-x"},
    )
    assert auth_client.post(DECOMPOSE, alias, format="json").status_code == 400
    assert reads == []
    other = body(observe_project, candidate=prompt)
    response = auth_client.post(DECOMPOSE, other, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content


@pytest.mark.django_db
def test_eval_metrics_split_by_their_own_rows(
    auth_client, observe_project, eval_template, licensed, reads
):
    eval_template.config = {**eval_template.config, "output": "Pass/Fail"}
    eval_template.save()
    config = CustomEvalConfig.objects.create(
        name="Judge",
        project=observe_project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    metric = {"type": "eval_metric", "id": str(config.id)}
    request = body(observe_project, metric=metric, segment_key="service_name")
    response = auth_client.post(DECOMPOSE, request, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    sql, params = reads[0]
    assert "output_bool IS NOT NULL AND row_completed" in sql
    assert params["config_id"] == str(config.id)
    missing = {"type": "eval_metric", "id": "00000000-0000-4000-8000-000000000001"}
    request = body(observe_project, metric=missing)
    assert auth_client.post(DECOMPOSE, request, format="json").status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    "level, former_admin, expected",
    [(Level.MEMBER, False, 404), (Level.MEMBER, True, 404), (Level.ADMIN, False, 200)],
)
def test_split_without_workspace_uses_the_request_organization_role(
    organization, user, observe_project, licensed, reads, level, former_admin, expected
):
    memberships = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    )
    if former_admin:
        assert memberships.update(level=Level.ADMIN, is_active=True, deleted=True) == 1
        OrganizationMembership.no_workspace_objects.create(
            user=user, organization=organization, level=level
        )
    else:
        memberships.update(level=level)
    request = APIRequestFactory().post(DECOMPOSE, body(observe_project), format="json")
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    response = WhyDecomposeView.as_view()(request)
    assert response.status_code == expected
    assert len(reads) == int(expected == 200)


def hidden_projects(organization, user):
    """A project in another workspace of the caller's organization, and one in
    another organization."""
    projects = []
    for org in (organization, Organization.objects.create(name="Elsewhere")):
        projects.append(
            Project.objects.create(
                name="Elsewhere",
                organization=org,
                workspace=Workspace.objects.create(
                    name="Other", organization=org, created_by=user
                ),
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )
        )
    return projects


@pytest.mark.django_db
def test_explanation_detail_reads_the_saved_project_snapshot(
    auth_client, observe_project, organization, user, licensed, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = False
    path = "/tracer/why/explanations/{}/"
    unknown = path.format("00000000-0000-4000-8000-000000000001")
    off = auth_client.get(unknown)
    assert off.status_code == 404 and off.json()["code"] == "not_found"
    settings.WHY_EXPLAINER = True
    model = apps.get_model("tracer", "WhyExplanation")

    def save(project, run_status):
        return model._default_manager.create(
            project=project,
            organization=project.organization,
            workspace=project.workspace,
            status=run_status,
            request={"metric": ERROR_RATE},
            result={"decompose": {"segment_key": "service_name"}},
        )

    saved = save(observe_project, "completed")
    response = auth_client.get(path.format(saved.pk))
    assert response.status_code == 200
    detail = response.json()["result"]
    assert detail["project_id"] == str(observe_project.pk)
    assert detail["request"] == saved.request and detail["result"] == saved.result
    running = save(observe_project, "running")
    assert auth_client.get(path.format(running.pk)).json()["result"]["result"] == {}
    for project in hidden_projects(organization, user):
        hidden = save(project, "completed")
        assert auth_client.get(path.format(hidden.pk)).status_code == 404
    licensed.clear()
    assert auth_client.get(path.format(saved.pk)).status_code == 402


@pytest.mark.django_db
def test_an_eval_of_another_project_or_deleted_is_not_found(
    auth_client, observe_project, organization, user, eval_template, licensed, reads
):
    def judge(project, **fields):
        return CustomEvalConfig.objects.create(
            name="Judge",
            project=project,
            eval_template=eval_template,
            config={},
            mapping={},
            filters={},
            **fields,
        )

    configs = [judge(project) for project in hidden_projects(organization, user)]
    configs.append(judge(observe_project, deleted=True))
    for config in configs:
        metric = {"type": "eval_metric", "id": str(config.id)}
        request = body(observe_project, metric=metric)
        response = auth_client.post(DECOMPOSE, request, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "eval_not_found"
    assert reads == []


@pytest.mark.django_db
@pytest.mark.parametrize("year", ["0001", "1969"])
def test_decompose_api_refuses_windows_before_1970(
    auth_client, observe_project, licensed, reads, year
):
    request = body(
        observe_project,
        before={"start": f"{year}-12-01T00:00:00Z", "end": f"{year}-12-02T00:00:00Z"},
        after={"start": f"{year}-12-02T00:00:00Z", "end": f"{year}-12-03T00:00:00Z"},
    )
    response = auth_client.post(DECOMPOSE, request, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert b"1970" in response.content and reads == []


@pytest.mark.django_db
def test_decompose_api_needs_insights_and_a_project_in_scope(
    auth_client, observe_project, organization, user, licensed, reads
):
    for hidden in hidden_projects(organization, user):
        response = auth_client.post(DECOMPOSE, body(hidden), format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "project_not_found"
    licensed.clear()
    refused = auth_client.post(DECOMPOSE, body(observe_project), format="json")
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert reads == []


@pytest.mark.django_db
def test_a_request_without_a_workspace_needs_access_to_the_project_s_workspace(
    api_client, organization, user, licensed, reads
):
    restricted = Workspace.objects.create(
        name="Restricted", organization=organization, created_by=user, is_active=True
    )
    project = Project.objects.create(
        name="Restricted",
        organization=organization,
        workspace=restricted,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    # An active member of the organization with no workspace of their own.
    member = User.objects.create_user(
        email=f"why-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Why Member",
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
    WorkspaceMembership.no_workspace_objects.filter(user=member).delete()
    # No workspace header, so the request resolves no workspace.
    api_client.force_authenticate(user=member)
    for metric in (COST, ERROR_RATE):
        request = body(project, metric=metric)
        response = api_client.post(DECOMPOSE, request, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND, metric
    assert reads == []
    # Access to every workspace of the organization still opens it.
    api_client.force_authenticate(user=user)
    response = api_client.post(DECOMPOSE, body(project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(reads) == 1
