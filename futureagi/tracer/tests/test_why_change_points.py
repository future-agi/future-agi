"""Metric series and change points for change explanations: the onset of a
step, breaks re-tested against their final neighbours, noise, the normal band,
bounded series reads, empty buckets, eval output types, and the APIs' licence,
project and eval config scope, input bounds, missing cluster and read-only
access."""

import math
from datetime import UTC, datetime, timedelta
from itertools import combinations, product
from types import SimpleNamespace

import numpy as np
import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.v2 import query_service
from tracer.services.clickhouse.v2.query_builders import why_series
from tracer.services.why import change_points, events, lookup, series
from tracer.views.why import WhyChangePointsView, WhySeriesView

SERIES = "/tracer/why/series/"
CHANGE_POINTS = "/tracer/why/change-points/"
T0 = datetime(2026, 11, 2, tzinfo=UTC)
HOUR = timedelta(hours=1)
WIGGLE = [0.4, -0.3, 0.2, -0.5, 0.1, 0.3, -0.2, -0.1]


def hourly(values):
    return [
        {"t": T0 + timedelta(hours=i), "value": value, "n": 50}
        for i, value in enumerate(values)
    ]


def steps(*levels, length=24):
    return [level + WIGGLE[i % 8] for level in levels for i in range(length)]


def posted(points):
    return [{**p, "t": p["t"].isoformat()} for p in points]


def series_body(project, metric=None, **fields):
    return {
        "project_id": str(project.id),
        "metric": metric or {"type": "system_metric", "id": "error_rate"},
        "start": "2026-11-02T10:00:00Z",
        "end": "2026-11-03T10:00:00Z",
        **fields,
    }


def recorded_reads(monkeypatch, rows=()):
    """Record each series read instead of running it."""
    reads = []

    def run(_sql, params):
        reads.append(params)
        return list(rows)

    monkeypatch.setattr(events, "connected_rows", run)
    return reads


def pass_fail_config(project, template, name="Judge"):
    template.config = {**template.config, "output": "Pass/Fail"}
    template.save()
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )


def project_in(organization, workspace, name):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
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


def test_a_step_down_gives_its_onset_hour():
    values = [90 + WIGGLE[i % 8] for i in range(30)]
    values += [70 + WIGGLE[i % 8] for i in range(18)]
    result = change_points.detect(hourly(values), min_effect=5)
    assert result["onset"]["t"] == T0 + timedelta(hours=30)
    assert result["onset"]["direction"] == "down"
    assert result["onset"]["delta"] == pytest.approx(-20, abs=0.5)
    assert result["onset"]["p"] < change_points.ALPHA
    assert len(result["segments"]) == 2 and result["is_noise"] is False
    # No same-weekday hour in two days, so the band is the points before the
    # onset only.
    band = result["normal_band"]
    assert band["method"] == "before_change"
    assert 89 < band["lo"] < 90 < band["hi"] < 91


def test_a_break_is_kept_only_against_its_final_neighbours():
    # The first split (point 20) passes against everything after it, but once
    # the larger, noisier step at point 26 is split off, point 20 moves the
    # mean by only 2.5 against its final right-hand segment.
    values = [0.0] * 20 + [3.0] * 5 + [0.0, 20.0] * 10
    result = change_points.detect(hourly(values), min_effect=5)
    onset = result["onset"]
    assert onset is not None and onset["t"] == T0 + timedelta(hours=26)
    assert onset["direction"] == "up" and onset["delta"] >= 5
    assert onset["delta"] == pytest.approx(200 / 19 - 15 / 26)
    assert onset["p"] < change_points.ALPHA
    assert len(result["segments"]) == 2


def test_the_onset_of_two_steps_is_the_first_against_the_middle_segment():
    values = steps(90, 70, 60)
    result = change_points.detect(hourly(values), min_effect=5)
    assert result["onset"]["t"] == T0 + timedelta(hours=24)
    assert result["onset"]["delta"] == pytest.approx(-20, abs=0.01)
    assert len(result["segments"]) == 3
    # With one break allowed, the same onset is measured against the rest.
    single = change_points.detect(hourly(values), min_effect=5, max_breaks=1)
    assert single["onset"]["t"] == T0 + timedelta(hours=24)
    assert single["onset"]["delta"] == pytest.approx(-25, abs=0.01)
    assert len(single["segments"]) == 2


def test_the_largest_step_leads_when_what_moved_the_number_is_asked():
    # A small rise, then the large drop: the drop is what moved it.
    values = steps(70, 74, 30)
    first = change_points.detect(hourly(values), min_effect=2)
    assert first["onset"]["t"] == T0 + timedelta(hours=24)
    assert "earlier" not in first

    result = change_points.detect(hourly(values), min_effect=2, largest=True)

    onset = result["onset"]
    assert onset["t"] == T0 + timedelta(hours=48)
    assert onset["direction"] == "down"
    assert onset["delta"] == pytest.approx(-44, abs=0.01)
    # The segments start at the level it moved from; the one before is apart.
    near = {"abs": 0.05}
    assert [s["mean"] for s in result["segments"]] == pytest.approx([74, 30], **near)
    assert [s["mean"] for s in result["earlier"]] == pytest.approx([70], **near)
    # The band is what was normal just before it, not the level before that.
    assert result["normal_band"]["lo"] > 70


def test_the_first_step_still_leads_when_it_is_the_largest():
    values = steps(90, 40, 45)
    result = change_points.detect(hourly(values), min_effect=2, largest=True)
    assert result == change_points.detect(hourly(values), min_effect=2)


@pytest.mark.parametrize(
    ("levels", "at", "delta"),
    [
        # A deploy breaks it and a rollback mends it, a little past where it
        # was: the return is the larger step, and only the recovery.
        ((10, 21, 9.5), 24, 11),
        # The way down took two steps: the larger of them leads.
        ((90, 70, 40, 92), 48, -30),
        # It broke again after it had come back, and worse.
        ((90, 70, 91, 30), 72, -61),
        # Far past where it was is no return: that step moved it.
        ((50, 40, 90), 48, 50),
    ],
)
def test_a_recovery_is_not_what_moved_the_number(levels, at, delta):
    values = hourly(steps(*levels))
    result = change_points.detect(values, min_effect=2, largest=True)
    assert result["onset"]["t"] == T0 + timedelta(hours=at)
    assert result["onset"]["delta"] == pytest.approx(delta, abs=0.05)


@pytest.mark.parametrize("levels", [(70, 74, 30), (10, 21, 9.5)])
def test_a_row_offers_the_why_of_the_shift_its_explanation_starts_from(levels):
    """The lookup behind a row and the explainer it opens read one series."""
    points = hourly(steps(*levels))
    asked = change_points.detect(points, largest=True)["onset"]
    query = {
        "metric": {"type": "system_metric", "id": "error_rate"},
        "start": T0 + timedelta(hours=30) if levels[0] == 70 else T0,
    }
    plan = {"bucket": "hour", "end": T0 + timedelta(hours=72)}

    found = lookup._onset(points, query, plan)

    assert found == {"t": asked["t"], "direction": asked["direction"], "bucket": "hour"}


def test_two_stretches_are_set_apart_by_their_own_levels():
    at = T0 + timedelta(days=7)
    before = {"start": T0, "end": at, "value": 35.0, "n": 60}
    after = {"start": at, "end": at + timedelta(days=7), "value": 59.3, "n": 270}

    found = change_points.level_split([], before, after, moved=True, p=0.002)

    assert found["onset"] == {
        "t": at,
        "direction": "up",
        "delta": pytest.approx(24.3),
        "p": 0.002,
    }
    assert [(s["mean"], s["n"]) for s in found["segments"]] == [(35.0, 60), (59.3, 270)]
    assert found["segments"][0]["end"] < at <= found["segments"][1]["start"]
    # The caller's rule decides whether the gap is a change.
    still = change_points.level_split([], before, after, moved=False, p=0.4)
    assert still["onset"] is None and still["is_noise"] is True
    none = {**before, "value": None, "n": 0}
    empty = change_points.level_split([], none, after, moved=True)
    assert empty["onset"] is None and len(empty["segments"]) == 1


def test_noise_without_a_step_is_noise():
    noise = hourly([90 + w for w in WIGGLE * 6])
    result = change_points.detect(noise, min_effect=5)
    assert result["onset"] is None and result["is_noise"] is True
    assert len(result["segments"]) == 1
    # With no effect floor, as the API defaults to, the test alone keeps it noise.
    result = change_points.detect(noise)
    assert result["onset"] is None and result["is_noise"] is True
    assert len(result["segments"]) == 1


def daily(values, start=T0):
    return [
        {"t": start + timedelta(days=i), "value": value, "n": 50}
        for i, value in enumerate(values)
    ]


def test_a_weekly_rhythm_alone_is_not_a_change():
    # Five weeks, weekends 20 lower every week (T0 is a Monday): Sundays are
    # always this slow.
    week = [90, 91, 89, 90, 91, 70, 71]
    result = change_points.detect(daily(week * 5))
    assert result["onset"] is None and result["is_noise"] is True


def test_a_daily_rhythm_alone_is_not_a_change():
    # Four days by the hour, every night 30 lower.
    day = [60.0] * 6 + [90.0] * 18
    values = [v + WIGGLE[i % 8] for i, v in enumerate(day * 4)]
    result = change_points.detect(hourly(values), min_effect=5)
    assert result["onset"] is None and result["is_noise"] is True


def test_a_real_step_in_the_last_days_is_still_found():
    # Two noisy weeks with a drop on the last three days: three matched days
    # are too few to test, but they moved as far as the plain test saw.
    values = [90 + WIGGLE[i % 8] for i in range(11)]
    values += [70 + WIGGLE[i % 8] for i in range(11, 14)]
    result = change_points.detect(daily(values), min_effect=5)
    assert result["onset"]["t"] == T0 + timedelta(days=11)
    assert result["onset"]["direction"] == "down"


def test_a_step_too_short_to_tell_from_chance_still_parts_the_series():
    """Half a day and two whole ones on a new level are no change yet, and
    say where to look for one all the same."""

    def parted(values, rows):
        points = [
            {"t": T0 + timedelta(days=i), "value": value, "n": n}
            for i, (value, n) in enumerate(zip(values, rows, strict=True))
        ]
        return points, change_points.parted_at(points)

    points, at = parted([90.0] * 11 + [75.0, 60.0, 60.0], [40] * 14)
    assert change_points.detect(points)["onset"] is None
    assert at == T0 + timedelta(days=11)
    # A day of two sessions at 0% parts nothing: the rows count, not the days.
    _, at = parted([90.0, 0.0, 90.0, 90.0, 60.0, 60.0], [40, 2, 40, 40, 40, 40])
    assert at == T0 + timedelta(days=4)
    assert parted([90.0] * 5, [40] * 5)[1] is None
    assert parted([90.0, 60.0], [40, 0])[1] is None
    assert change_points.parted_at([]) is None


def test_a_step_on_top_of_a_weekly_rhythm_is_still_found():
    week = [90, 91, 89, 90, 91, 70, 71]
    values = week * 3 + [v - 20 for v in week * 2]
    result = change_points.detect(daily(values), min_effect=5)
    # Found at the step, not on the weekend just before it where the plain
    # test can put the strongest split: that weekend read as weekends did.
    assert result["is_noise"] is False
    assert result["onset"]["t"] == T0 + timedelta(days=21)
    assert result["onset"]["direction"] == "down"


def _jitter(i, seed=5):
    """A fixed wiggle within ±0.5, the same for the same day and seed."""
    x = math.sin((i + seed) * 12.9898) * 43758.5453
    return x - math.floor(x) - 0.5


def _weekly_step(length, step_at, size, seed=5):
    """Weekdays at 90 and weekends at 70 (T0 is a Monday), every day from
    ``step_at`` on ``size`` lower."""
    values = []
    for i in range(length):
        level = 70 if i % 7 in (5, 6) else 90
        drop = size if i >= step_at else 0
        values.append(level - drop + _jitter(i, seed))
    return daily(values)


@pytest.mark.parametrize("step_at", [28, 29])
def test_a_step_smaller_than_the_weekly_swing_is_found_where_it_landed(step_at):
    # Four weeks before a 15-point drop on a 20-point weekly swing: the plain
    # test's strongest split is three weekdays against the rest, which the
    # rhythm explains, so the split is looked for with the rhythm set aside.
    result = change_points.detect(_weekly_step(42, step_at, 15), min_effect=1)
    assert result["is_noise"] is False
    assert result["onset"]["t"] == T0 + timedelta(days=step_at)
    assert result["onset"]["direction"] == "down"
    assert result["onset"]["p"] < change_points.ALPHA
    assert len(result["segments"]) == 2


def test_a_step_after_a_weekend_starts_on_the_monday_not_the_weekend():
    # Five weeks, a 15-point drop from the fourth Monday: the weekend before
    # it is as low as every weekend, so it is not the change.
    points = _weekly_step(35, 21, 15)
    result = change_points.detect(points, min_effect=1)
    assert result["is_noise"] is False
    assert result["onset"]["t"] == T0 + timedelta(days=21)
    assert result["onset"]["direction"] == "down"
    # A split on that Saturday moves to the Monday; one on the Monday stays.
    values = np.array([point["value"] for point in points])
    times = [point["t"] for point in points]
    assert change_points._refined(values, 0, 19, 35, times) == 21
    assert change_points._refined(values, 0, 21, 35, times) == 21
    # A step with no weekly rhythm under it is never moved.
    flat = daily([90.0 + WIGGLE[i % 8] for i in range(19)] + [75.0] * 16)
    flat_values = np.array([point["value"] for point in flat])
    flat_times = [point["t"] for point in flat]
    assert change_points._refined(flat_values, 0, 19, 35, flat_times) == 19


def test_a_late_step_smaller_than_the_weekly_swing_is_found():
    # The drop lands on the last Thursday: four days after it, two of them a
    # weekend, too few for the plain test, but each is 15 below its own
    # weekday before.
    result = change_points.detect(_weekly_step(42, 38, 15), min_effect=1)
    assert result["is_noise"] is False
    assert result["onset"]["t"] == T0 + timedelta(days=38)
    assert result["onset"]["p"] < change_points.ALPHA


@pytest.mark.parametrize("seed", [1, 5, 11, 23, 42, 97])
@pytest.mark.parametrize("min_effect", [0.0, 1.0])
def test_a_weekly_rhythm_with_a_wiggle_is_still_not_a_change(seed, min_effect):
    # Six weeks of weekdays and weekends, each wiggle different: the best of
    # many splits of the wiggle, rhythm set aside, is never a break.
    points = _weekly_step(42, 99, 0, seed)
    result = change_points.detect(points, min_effect=min_effect)
    assert result["onset"] is None and result["is_noise"] is True


@pytest.mark.parametrize("seed", [1, 5, 11, 23, 42, 97])
def test_an_hourly_daily_rhythm_with_a_wiggle_is_still_not_a_change(seed):
    # A week by the hour, nights 30 lower, each hour wiggled, read with no
    # effect floor as an explanation reads a system metric.
    values = [(60 if i % 24 < 6 else 90) + _jitter(i, seed) for i in range(7 * 24)]
    result = change_points.detect(hourly(values))
    assert result["onset"] is None and result["is_noise"] is True


def test_a_change_smaller_than_min_effect_is_not_reported():
    values = [90 + WIGGLE[i % 8] for i in range(24)]
    values += [88 + WIGGLE[i % 8] for i in range(24)]
    assert change_points.detect(hourly(values), min_effect=5)["is_noise"] is True


def test_a_large_shift_that_is_not_significant_is_noise():
    # The halves differ by 6.7, above min_effect, but with p about 0.5.
    result = change_points.detect(hourly([0, 20, 0, 20, 0, 20]), min_effect=5)
    assert result["onset"] is None and result["is_noise"] is True


def test_empty_short_and_constant_series_are_noise():
    empty = change_points.detect([])
    assert empty["onset"] is None and empty["segments"] == []
    one = change_points.detect(hourly([5.0]))
    assert one["is_noise"] is True and one["normal_band"]["method"] == "none"
    assert change_points.detect(hourly([0, 0, 0, 9, 9]))["is_noise"] is True
    flat = change_points.detect(hourly([5.0] * 12))
    assert flat["is_noise"] is True and flat["segments"][0]["mean"] == 5.0


def test_the_normal_band_reads_the_same_weekday_of_four_weeks_before():
    days = [{"t": T0 + timedelta(days=i), "value": 50.0, "n": 10} for i in range(29)]
    for weeks_back, value in zip(range(1, 5), [10, 12, 11, 13], strict=True):
        days[28 - 7 * weeks_back]["value"] = value
    band = change_points.detect(days)["normal_band"]
    assert band["method"] == "same_weekday_4w"
    assert band["lo"] < 10 and 13 < band["hi"] < 50


def test_the_normal_band_leaves_out_points_from_the_onset_on():
    values = [50 + WIGGLE[i % 8] for i in range(20)]
    values += [80 + WIGGLE[i % 8] for i in range(20, 29)]
    days = [
        {"t": T0 + timedelta(days=i), "value": value, "n": 10}
        for i, value in enumerate(values)
    ]
    result = change_points.detect(days, min_effect=5)
    assert result["onset"]["t"] == T0 + timedelta(days=20)
    # Day 21 is a week before the last day, but after the onset.
    band = result["normal_band"]
    assert band["method"] == "same_weekday_4w"
    assert 49 < band["lo"] and band["hi"] < 52


FEW = change_points.FEW_ROWS


def counted(*days):
    """A daily rate, ``(percent, rows)`` a day."""
    return [
        {"t": T0 + timedelta(days=i), "value": float(value), "n": n}
        for i, (value, n) in enumerate(days)
    ]


STEADY = [(90, 40), (92, 40), (88, 40), (90, 40), (91, 40), (89, 40), (90, 40)]


def test_a_rate_does_not_rise_in_three_days_of_one_session_each():
    """Eleven days near 90%, then three holidays with one resolved session
    each: three sessions are no change, and the answer is that they can't
    tell, not that the rate rose to 100%."""
    points = counted(*STEADY, *STEADY[:4], (100, 1), (100, 1), (100, 1))
    # Each day counted alike, they read as one.
    assert change_points.detect(points, largest=True)["onset"]["t"] == points[11]["t"]
    result = change_points.detect(points, largest=True, fewest=FEW)
    assert result["onset"] is None and result["is_noise"] is True
    assert result["thin"] is True
    [level] = result["segments"]
    assert 89 < level["mean"] < 91
    # The one level is of every day asked about.
    assert (level["start"], level["end"]) == (points[0]["t"], points[-1]["t"])
    # Without those days nothing was left untold.
    assert "thin" not in change_points.detect(points[:11], largest=True, fewest=FEW)


def test_a_change_is_read_from_its_settled_days():
    down = [(56, 40), (55, 40), (58, 40), (54, 40), (57, 40)]
    points = counted(*STEADY, *down, (100, 1), (0, 1), (100, 2))
    result = change_points.detect(points, largest=True, fewest=FEW)
    assert result["onset"]["t"] == points[7]["t"] and "thin" not in result
    before, after = result["segments"]
    # Those four sessions count in the level as four among two hundred.
    assert before["mean"] == pytest.approx(90)
    assert after["mean"] == pytest.approx((56 * 200 + 300) / 204)
    assert "pooled" not in result


def test_a_rates_levels_count_every_row_and_not_every_day_alike():
    """Quiet weekends at another rate: the title's level is that of all the
    sessions, as the split by topic on the same page counts them."""
    before = [(80, 10_000)] * 5 + [(60, 500)] * 2
    after = [(50, 10_000)] * 5 + [(30, 500)] * 2
    points = counted(*before, *before, *after)
    at = T0 + timedelta(days=14)
    for result in (
        change_points.detect(points, largest=True, fewest=FEW),
        change_points.split_at(points, at, fewest=FEW),
    ):
        was, now = (segment["mean"] for segment in result["segments"])
        assert result["onset"]["t"] == at
        assert was == pytest.approx((80 * 50_000 + 60 * 1_000) / 51_000)
        assert now == pytest.approx((50 * 50_000 + 30 * 1_000) / 51_000)
        assert result["onset"]["delta"] == pytest.approx(now - was)
    # Any other number stays the mean of its days.
    [was, _] = change_points.split_at(points, at)["segments"]
    assert was["mean"] == pytest.approx((80 * 5 + 60 * 2) / 7)


def test_a_day_of_a_few_rows_right_after_a_named_split_is_of_the_time_after():
    """The first day after it can't be read alone, so the later segment starts
    a day on; its rows still belong to the days after the split."""
    at = T0 + timedelta(days=7)
    down = [(56, 40), (55, 40), (58, 40), (54, 40), (57, 40)]
    result = change_points.split_at(counted(*STEADY, (20, 4), *down), at, fewest=FEW)
    was, now = (segment["mean"] for segment in result["segments"])
    assert result["onset"]["t"] == at
    assert was == pytest.approx(90)
    assert now == pytest.approx((56 * 200 + 20 * 4) / 204)
    assert result["onset"]["delta"] == pytest.approx(now - was)
    # Also where nothing changed.
    held = change_points.split_at(counted(*STEADY, (20, 4), *STEADY), at, fewest=FEW)
    was, now = (segment["mean"] for segment in held["segments"])
    assert held["is_noise"] is True and was == pytest.approx(90)
    assert now == pytest.approx((90 * 280 + 20 * 4) / 284)


def test_a_rate_of_a_few_rows_every_day_moves_by_all_its_rows():
    """Three sessions a day hold no settled day. Fifteen days of them on each
    side are 45 sessions a side, which can tell a drop, and the levels are the
    sessions' own; the result says the days were read together, so the chart
    does. Four days a side are not."""
    before = [(100, 3), (67, 3), (100, 3), (100, 3), (67, 3)]
    after = [(0, 3), (33, 3), (0, 3), (33, 3), (0, 3)]
    points = counted(*before * 3, *after * 3)
    result = change_points.detect(points, largest=True, fewest=FEW)
    assert result["onset"]["t"] == points[15]["t"] and result["pooled"] is True
    was, now = (segment["mean"] for segment in result["segments"])
    assert was == pytest.approx(87, abs=0.5) and now == pytest.approx(13, abs=0.5)
    assert result["onset"]["delta"] == pytest.approx(now - was)
    short = change_points.detect(counted(*before, *after), largest=True, fewest=FEW)
    assert short["onset"] is None and short["thin"] is True


def test_days_of_a_few_rows_can_say_together_that_a_busy_topic_moved():
    points = counted(*STEADY, *[(33, 3), (0, 3), (33, 3), (0, 3)] * 5)
    result = change_points.detect(points, largest=True, fewest=FEW)
    assert result["onset"]["t"] == points[7]["t"]
    assert result["segments"][1]["mean"] == pytest.approx(16.5, abs=0.5)
    # Not when it is a few rows among many that read otherwise.
    mixed = counted((0, 1), (0, 1), (0, 1), (0, 1), (0, 1), (0, 1), *STEADY, *STEADY)
    result = change_points.detect(mixed, largest=True, fewest=FEW)
    assert result["is_noise"] is True and result["thin"] is True


def test_a_side_of_only_days_of_a_few_rows_is_not_told_from_the_other():
    at = T0 + timedelta(days=7)
    for value in (100, 90):
        points = counted(*STEADY, *[(value, 1)] * 4)
        result = change_points.split_at(points, at, fewest=FEW)
        assert result["onset"] is None and result["thin"] is True, value
    held = change_points.split_at(counted(*STEADY, *STEADY), at, fewest=FEW)
    assert held["is_noise"] is True and "thin" not in held
    # A side that is short however many rows a day has is only short.
    short = change_points.split_at(counted(*STEADY, (90, 40)), at, fewest=FEW)
    assert short["is_noise"] is True and "thin" not in short


DAY = timedelta(days=1)


def alone(*values, step=HOUR, n=1):
    """A project's rate read from ``n`` rows an hour (or a day)."""
    return [
        {"t": T0 + i * step, "value": float(value), "n": n}
        for i, value in enumerate(values)
    ]


def own(points):
    """What moved a project's own rate, as its explanation asks."""
    return change_points.detect(points, largest=True, fewest=FEW, by_order=True)


@pytest.mark.parametrize("step", [HOUR, DAY])
@pytest.mark.parametrize("was, now", [(100, 0), (0, 100)])
@pytest.mark.parametrize("n", [1, 2])
def test_six_that_pass_then_six_that_fail_are_a_change(step, was, now, n):
    """One trace an hour (or a day), of one eval result or two spans: none can
    be read alone, and together they are a change that chance gives in 2 of
    the 924 orders six of twelve can come in. The levels are the rows' own."""
    points = alone(*[was] * 6, *[now] * 6, step=step, n=n)
    result = own(points)
    onset = result["onset"]
    assert (onset["t"], onset["delta"]) == (points[6]["t"], now - was)
    assert onset["direction"] == ("up" if now > was else "down")
    assert onset["p"] == pytest.approx(2 / 924)
    assert result["is_noise"] is False and result["pooled"] is True
    assert [segment["mean"] for segment in result["segments"]] == [was, now]
    # A day of a few rows is still no ordinary day to read a range from.
    assert result["normal_band"] == change_points.NO_BAND
    # Around a time the caller names, as around a release.
    named = change_points.split_at(points, points[6]["t"], fewest=FEW, by_order=True)
    assert named["onset"] == onset
    # A topic's and an Ask answer's points go by the rows they hold together.
    held = change_points.detect(points, largest=True, fewest=FEW)
    assert held["onset"] is None and held["thin"] is True


@pytest.mark.parametrize("step", [HOUR, DAY])
def test_the_same_twelve_results_mixed_are_no_change(step):
    """Four of six against two of six, in each of the 225 orders they can come
    in, and five against one."""
    for passed in combinations(range(6), 4):
        for later in combinations(range(6, 12), 2):
            values = [100 if i in (*passed, *later) else 0 for i in range(12)]
            assert own(alone(*values, step=step))["is_noise"] is True, values
    for failed, passed in product(range(6), range(6, 12)):
        values = [100 * ((i < 6) != (i in (failed, passed))) for i in range(12)]
        assert own(alone(*values, step=step))["is_noise"] is True, values


@pytest.mark.parametrize(
    "values, n",
    [
        # One result at a time, more of them failing as the hours go by.
        ([100, 100, 100, 0, 100, 100, 0, 100, 0, 0, 100, 0], 1),
        # Two at a time.
        ([100, 100, 100, 50, 100, 50, 50, 0, 50, 0, 0, 0], 2),
        # Four at a time, a little lower every hour.
        ([100, 100, 75, 100, 75, 75, 50, 75, 50, 50, 25, 50], 4),
    ],
)
@pytest.mark.parametrize("step", [HOUR, DAY])
def test_a_few_results_that_slide_do_not_break_at_an_hour(values, n, step):
    assert own(alone(*values, step=step, n=n))["is_noise"] is True


@pytest.mark.parametrize("n", [1, 2, 4])
def test_an_hours_dip_that_goes_back_is_no_change(n):
    for hour in range(12):
        values = [0 if i == hour else 100 for i in range(12)]
        assert own(alone(*values, n=n))["is_noise"] is True, hour


def test_days_too_few_to_tell_stay_so_for_a_projects_own_rate():
    """Five days of three rows on each side: chance parts ten days as cleanly
    in 2 of 252 orders. Three days of one session after eleven busy ones, and
    six before fourteen, are a few rows among many that read otherwise."""
    before = [(100, 3), (67, 3), (100, 3), (100, 3), (67, 3)]
    after = [(0, 3), (33, 3), (0, 3), (33, 3), (0, 3)]
    for days in (
        [*before, *after],
        [*STEADY, *STEADY[:4], *[(100, 1)] * 3],
        [*[(0, 1)] * 6, *STEADY, *STEADY],
    ):
        result = own(counted(*days))
        assert result["onset"] is None and result["thin"] is True, days


@pytest.mark.parametrize(
    "before, after",
    [
        ([1, 2, 6, 1, 1, 6], [2, 6, 1, 1, 6, 1]),
        ([4] * 6, [6] * 6),
        # A day at three to six an hour, then six hours that all fail.
        ([3, 6, 4, 5, 2, 4] * 4, [4, 3, 6, 2, 4, 3]),
    ],
)
def test_a_few_busier_hours_do_not_silence_the_others(before, after):
    """Some hours hold five results or more, and too few of them on one side
    to show the break: all the hours are read together."""
    rows = [*before, *after]
    levels = [*[100] * len(before), *[0] * len(after)]
    points = [{**point, "n": n} for point, n in zip(alone(*levels), rows, strict=True)]
    result = own(points)
    assert result["onset"]["t"] == points[len(before)]["t"]
    assert result["onset"]["delta"] == -100 and result["pooled"] is True


def test_a_few_quiet_hours_after_busy_ones_are_no_change():
    """Twelve hours of eight results that pass, then six of one that fails: the
    quiet hours are another kind of traffic, not the busy ones in an order."""
    result = own(counted(*[(100, 8)] * 12, *[(0, 1)] * 6))
    assert result["onset"] is None and result["thin"] is True


def test_a_break_that_was_searched_for_needs_more_than_one_named():
    """Eight that pass, then seven of which one does: as clean in 7 of 5,005
    orders where the break was named, and in 16 with every place it was looked
    for at."""
    points = alone(*[100] * 8, 0, 0, 0, 100, 0, 0, 0)
    at = points[8]["t"]
    assert change_points.detect(points, largest=True)["onset"]["t"] == at
    named = change_points.split_at(points, at, fewest=FEW, by_order=True)
    assert named["onset"]["p"] == pytest.approx(7 / 5005)
    searched = own(points)
    assert searched["onset"] is None and searched["thin"] is True


@pytest.mark.parametrize("turned", ["000111", "0010111", "00000111", "0001011011"])
def test_the_chance_of_an_order_is_counted_over_every_order(turned):
    """Against each order written out."""
    these = [mark == "1" for mark in turned]
    n, total = len(these), sum(these)

    def apart(order, place):
        gap = abs(n * sum(order[:place]) - place * total)
        return gap / math.sqrt(place * (n - place))

    places = range(change_points.MIN_SEGMENT, n - change_points.MIN_SEGMENT + 1)
    orders = [[i in held for i in range(n)] for held in combinations(range(n), total)]
    for k in places:
        seen = apart(these, k) - 1e-9
        for looked in (places, [k]):
            as_far = sum(
                any(apart(order, place) >= seen for place in looked) for order in orders
            )
            found = change_points._order_chance(these, k, looked)
            assert found == pytest.approx(as_far / len(orders)), (k, looked)


def test_series_reads_are_bounded():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    system, params = why_series.system_series_query(
        "p1", "error_rate", start, end, "hour"
    )
    assert "project_id = %(project_id)s" in system and params["project_id"] == "p1"
    assert "start_time < toDateTime(%(end)s, 'UTC')" in system
    assert "max_bytes_to_read" in system
    evals, params = why_series.eval_series_query("c1", start, end, "day", PASS_FAIL)
    assert "custom_eval_config_id = toUUID(%(config_id)s)" in evals
    assert "created_at < %(end)s" in evals and "max_bytes_to_read" in evals
    assert params["config_id"] == "c1" and "project_id" not in params
    # Newest version per row without FINAL, so the config can prune first.
    assert "FINAL" not in evals and "LIMIT 1 BY id" in evals
    assert "toStartOfDay(created_at, 'UTC')" in evals


def test_latency_series_read_the_p50_and_p95_of_the_digest():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    digest = "(quantilesTDigestMerge(0.5, 0.95, 0.99)(latency_q))"
    for metric, index in (("latency_p50", 1), ("latency_p95", 2)):
        sql, _ = why_series.system_series_query("p1", metric, start, start, "hour")
        assert f"{digest}[{index}] AS value" in sql, metric


SCOPE = [
    {"key": "attr:language", "op": "eq", "value": "Spanish"},
    {"key": "service_name", "op": "eq", "value": "Checkout"},
]


@pytest.mark.parametrize(
    "key",
    [
        "span_attr_str",
        "service_name OR 1=1",
        "Attr:language",
        "attr:",
        "attr:" + "x" * 4097,
        None,
        42,
    ],
)
def test_scope_keys_other_than_the_service_or_an_attribute_are_refused(key):
    with pytest.raises(ValueError):
        why_series.scope_attribute(key)
    with pytest.raises(ValueError):
        why_series.scope_predicate([{"key": key, "op": "eq", "value": "x"}])


@pytest.mark.parametrize(
    "item",
    [
        {"key": "service_name", "op": "contains", "value": "x"},
        {"key": "attr:language", "op": "eq", "value": 3},
    ],
)
def test_a_scope_filter_is_an_equality_on_text(item):
    with pytest.raises(ValueError):
        why_series.scope_predicate([item])


def test_an_attribute_key_shaped_like_sql_is_bound_never_written():
    key = "key'] OR 1=1 --"
    value = "x') OR ('1'='1"
    sql, params = why_series.system_series_query(
        "p1",
        "error_rate",
        T0,
        T0 + HOUR,
        "hour",
        [{"key": f"attr:{key}", "op": "eq", "value": value}],
    )
    assert key not in sql and value not in sql and value.lower() not in sql
    names = [name for name, bound in params.items() if bound == key]
    assert names and all(f"%({name})s" in sql for name in names)
    assert value.lower() in params.values()


def test_a_scoped_series_reads_only_the_matching_spans():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    sql, params = why_series.system_series_query(
        "p1", "error_rate", start, end, "hour", SCOPE
    )
    # The filters are matched once, on each span's latest version, read for
    # the project over the window's whole hours.
    service = "lowerUTF8(toString(service_name)) = %(scope_service_1)s"
    assert sql.count(service) == 1
    assert "FROM spans FINAL" in sql
    assert "winner.2 = 0 AND winner.3 = 1" in sql
    # The spans table's own attribute map, not the legacy name.
    assert "attrs_string[%(latest_filter_key_0)s]" in sql
    assert "span_attr" not in sql
    assert sql.count("project_id = %(project_id)s") == 1
    assert "max_bytes_to_read" in sql
    assert params["latest_filter_key_0"] == "language"
    # Text compares as the span filters compare it, ignoring case.
    assert params["latest_filter_param_0"] == "spanish"
    assert params["scope_service_1"] == "checkout"
    assert params["project_id"] == "p1"


def test_an_unscoped_series_reads_as_it_always_did():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    plain_sql, plain_params = why_series.system_series_query(
        "p1", "error_rate", start, end, "hour"
    )
    empty = why_series.system_series_query("p1", "error_rate", start, end, "hour", ())
    assert empty == (plain_sql, plain_params)
    assert "service_name" not in plain_sql and "span_attr" not in plain_sql
    assert set(plain_params) == {
        "project_id",
        "start",
        "end",
        "read_bytes",
        "result_rows",
    }


def test_series_build_narrows_system_metrics_only():
    project = SimpleNamespace(id="p1")
    reads = []

    def run(sql, params):
        reads.append((sql, params))
        return []

    metric = {"type": "system_metric", "id": "error_rate"}
    series.build(project, metric, T0, T0 + HOUR, "hour", run=run, filters=SCOPE)
    assert reads[-1][1]["scope_service_1"] == "checkout"
    series.build(project, metric, T0, T0 + HOUR, "hour", run=run)
    assert "scope_service_1" not in reads[-1][1]
    evals = {"type": "eval_metric", "id": "c1", "output": PASS_FAIL}
    with pytest.raises(ValueError):
        series.build(project, evals, T0, T0 + HOUR, "hour", run=run, filters=SCOPE)


def test_cost_and_span_count_count_empty_hours_as_zero():
    naive = T0.replace(tzinfo=None)
    rows = [
        {"t": naive, "value": 5.0, "units": 5},
        {"t": naive + 2 * HOUR, "value": 7.0, "units": 7},
    ]
    project = SimpleNamespace(id="p1")
    # The window covers four hours; the last has not started yet.
    now = T0 + timedelta(hours=2, minutes=30)

    def build(metric_id):
        metric = {"type": "system_metric", "id": metric_id}
        result = series.build(
            project, metric, T0, T0 + 4 * HOUR, "hour", run=lambda *_: rows, now=now
        )
        return [(p["t"] - T0, p["value"], p["n"]) for p in result["points"]]

    assert build("span_count") == [
        (0 * HOUR, 5.0, 5),
        (HOUR, 0.0, 0),
        (2 * HOUR, 7.0, 7),
    ]
    assert build("cost") == build("span_count")
    # A rate has no value without traffic, so its empty hours stay empty.
    assert build("error_rate") == [(0 * HOUR, 5.0, 5), (2 * HOUR, 7.0, 7)]


def test_cost_and_span_count_end_at_their_latest_rows():
    """Hours before the first rows and after the latest ones are not zero:
    rows not ingested yet (or a project not sending yet) are no evidence the
    count or the cost fell, so a series that stops does not read a drop to
    zero. With no rows at all, every hour that started is zero."""
    naive = T0.replace(tzinfo=None)
    rows = [
        {"t": naive + 2 * HOUR, "value": 5.0, "units": 5},
        {"t": naive + 4 * HOUR, "value": 7.0, "units": 7},
    ]
    project = SimpleNamespace(id="p1")
    metric = {"type": "system_metric", "id": "span_count"}
    # Eight hours in the window, every one started.
    now = T0 + 9 * HOUR

    def build(found):
        result = series.build(
            project, metric, T0, T0 + 8 * HOUR, "hour", run=lambda *_: found, now=now
        )
        return [(p["t"] - T0, p["value"], p["n"]) for p in result["points"]]

    assert build(rows) == [
        (2 * HOUR, 5.0, 5),
        (3 * HOUR, 0.0, 0),
        (4 * HOUR, 7.0, 7),
    ]
    assert build([]) == [(hour * HOUR, 0.0, 0) for hour in range(8)]


def test_viewers_can_call_both_read_only_posts():
    assert WhySeriesView.workspace_write_exempt is True
    assert WhyChangePointsView.workspace_write_exempt is True


@pytest.mark.django_db
def test_series_api_reads_a_project_metric(
    auth_client, observe_project, licensed, monkeypatch
):
    reads = recorded_reads(
        monkeypatch,
        [
            {"t": datetime(2026, 11, 2, 10), "value": 1.5, "units": 40},
            {"t": datetime(2026, 11, 2, 11), "value": None, "units": 3},
            {"t": datetime(2026, 11, 2, 12), "value": float("nan"), "units": 2},
        ],
    )
    body = series_body(observe_project, start="2026-11-02T10:30:00Z")
    response = auth_client.post(SERIES, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["unit"] == "%"
    # Buckets with no value or a value that is not finite are dropped.
    assert [(p["value"], p["n"]) for p in result["points"]] == [(1.5, 40)]
    assert result["points"][0]["t"].startswith("2026-11-02T10:00:00")
    assert reads[0]["project_id"] == str(observe_project.id)
    assert reads[0]["start"] == datetime(2026, 11, 2, 10)
    assert reads[0]["end"] == datetime(2026, 11, 3, 10)

    # Day buckets are UTC days, whatever offset the window is sent in.
    day = {**body, "bucket": "day", "start": "2026-11-02T03:30:00+05:30"}
    assert auth_client.post(SERIES, day, format="json").status_code == 200
    assert reads[-1]["start"] == datetime(2026, 11, 1)
    assert reads[-1]["end"] == datetime(2026, 11, 4)

    other_eval = {"type": "eval_metric", "id": "00000000-0000-4000-8000-000000000001"}
    missing = auth_client.post(SERIES, {**body, "metric": other_eval}, format="json")
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    unknown = {**body, "metric": {"type": "system_metric", "id": "nope"}}
    assert auth_client.post(SERIES, unknown, format="json").status_code == 400


@pytest.mark.django_db
def test_series_api_reads_only_eval_configs_of_the_project(
    auth_client,
    observe_project,
    organization,
    workspace,
    user,
    eval_template,
    licensed,
    monkeypatch,
):
    reads = recorded_reads(monkeypatch)
    own = pass_fail_config(observe_project, eval_template)
    metric = {"type": "eval_metric", "id": str(own.id)}
    ok = auth_client.post(SERIES, series_body(observe_project, metric), format="json")
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert len(reads) == 1

    elsewhere = Organization.objects.create(name="Elsewhere")
    others = [
        project_in(organization, workspace, "Sibling"),
        project_in(
            elsewhere,
            Workspace.objects.create(
                name="Other", organization=elsewhere, created_by=user
            ),
            "Elsewhere",
        ),
    ]
    for project in others:
        config = pass_fail_config(project, eval_template)
        metric = {"type": "eval_metric", "id": str(config.id)}
        body = series_body(observe_project, metric)
        response = auth_client.post(SERIES, body, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND, project.name
    own.deleted = True
    own.save()
    metric = {"type": "eval_metric", "id": str(own.id)}
    body = series_body(observe_project, metric)
    assert auth_client.post(SERIES, body, format="json").status_code == 404
    assert len(reads) == 1


@pytest.mark.django_db
def test_series_api_needs_insights_and_a_project_in_scope(
    auth_client, observe_project, organization, user, licensed, monkeypatch
):
    reads = recorded_reads(monkeypatch)
    body = series_body(observe_project)
    assert auth_client.post(SERIES, body, format="json").status_code == 200
    assert len(reads) == 1

    elsewhere = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere):
        hidden = project_in(
            org,
            Workspace.objects.create(name="Other", organization=org, created_by=user),
            "Hidden",
        )
        for metric in (
            {"type": "system_metric", "id": "error_rate"},
            {"type": "eval_metric", "id": "00000000-0000-4000-8000-000000000001"},
        ):
            response = auth_client.post(
                SERIES, series_body(hidden, metric), format="json"
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND
    licensed.clear()
    refused = auth_client.post(SERIES, body, format="json")
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert len(reads) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("enabled, per_query", [(False, True), (True, False)])
def test_a_series_with_no_cluster_to_read_is_not_an_empty_series(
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
    body = series_body(observe_project, {"type": "system_metric", "id": "span_count"})
    response = auth_client.post(SERIES, body, format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"not_connected" in response.content
    # The events lanes still read that as no rows, so they show not connected.
    assert events.clickhouse_rows("SELECT 1", {}) == []


@pytest.mark.django_db
def test_series_api_refuses_windows_outside_its_bounds(
    auth_client, observe_project, licensed, monkeypatch
):
    reads = recorded_reads(monkeypatch)
    start = "2026-10-01T00:00:00Z"
    longest = series_body(observe_project, start=start, end="2026-11-12T00:00:00Z")
    assert auth_client.post(SERIES, longest, format="json").status_code == 200
    assert len(reads) == 1
    for end in ("2026-11-12T00:00:01Z", start):
        body = series_body(observe_project, start=start, end=end)
        response = auth_client.post(SERIES, body, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, end
    assert len(reads) == 1


@pytest.mark.django_db
def test_change_points_api_answers_and_needs_insights(auth_client, licensed):
    points = posted(hourly([90.0] * 6 + [70.0] * 6))
    response = auth_client.post(CHANGE_POINTS, {"points": points}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["onset"]["direction"] == "down"
    # min_effect defaults to 0, and noise without a step is still noise.
    noise = {"points": posted(hourly([90 + w for w in WIGGLE * 6]))}
    response = auth_client.post(CHANGE_POINTS, noise, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["is_noise"] is True
    licensed.clear()
    refused = auth_client.post(CHANGE_POINTS, {"points": points}, format="json")
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED


@pytest.mark.django_db
def test_change_points_api_holds_the_band_at_zero_for_a_series_never_below_it(
    auth_client, licensed
):
    # Mean ± 2 sd of a near-zero series reaches below zero; a series that
    # never reads below zero answers a band held at zero, as the page shows
    # an explanation's band.
    near_zero = hourly([0, 0, 4, 0, 0, 3, 0, 0, 5, 0, 0, 2])
    assert change_points.detect(near_zero)["normal_band"]["lo"] < 0
    body = {"points": posted(near_zero)}
    response = auth_client.post(CHANGE_POINTS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    band = response.json()["result"]["normal_band"]
    raw = change_points.detect(near_zero)["normal_band"]
    assert band["lo"] == 0.0 and band["hi"] == pytest.approx(raw["hi"])
    # A series that does read below zero keeps the band its spread gives.
    signed = hourly([-1, 1, -2, 2, -1, 1, -2, 2])
    response = auth_client.post(
        CHANGE_POINTS, {"points": posted(signed)}, format="json"
    )
    assert response.json()["result"]["normal_band"]["lo"] < -2


@pytest.mark.django_db
def test_eval_series_follow_the_eval_output_type(
    auth_client, observe_project, eval_template, licensed, monkeypatch
):
    reads = []
    monkeypatch.setattr(
        events, "connected_rows", lambda sql, _: reads.append(sql) or []
    )
    config = CustomEvalConfig.objects.create(
        name="Judge",
        project=observe_project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    body = series_body(observe_project, {"type": "eval_metric", "id": str(config.id)})
    expected = (
        ("Pass/Fail", "output_bool = 1"),
        ("score", "assumeNotNull(output_float) * 100"),
    )
    for output, value in expected:
        eval_template.config = {**eval_template.config, "output": output}
        eval_template.save()
        response = auth_client.post(SERIES, body, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        assert value in reads[-1]
        assert "countIf(" in reads[-1]
    # A choices eval has no single value per bucket.
    eval_template.config = {**eval_template.config, "output": "choices"}
    eval_template.save()
    refused = auth_client.post(SERIES, body, format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert len(reads) == 2


@pytest.mark.django_db
def test_change_points_refuse_values_detection_cannot_square(auth_client, licensed):
    points = posted(hourly([1e300] * 6))
    response = auth_client.post(CHANGE_POINTS, {"points": points}, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    fine = posted(hourly([1.0] * 6))
    for value in ("NaN", "Infinity"):
        bad = [*fine[:5], {**fine[5], "value": value}]
        response = auth_client.post(CHANGE_POINTS, {"points": bad}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, value


@pytest.mark.django_db
def test_change_points_refuse_inputs_outside_their_bounds(auth_client, licensed):
    most = posted(hourly([1.0] * 2000))
    response = auth_client.post(CHANGE_POINTS, {"points": most}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    extra = {"t": (T0 + timedelta(hours=2000)).isoformat(), "value": 1.0, "n": 50}
    too_many = {"points": [*most, extra]}
    response = auth_client.post(CHANGE_POINTS, too_many, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    few = posted(hourly([1.0] * 6))
    for max_breaks in (0, 4):
        body = {"points": few, "max_breaks": max_breaks}
        response = auth_client.post(CHANGE_POINTS, body, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, max_breaks
