"""The Topics overview's numbers (tracer/services/topics/analytics.py).

Compare windows, TopicRows (outcomes, share, the measure's change, its q and
significance, chips), merged topics folding into their target, Other, the
no-problem share, feelings, unit words and the why lookup's absence. Facts
and assignments are written through topics-2's store.
"""

from __future__ import annotations

import sys
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.project import Project
from tracer.models.topics import TopicConfig, TopicStatus
from tracer.models.why import SOURCE_UI, ChangeMarker
from tracer.services.topics import analytics, measures, store
from tracer.tests._topics import live, topic

pytestmark = pytest.mark.django_db

NOW = timezone.now().replace(microsecond=0)
WINDOW = (NOW - timedelta(days=7), NOW)
THIS_WEEK = NOW - timedelta(hours=2)
LAST_WEEK = NOW - timedelta(days=8)


def fact(project, owner, *, lens="want", started_at=THIS_WEEK, **fields):
    row = {
        "user_id": fields.pop("user_id", ""),
        "started_at": started_at,
        "last_seen_at": started_at,
        "summary": "A session",
        "lens_readings": {},
        "outcome": "resolved",
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": {},
        "no_tool": False,
        "silent_failure": False,
        "language": "",
        "quotes": [],
        "broke_turn": None,
        "metrics": {},
        "attrs": {},
        "evals": {},
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started_at,
    }
    row.update(fields)
    made = store.upsert_fact(project, "sessions", str(uuid.uuid4()), **row)
    store.assign(
        project,
        lens,
        made,
        str(owner.id) if owner is not None else None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return made


def many(project, owner, n, resolved, *, started_at=THIS_WEEK, **fields):
    """``n`` facts, the first ``resolved`` resolved, the rest unresolved."""
    return [
        fact(
            project,
            owner,
            started_at=started_at,
            outcome="resolved" if i < resolved else "unresolved",
            **fields,
        )
        for i in range(n)
    ]


def weeks_ago(project, lens="want"):
    """A session three weeks old, so that a topic first seen this week is one
    the lens did not see before."""
    return fact(project, None, lens=lens, started_at=NOW - timedelta(days=21))


def rows_by_id(project, lens="want", **kwargs):
    kwargs.setdefault("window", WINDOW)
    kwargs.setdefault("compare", "prev7")
    kwargs.setdefault("measure_id", "resolution_rate")
    kwargs.setdefault("unit_ids", None)
    return {row["id"]: row for row in analytics.topic_rows(project, lens, **kwargs)}


def marker(project, name="v2.4", at=None):
    return ChangeMarker.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        name=name,
        at=at or NOW - timedelta(days=2),
        source=SOURCE_UI,
    )


# ── compare_window ──────────────────────────────────────────────────────────
def test_compare_none(observe_project):
    assert analytics.compare_window(observe_project, WINDOW, "none") == {
        "mode": "none",
        "label": "None",
        "start": None,
        "end": None,
        "marker": None,
    }


def test_compare_previous_7_days_on_a_week(observe_project):
    result = analytics.compare_window(observe_project, WINDOW, "prev7")
    assert result["mode"] == "prev7"
    assert result["label"] == "Previous 7 days"
    assert result["start"] == WINDOW[0] - timedelta(days=7)
    assert result["end"] == WINDOW[0]


def test_compare_previous_30_days_on_30_days(observe_project):
    month = (NOW - timedelta(days=30), NOW)
    result = analytics.compare_window(observe_project, month, "prev30")
    assert result["label"] == "Previous 30 days"
    assert result["start"] == month[0] - timedelta(days=30)
    assert result["end"] == month[0]


# On prev7 a day is set against one day, so a count is never set against a
# span of another length (one day against seven read as -84%).
def test_compare_on_a_day_is_the_same_day_last_week(observe_project):
    day = (NOW - timedelta(hours=24), NOW)
    result = analytics.compare_window(observe_project, day, "prev7")
    assert result["mode"] == "prev7"
    assert result["label"] == "Same day last week"
    assert result["start"] == day[0] - timedelta(days=7)
    assert result["end"] == day[1] - timedelta(days=7)
    assert result["scale"] == 1.0


# Previous 30 days is the 30 days before the window (the design's Compare);
# its counts are set against the window's through ``scale``.
@pytest.mark.parametrize("window_days", [1, 7])
def test_compare_previous_30_days_is_the_30_days_before(observe_project, window_days):
    window = (NOW - timedelta(days=window_days), NOW)
    result = analytics.compare_window(observe_project, window, "prev30")
    assert result["label"] == "Previous 30 days"
    assert result["start"] == window[0] - timedelta(days=30)
    assert result["end"] == window[0]
    assert result["scale"] == pytest.approx(window_days / 30)
    assert analytics.count_scale(result) == pytest.approx(window_days / 30)
    assert analytics.count_scale(None) == 1.0


def test_grew_is_read_per_day_against_a_longer_compare(observe_project):
    live(observe_project)
    owner = topic(observe_project, "Refunds", first_seen_at=NOW - timedelta(days=60))
    # 60 this week; 151 over the 30 days before: 35 a week, so 1.7 times as
    # many, while the others held at 58 a week.
    many(observe_project, owner, 60, 60)
    many(observe_project, owner, 150, 150, started_at=NOW - timedelta(days=20))
    many(observe_project, None, 58, 58)
    many(observe_project, None, 249, 249, started_at=NOW - timedelta(days=20))
    # The 30 days hold data from their first day: a full baseline, scaled by
    # its 30 days (one that held fewer days is scaled by those instead).
    fact(observe_project, owner, started_at=NOW - timedelta(days=36, hours=12))
    rows = rows_by_id(observe_project, compare="prev30")
    assert "grew" in rows[str(owner.id)]["chips"]
    # Set against the 30 days' raw count it would have read as fewer.
    assert "fewer" not in rows[str(owner.id)]["chips"]


def test_a_day_against_30_is_tagged_only_with_enough_to_expect(observe_project):
    """Past 24 hours against the previous 30 days: 90 sessions in those are 3
    a day, so a day of none says nothing; 900 are 30, and a day of 3 does."""
    live(observe_project)
    small = topic(observe_project, "Refunds")
    large = topic(observe_project, "Log in")
    many(observe_project, large, 3, 3)
    many(observe_project, None, 10, 10)
    for owner, before in ((small, 90), (large, 900), (None, 300)):
        many(
            observe_project,
            owner,
            before,
            before,
            started_at=NOW - timedelta(days=10),
        )
    fact(observe_project, None, started_at=NOW - timedelta(days=30, hours=20))
    rows = rows_by_id(
        observe_project, window=(NOW - timedelta(days=1), NOW), compare="prev30"
    )
    assert not {"grew", "fewer"} & set(rows[str(small.id)]["chips"])
    assert "fewer" in rows[str(large.id)]["chips"]


def test_compare_previous_7_days_on_30_days_never_overlaps(observe_project):
    month = (NOW - timedelta(days=30), NOW)
    result = analytics.compare_window(observe_project, month, "prev7")
    assert result["label"] == "Previous 30 days"
    assert result["start"] == month[0] - timedelta(days=30)
    assert result["end"] == month[0]


def test_compare_before_a_release(observe_project):
    release = marker(observe_project)
    result = analytics.compare_window(observe_project, WINDOW, f"release:{release.id}")
    assert result["mode"] == "release"
    assert result["label"] == "Before v2.4"
    assert result["end"] == release.at
    assert result["start"] == release.at - timedelta(days=7)
    assert result["marker"] == {"id": str(release.id), "name": "v2.4", "at": release.at}


def test_compare_an_unknown_release(observe_project):
    with pytest.raises(analytics.CompareError) as raised:
        analytics.compare_window(observe_project, WINDOW, f"release:{uuid.uuid4()}")
    assert raised.value.code == "unknown_release"


def test_compare_a_release_of_another_project(observe_project, organization, workspace):
    other = Project.objects.create(
        name="Other",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type=observe_project.model_type,
    )
    release = marker(other)
    with pytest.raises(analytics.CompareError):
        analytics.compare_window(observe_project, WINDOW, f"release:{release.id}")


def test_compare_a_release_older_than_30_days(observe_project):
    release = marker(observe_project, at=NOW - timedelta(days=5))
    old_window = (NOW + timedelta(days=30), NOW + timedelta(days=37))
    with pytest.raises(analytics.CompareError) as raised:
        analytics.compare_window(observe_project, old_window, f"release:{release.id}")
    assert raised.value.code == "release_out_of_range"


# ── TopicRows ───────────────────────────────────────────────────────────────
def test_rows_carry_the_description_and_when_first_seen(observe_project):
    live(observe_project)
    seen = NOW - timedelta(days=3)
    refunds = topic(
        observe_project,
        "Refunds",
        description="Where a refund is",
        first_seen_at=seen,
    )
    login = topic(observe_project, "Login")
    many(observe_project, refunds, 4, 2)
    many(observe_project, login, 4, 2)

    rows = rows_by_id(observe_project)

    assert rows[str(refunds.id)]["description"] == "Where a refund is"
    assert rows[str(refunds.id)]["first_seen_at"].startswith(seen.date().isoformat())
    assert rows[str(login.id)]["description"] == ""
    # The list's trend counts sessions a day alone: no measure a day.
    assert rows[str(refunds.id)]["measure_daily"] == []

    # Over time asks for the measure a day beside the sparkline's sessions,
    # on the same days.
    rows = rows_by_id(observe_project, _context={"daily_measure": True})
    daily = rows[str(refunds.id)]["measure_daily"]
    spark = rows[str(refunds.id)]["sparkline"]
    assert [p["date"] for p in daily] == [p["date"] for p in spark]
    read = [p["value"] for p in daily if p["value"] is not None]
    assert read and read[-1] == pytest.approx(0.5)
    # Every session has an outcome, so each is a reading of this rate.
    assert [p["readings"] for p in daily] == [p["value"] for p in spark]


def test_over_time_rows_name_only_the_release_each_topic_is_worse_on(
    observe_project, monkeypatch
):
    from tracer.services.topics import release_attribution

    shipped = NOW - timedelta(days=8)
    asked = {}

    def attribute_many(project, lens, topic_ids, *, window, measure_id):
        asked.update(ids=list(topic_ids), window=window, measure=measure_id)
        release = {"id": "m1", "name": "Prompt v2.4", "at": shipped}
        return {
            "refunds": [{**release, "attributed": True, "rule": "rate_gap"}],
            "track": [{**release, "attributed": False, "rule": None}],
        }

    monkeypatch.setattr(release_attribution, "attribute_many", attribute_many)
    rows = [
        {"id": "track", "measure": {"delta": 0.01}},
        {"id": "new", "measure": {"delta": None}},
        {"id": "refunds", "measure": {"delta": -0.31}},
    ]
    analytics._row_releases(
        observe_project, "want", rows, end=NOW, measure_id="resolution_rate"
    )
    # The rule is read worst-moving first, over the 14 days the cards draw.
    assert asked["ids"] == ["refunds", "track", "new"]
    assert asked["window"] == (NOW - timedelta(days=14), NOW)
    assert asked["measure"] == "resolution_rate"
    by_id = {row["id"]: row["release"] for row in rows}
    assert by_id["refunds"] == {
        "id": "m1",
        "name": "Prompt v2.4",
        "at": shipped.isoformat(),
    }
    # A steady topic, and one the rule was not read for, name none.
    assert by_id["track"] is None and by_id["new"] is None

    def broken(*_args, **_kwargs):
        raise RuntimeError("read failed")

    monkeypatch.setattr(release_attribution, "attribute_many", broken)
    rows = [{"id": "refunds", "measure": {"delta": -0.31}}]
    analytics._row_releases(
        observe_project, "want", rows, end=NOW, measure_id="resolution_rate"
    )
    assert rows[0]["release"] is None


def test_over_time_rows_with_nothing_before_are_read_by_their_drawn_change(
    observe_project, monkeypatch
):
    # Past 14D on two weeks of data: no row has a change against the period
    # before, so the topic whose drawn line fell is read first (it named no
    # release at 14D before, the rule's read stopping at the first rows).
    from tracer.services.topics import release_attribution

    asked = {}

    def attribute_many(project, lens, topic_ids, *, window, measure_id):
        asked.update(ids=list(topic_ids))
        return {}

    monkeypatch.setattr(release_attribution, "attribute_many", attribute_many)

    def drawn(first, last):
        return [{"date": f"d{i}", "value": first} for i in range(7)] + [
            {"date": f"d{7 + i}", "value": last} for i in range(7)
        ]

    rows = [
        {"id": "track", "measure": {"delta": None}, "measure_daily": drawn(0.9, 0.9)},
        {"id": "blank", "measure": {"delta": None}, "measure_daily": []},
        {
            "id": "refunds",
            "measure": {"delta": None},
            "measure_daily": drawn(0.92, 0.6),
        },
    ]
    analytics._row_releases(
        observe_project, "want", rows, end=NOW, measure_id="resolution_rate"
    )
    assert asked["ids"] == ["refunds", "track", "blank"]


def test_rows_carry_outcomes_share_and_the_measure_change(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    login = topic(observe_project, "Login")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    many(observe_project, login, 50, 45)
    many(observe_project, login, 50, 46, started_at=LAST_WEEK)
    fact(observe_project, None, outcome="escalated")

    rows = rows_by_id(observe_project)
    row = rows[str(refunds.id)]
    assert row["sessions"] == 100
    assert row["share"] == pytest.approx(100 / 151)
    assert row["outcomes"] == {
        "resolved": 61,
        "partial": 0,
        "escalated": 0,
        "unresolved": 39,
        "unclear": 0,
    }
    assert row["measure"]["value"] == pytest.approx(0.61)
    assert row["measure"]["previous"] == pytest.approx(0.92)
    assert row["measure"]["delta"] == pytest.approx(-0.31)
    assert row["measure"]["q"] is not None and row["measure"]["q"] < 0.1
    assert row["measure"]["significant"] is True
    assert "got_worse" in row["chips"]
    assert len(row["sparkline"]) == analytics.DAILY_DAYS
    steady = rows[str(login.id)]
    assert steady["measure"]["significant"] is False
    assert "got_worse" not in steady["chips"]
    # BH q-values are at least the Fisher p.
    assert steady["measure"]["q"] >= row["measure"]["q"]


def test_no_change_of_a_cost_is_called_one(observe_project):
    """Nothing tests a cost against chance, so the list never calls it worse,
    not even at twice as much on 40 sessions a week."""
    live(observe_project)
    costs = {"Refunds": (0.0, 0.02), "Login": (0.01, 0.02)}
    for name, (before, now) in costs.items():
        owner = topic(observe_project, name)
        cost = {"cost_usd": before}
        many(observe_project, owner, 40, 40, started_at=LAST_WEEK, metrics=cost)
        many(observe_project, owner, 40, 40, metrics={"cost_usd": now})
    rows = analytics.topic_rows(
        observe_project,
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id="cost_per_session",
        unit_ids=None,
    )
    found = {row["name"]: row for row in rows}
    refunds, login = found["Refunds"]["measure"], found["Login"]["measure"]
    assert (refunds["previous"], refunds["value"]) == pytest.approx((0, 0.02))
    assert login["delta"] == pytest.approx(0.01)
    for row in found.values():
        assert row["measure"]["significant"] is False
        assert row["measure"]["q"] is None
        assert "got_worse" not in row["chips"]


@pytest.mark.parametrize(
    "value, previous, far",
    [
        (112, 100, True),
        (88, 100, True),
        (111, 100, False),
        # Of a change from 0 nobody can say how much it is.
        (0.02, 0.0, False),
        (0.02, None, False),
        (None, 0.02, False),
    ],
)
def test_a_large_change_of_a_number_is_worth_asking_about(value, previous, far):
    assert analytics.moved_far(value, previous) is far


def test_merged_topics_fold_into_their_target(observe_project):
    live(observe_project)
    target = topic(observe_project, "Refund status")
    merged = topic(
        observe_project, "Refund delay", status=TopicStatus.MERGED, merged_into=target
    )
    many(observe_project, target, 30, 30)
    many(observe_project, merged, 10, 0)
    rows = rows_by_id(observe_project, compare="none")
    assert str(merged.id) not in rows
    row = rows[str(target.id)]
    assert row["sessions"] == 40
    assert row["outcomes"]["unresolved"] == 10
    assert row["measure"]["value"] == pytest.approx(30 / 40)


def test_at_most_two_chips_in_priority_order(observe_project):
    live(observe_project)
    weeks_ago(observe_project)
    fresh = topic(observe_project, "Gift cards")
    many(observe_project, fresh, 60, 20, no_tool=True, metrics={"cost_usd": 1.0})
    old = topic(observe_project, "Refunds")
    many(observe_project, old, 60, 20, no_tool=True)
    many(observe_project, old, 40, 38, started_at=LAST_WEEK, no_tool=True)
    rows = rows_by_id(observe_project)
    # new, no_tool and costs_most all hold; only the first two show.
    assert rows[str(fresh.id)]["chips"] == ["new", "no_tool"]
    assert rows[str(old.id)]["chips"] == ["got_worse", "no_tool"]


def test_a_sorting_topic_shows_sorting_first(observe_project):
    live(observe_project)
    sorting = topic(
        observe_project,
        "Address change",
        first_seen_at=NOW - timedelta(days=1),
        sort_progress={"done": 10, "total": 40, "started_at": NOW.isoformat()},
    )
    many(observe_project, sorting, 5, 5)
    row = rows_by_id(observe_project, compare="none")[str(sorting.id)]
    assert row["chips"][0] == "sorting"
    assert row["sorting"] == {"done": 10, "total": 40, "pct": 0.25}


def test_a_split_topic_keeps_its_count_until_its_parts_finish(observe_project):
    """topic.js:854-874: "the original stays until they finish". Its units
    sort into the parts at once; meanwhile it reads the count it had, not 0
    beside them. Once it is no longer sorting, it reads its own again."""
    live(observe_project)
    started = {"done": 0, "total": 40, "started_at": NOW.isoformat()}
    late = topic(observe_project, "Refund late", sort_progress=started)
    lost = topic(observe_project, "Refund lost", sort_progress=started)
    source = topic(
        observe_project,
        "Refund status",
        sort_progress=started,
        origin_ref={"split_into": [str(late.id), str(lost.id)]},
    )
    many(observe_project, late, 6, 3)
    many(observe_project, lost, 4, 4)
    many(observe_project, source, 1, 1)

    rows = rows_by_id(observe_project, compare="none")

    assert rows[str(source.id)]["sessions"] == 11
    assert rows[str(late.id)]["sessions"] == 6
    source.sort_progress = {**started, "finished_at": NOW.isoformat()}
    source.save(update_fields=["sort_progress"])
    assert rows_by_id(observe_project, compare="none")[str(source.id)]["sessions"] == 1


def test_a_topic_nothing_could_seed_says_so(observe_project):
    """Add topic by name alone on a deployment whose sessions can't be
    compared with words: the re-sort finishes it with no_seed, and its row
    says it couldn't sort rather than reading as an empty topic."""
    live(observe_project)
    done = {
        "done": 0,
        "total": 40,
        "started_at": NOW.isoformat(),
        "finished_at": NOW.isoformat(),
        "error": "no_seed",
    }
    added = topic(
        observe_project, "Flaky test retry", origin="user", sort_progress=done
    )
    found = topic(observe_project, "Orders", sort_progress=done)
    many(observe_project, found, 5, 5)
    rows = rows_by_id(observe_project, compare="none")
    assert rows[str(added.id)]["chips"][0] == "unsorted"
    assert rows[str(added.id)]["sorting"] is None
    # A topic the pipeline found holds its sessions: no such chip.
    assert "unsorted" not in rows[str(found.id)]["chips"]


def test_a_silent_failure_chip(observe_project):
    live(observe_project)
    quiet = topic(observe_project, "Order status")
    loud = topic(observe_project, "Login")
    many(
        observe_project,
        quiet,
        40,
        30,
        signals={"reasked": 1},
        metrics={"error_count": 0},
    )
    many(
        observe_project,
        loud,
        200,
        180,
        signals={"reasked": 0},
        metrics={"error_count": 1},
    )
    rows = rows_by_id(observe_project, compare="none")
    assert "silent_failure" in rows[str(quiet.id)]["chips"]
    assert "silent_failure" not in rows[str(loud.id)]["chips"]
    # The chip's signal and its rates, so its tooltip can name them.
    silent = rows[str(quiet.id)]["silent"]
    assert silent["signal"] == "reasked"
    assert silent["rate"] == pytest.approx(1.0)
    assert silent["project_rate"] < 0.5
    assert rows[str(loud.id)]["silent"] is None


def _group(n, errored=0, **signals):
    return {"n": n, "errored": errored, **{f"s_{k}": v for k, v in signals.items()}}


# An 11% re-asked baseline; nothing else is ever lifted.
BASE_11 = {"reasked": 0.11, "corrected": 0.0, "left_mid": 0.0, "asked_human": 0.0}


def test_the_silent_rule_at_its_edges():
    # Errors on at most 2% of the units: 2 of 100 pass, 3 do not.
    assert measures.silent_on(100, 2, 0.35, 0.11)
    assert not measures.silent_on(100, 3, 0.35, 0.11)
    # 30 units or more.
    assert not measures.silent_on(29, 0, 15 / 29, 0.11)
    assert measures.silent_on(30, 0, 15 / 30, 0.11)
    # Twice the baseline: 22% on 11%.
    assert measures.silent_on(100, 0, 0.23, 0.11)
    assert not measures.silent_on(100, 0, 0.21, 0.11)
    # And 10 points above it: 14% on 4%.
    assert measures.silent_on(100, 0, 0.15, 0.04)
    assert not measures.silent_on(100, 0, 0.13, 0.04)
    # Exactly on an edge counts, float noise aside (0.05 + 0.10 > 0.15).
    assert measures.silent_on(100, 0, 0.15, 0.05)
    assert measures.silent_on(100, 0, 0.22, 0.11)
    # The list's rows read the same rule off their counts.
    assert analytics.silent_signal(_group(100, 2, reasked=35), BASE_11) == "reasked"
    assert analytics.silent_signal(_group(100, 3, reasked=35), BASE_11) is None
    assert analytics.silent_signal(_group(29, reasked=15), BASE_11) is None
    assert analytics.silent_signal(_group(30, reasked=15), BASE_11) == "reasked"
    assert analytics.silent_signal(_group(100, reasked=23), BASE_11) == "reasked"
    assert analytics.silent_signal(_group(100, reasked=21), BASE_11) is None
    low = {**BASE_11, "reasked": 0.04}
    assert analytics.silent_signal(_group(100, reasked=15), low) == "reasked"
    assert analytics.silent_signal(_group(100, reasked=13), low) is None


def test_asking_for_a_person_on_a_hand_off_topic_is_no_silent_failure(
    observe_project,
):
    group = _group(100, asked_human=40)
    base = {**BASE_11, "asked_human": 0.06}
    assert analytics.silent_signal(group, base) == "asked_human"
    assert analytics.silent_signal(group, base, expected_handoff=True) is None
    assert analytics.silent_detail(group, base, expected_handoff=True) is None

    live(observe_project)
    human = topic(observe_project, "Talk to a human", expected_handoff=True)
    many(
        observe_project,
        human,
        40,
        40,
        signals={"asked_human": 1},
        metrics={"error_count": 0},
    )
    many(observe_project, None, 200, 200, signals={"asked_human": 0})
    row = rows_by_id(observe_project, compare="none")[str(human.id)]
    assert "silent_failure" not in row["chips"]
    assert row["silent"] is None


def test_the_silent_baseline_falls_back_to_the_lens_own_rates():
    groups = {"a": {"n": 100, "s_reasked": 10}, None: {"n": 300, "s_reasked": 30}}
    # A kept totals copy from before they carried the signals.
    kept = analytics.window_signal_rates({"matched": 400, "signals": None}, "short")
    assert kept is None
    base = analytics.silent_base(kept, groups)
    assert base == analytics.project_rates(groups)
    assert base["reasked"] == pytest.approx(0.10)
    given = {"reasked": 0.3, "corrected": 0.0, "left_mid": 0.0, "asked_human": 0.0}
    assert analytics.silent_base(given, groups) is given


def test_a_day_is_not_fewer_against_a_whole_week(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    day = (NOW - timedelta(hours=24), NOW)
    many(observe_project, refunds, 40, 30)
    # The same day last week, then the rest of the week before today.
    many(observe_project, refunds, 40, 30, started_at=THIS_WEEK - timedelta(days=7))
    many(observe_project, refunds, 200, 150, started_at=NOW - timedelta(days=3))
    row = rows_by_id(observe_project, window=day)[str(refunds.id)]
    assert row["sessions"] == 40
    assert "fewer" not in row["chips"]
    assert row["measure"]["previous"] == pytest.approx(0.75)


def test_daily_reads_as_many_days_as_asked(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    old = NOW - timedelta(days=25)
    many(observe_project, refunds, 10, 4, started_at=old)
    many(observe_project, refunds, 10, 9)
    old_day = old.date().isoformat()

    def read(**kwargs):
        return analytics.daily(
            observe_project,
            "want",
            [str(refunds.id)],
            window=(NOW - timedelta(days=30), NOW),
            measure_id="resolution_rate",
            unit_ids=None,
            **kwargs,
        )[str(refunds.id)]

    month = read(days=30)
    assert len(month) == 30
    [point] = [p for p in month if p["date"] == old_day]
    assert point["sessions"] == 10
    assert point["measure"] == pytest.approx(0.4)
    fortnight = read()
    assert len(fortnight) == analytics.DAILY_DAYS
    assert old_day not in {p["date"] for p in fortnight}


def test_a_topic_move_three_weeks_back_on_past_30_days_has_a_see_why(
    observe_project, monkeypatch
):
    """A topic's rate stepped up 20 days ago, just after a release: on Past
    30 days its See why opens with the release fitting it. A week's window
    does not reach back to it, as before."""
    from tracer.services.why import events, lookup

    monkeypatch.setattr(events, "clickhouse_rows", lambda *_: [])
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    low, high = [4, 5, 3, 5, 4, 5, 4], [9, 8, 9, 9, 8, 9, 8, 9, 9]
    for days_back, resolved in zip(range(27, 11, -1), low + high, strict=True):
        started_at = NOW - timedelta(days=days_back)
        many(observe_project, refunds, 10, resolved, started_at=started_at)
    step = (NOW - timedelta(days=20)).replace(hour=0, minute=0, second=0)
    marker(observe_project, at=step - timedelta(hours=1))

    def query(key, days):
        return {
            "key": key,
            "metric": {"type": "topic_measure", "id": "resolution_rate"},
            "topic_id": str(refunds.id),
            "lens": "want",
            "start": NOW - timedelta(days=days),
            "end": NOW,
            "moved": "up",
        }

    found = lookup.lookup(observe_project, [query("month", 30), query("week", 7)])
    month = found["month"]
    assert month["clickable"] is True
    assert month["direction"] == "up"
    assert month["fits"] >= 1
    assert month["create"]["metric"]["topic_id"] == str(refunds.id)
    assert month["create"]["bucket"] == "day"
    week = found["week"]
    assert (week["clickable"], week["fits"], week["create"]) == (False, 0, None)


def test_with_why_and_no_lookup_module_gives_no_why(observe_project, monkeypatch):
    monkeypatch.setitem(sys.modules, "tracer.services.why.lookup", None)
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    row = rows_by_id(observe_project, with_why=True)[str(refunds.id)]
    assert row["measure"]["significant"] is True
    assert row["why"] is None


def test_with_why_reads_the_lookup_for_significant_rows(observe_project, monkeypatch):
    import types

    module = types.ModuleType("tracer.services.why.lookup")
    seen = []

    def lookup(project, queries):
        seen.extend(queries)
        return {q["key"]: {"explanation_id": "e1", "clickable": True} for q in queries}

    module.lookup = lookup
    monkeypatch.setitem(sys.modules, "tracer.services.why.lookup", module)
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    row = rows_by_id(observe_project, with_why=True)[str(refunds.id)]
    assert row["why"] == {"explanation_id": "e1", "clickable": True}
    assert seen[0]["metric"] == {"type": "topic_measure", "id": "resolution_rate"}


# ── overview ────────────────────────────────────────────────────────────────
def overview(project, lens="want", **kwargs):
    kwargs.setdefault("window", WINDOW)
    kwargs.setdefault("compare", "prev7")
    kwargs.setdefault("measure_id", "resolution_rate")
    kwargs.setdefault("unit_ids", None)
    kwargs.setdefault("sort", None)
    kwargs.setdefault("with_why", False)
    return analytics.overview(project, lens, **kwargs)


def test_overview_counts_other_and_totals(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    many(observe_project, refunds, 4, 2)
    fact(observe_project, None)
    fact(observe_project, None, outcome="unresolved")
    result = overview(observe_project)
    other = result["other"]
    assert (other["sessions"], other["label"]) == (2, "Other")
    assert other["share"] == pytest.approx(2 / 6)
    assert other["outcomes"]["unresolved"] == other["outcomes"]["resolved"] == 1
    assert other["measure"]["value"] == pytest.approx(0.5)
    assert result["totals"]["sessions"] == 6
    assert result["totals"]["matched_sessions"] == 6
    assert result["totals"]["measure"]["value"] == pytest.approx(3 / 6)
    assert result["source"] == "live" and result["sample"] is None
    assert result["measure"]["id"] == "resolution_rate"
    assert result["compare"]["label"] == "Previous 7 days"
    assert result["no_problem"] is None and result["feelings"] is None
    assert result["outcome_labels"]["escalated"] == "Escalated"


def test_the_other_row_carries_its_change_cost_and_feelings(observe_project):
    live(observe_project)
    topic(observe_project, "Refunds")
    many(observe_project, None, 40, 10, metrics={"cost_usd": 0.5}, feeling="confused")
    many(observe_project, None, 40, 30, started_at=LAST_WEEK)
    other = overview(observe_project)["other"]
    assert other["sessions"] == 40 and other["share"] == 1.0
    assert other["measure"]["value"] == pytest.approx(0.25)
    assert other["measure"]["previous"] == pytest.approx(0.75)
    assert other["measure"]["significant"] is True
    assert other["cost"] == {"total_usd": 20.0, "per_session_usd": 0.5}
    assert other["feelings"]["confused"] == 40


def test_a_session_the_lens_holds_no_row_of_is_in_no_topic(observe_project):
    """One read in another embedding model waits for the nightly refit: the
    rows still add up to every session, but while a sort is under way it is
    only not sorted yet."""
    config = live(observe_project)
    refunds = topic(observe_project, "Refunds")
    many(observe_project, refunds, 3, 3)
    fact(observe_project, None, lens="feel")
    result = overview(observe_project)
    assert result["other"]["sessions"] == 1
    assert result["totals"]["sessions"] == 4

    config.backfill_progress = {"lenses": {"want": {"done": 1, "total": 9}}}
    config.save()
    assert overview(observe_project)["other"]["sessions"] == 0


def test_on_short_other_fell_short_in_a_way_no_topic_is(observe_project):
    """Most of the sessions in no topic there had no problem, and a row of
    their own: Other is the rest, and the three rows are every session."""
    live(observe_project)
    broke = topic(observe_project, "Said done, tool failed", lens="short")
    for answer in ("tool failed", "", "none", "gave the wrong year", "made it up"):
        fact(
            observe_project,
            broke if answer == "tool failed" else None,
            lens="short",
            lens_readings={"short": {"answer": answer, "label": answer}},
        )
    result = overview(observe_project, lens="short", measure_id="ended_badly")
    assert result["topics"][0]["sessions"] == 1
    assert result["no_problem"]["sessions"] == 2
    other = result["other"]
    assert other["sessions"] == 2 and other["share"] == pytest.approx(0.4)
    # Not told apart from those with no problem: said to be unknown.
    assert other["outcomes"] is None and other["measure"] is None


def test_on_feel_a_user_who_showed_no_feeling_is_not_other(observe_project):
    """In no topic there because there is nothing to sort: a row of their
    own. Other is who showed a feeling no topic holds, and the rows are every
    session, those the lens holds no row of too."""
    live(observe_project)
    angry = topic(observe_project, "Agent ignores feedback", lens="feel")
    many(observe_project, angry, 2, 1, lens="feel", feeling="frustrated")
    many(observe_project, None, 5, 3, lens="feel", feeling="neutral")
    fact(observe_project, None, lens="feel", feeling="")
    fact(observe_project, None, lens="feel", feeling="confused")
    # Read in another embedding model, so the lens holds no row of them.
    fact(observe_project, None, feeling="satisfied")
    fact(observe_project, None, feeling="neutral")
    result = overview(observe_project, lens="feel")
    assert result["no_feeling"] == {"sessions": 7, "share": pytest.approx(7 / 11)}
    other = result["other"]
    assert other["sessions"] == 2 and other["share"] == pytest.approx(2 / 11)
    felt = {"satisfied": 1, "neutral": 0, "confused": 1, "frustrated": 0}
    assert other["feelings"] == felt
    # Not told apart from those who showed none: said to be unknown.
    assert other["outcomes"] is None and other["measure"] is None
    listed = sum(row["sessions"] for row in result["topics"])
    assert listed + 7 + 2 == result["totals"]["sessions"] == 11
    assert overview(observe_project)["no_feeling"] is None


def test_a_hidden_topic_counts_under_the_lens_own_other_topic(observe_project):
    """Hide says "Its N sessions now show under Other": with an Other topic
    on the list, a hidden topic's sessions and the unsorted ones count in
    its row (outcomes and daily bars too), not in a figure nobody sees."""
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    catch_all = topic(observe_project, "Other")
    stopped = topic(observe_project, "Stopped halfway", status=TopicStatus.HIDDEN)
    many(observe_project, refunds, 4, 2)
    many(observe_project, catch_all, 3, 1)
    many(observe_project, stopped, 5, 0)
    fact(observe_project, None)

    result = overview(observe_project, compare="none")

    rows = {row["id"]: row for row in result["topics"]}
    other = rows[str(catch_all.id)]
    assert other["sessions"] == 9
    assert other["outcomes"]["unresolved"] == 7
    assert sum(point["value"] for point in other["sparkline"]) == 9
    assert rows[str(refunds.id)]["sessions"] == 4
    assert str(stopped.id) not in rows
    assert result["other"]["sessions"] == 0
    assert result["totals"]["sessions"] == 13
    # Its own page reads it the same way, count and daily bars.
    (own,) = analytics.topic_rows(
        observe_project,
        "want",
        window=WINDOW,
        compare="none",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_ids=[str(catch_all.id)],
    )
    assert own["sessions"] == 9
    assert sum(point["value"] for point in own["sparkline"]) == 9
    assert own["outcomes"]["unresolved"] == 7


def test_overview_narrows_to_the_filtered_units(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    kept = many(observe_project, refunds, 3, 3)
    many(observe_project, refunds, 5, 0)
    result = overview(observe_project, unit_ids={f.unit_id for f in kept})
    assert result["totals"]["sessions"] == 8
    assert result["totals"]["matched_sessions"] == 3
    assert result["topics"][0]["measure"]["value"] == pytest.approx(1.0)


@pytest.mark.parametrize("nothing", ["", "none", "None"])
def test_no_problem_share_on_short(observe_project, nothing):
    """Answered with nothing, or with the reader's own word for it."""
    live(observe_project)
    broke = topic(observe_project, "Said done, tool failed", lens="short")
    for answer in ("tool failed", nothing, nothing, nothing):
        fact(
            observe_project,
            broke if answer == "tool failed" else None,
            lens="short",
            lens_readings={"short": {"answer": answer, "label": answer}},
        )
    result = overview(observe_project, lens="short", measure_id="ended_badly")
    assert result["no_problem"] == {"sessions": 3, "share": pytest.approx(0.75)}
    assert result["measure"]["higher_is_better"] is False


def test_a_30_day_baseline_holding_one_week_is_no_growth(observe_project):
    """Previous 30 days set against a week, on a project whose data starts
    a week before the window: the baseline's counts are scaled by the days
    it holds, so the same volume reads as no change, not as Grew."""
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    many(observe_project, refunds, 42, 30)
    for day in range(8, 15):
        many(
            observe_project,
            refunds,
            6,
            4,
            started_at=NOW - timedelta(days=day, hours=1),
        )
    row = rows_by_id(observe_project, compare="prev30")[str(refunds.id)]
    assert "grew" not in row["chips"]
    assert "fewer" not in row["chips"]
    # The overview says how many of the 30 days hold data (7 days and an
    # hour: 8 days).
    result = overview(observe_project, compare="prev30")
    assert result["compare"]["days_with_data"] == 8
    # A full baseline says nothing more.
    full = overview(observe_project, compare="prev7")
    assert "days_with_data" not in full["compare"]


def test_a_silent_failure_on_short_is_read_against_every_session(observe_project):
    """Falls short's topics hold only sessions that fell short, so a topic
    users keep re-asking on with no errors logged is flagged against the
    rate over every session of the window, not the lens's own."""
    live(observe_project)
    quiet = topic(observe_project, "Repeated the same answer", lens="short")
    loud = topic(observe_project, "Said done, tool failed", lens="short")
    reading = {"short": {"answer": "broke", "label": "broke"}}
    many(
        observe_project,
        quiet,
        40,
        10,
        lens="short",
        lens_readings=reading,
        signals={"reasked": 1},
        metrics={"error_count": 0},
    )
    many(
        observe_project,
        loud,
        40,
        10,
        lens="short",
        lens_readings=reading,
        signals={"reasked": 1},
        metrics={"error_count": 1},
    )
    # The sessions that went fine: on the window, not in the lens.
    many(
        observe_project,
        None,
        320,
        320,
        lens_readings={"short": {"answer": "", "label": ""}},
        signals={"reasked": 0},
    )
    result = overview(
        observe_project, lens="short", measure_id="ended_badly", compare="none"
    )
    rows = {row["id"]: row for row in result["topics"]}
    assert "silent_failure" in rows[str(quiet.id)]["chips"]
    silent = rows[str(quiet.id)]["silent"]
    assert silent["signal"] == "reasked"
    assert silent["project_rate"] == pytest.approx(80 / 400)
    # Errors were logged on the other: no chip.
    assert rows[str(loud.id)]["silent"] is None
    # The lens's own rate (every topic re-asked) would have flagged none.
    lens_only = rows_by_id(
        observe_project, lens="short", measure_id="ended_badly", compare="none"
    )
    assert lens_only[str(quiet.id)]["silent"] is None


def test_readings_kept_with_the_word_none_count_as_no_problem(observe_project):
    live(observe_project)
    for answer in ("none", "None.", "'none'", "", "None of the steps were followed"):
        fact(
            observe_project,
            None,
            lens="short",
            lens_readings={"short": {"answer": answer, "label": ""}},
        )
    result = overview(observe_project, lens="short", measure_id="ended_badly")
    assert result["no_problem"] == {"sessions": 4, "share": pytest.approx(0.8)}


def test_an_unsorted_shortfall_is_not_shown_as_no_problem(observe_project):
    from tracer.services.topics.explore import moved

    config = live(observe_project)
    broke = topic(observe_project, "Said done, tool failed", lens="short")
    kept = [("tool failed", broke), ("", None), ("none", None), ("Agent hung up", None)]
    for answer, owner in kept:
        fact(
            observe_project,
            owner,
            lens="short",
            lens_readings={"short": {"answer": answer, "label": ""}},
        )
    rows = moved.gather_rows(
        observe_project, config, "short", WINDOW, None, "ended_badly"
    )
    found = {row["name"]: (row["n"], row["np"], row["is_other"]) for row in rows}
    assert found == {
        "Said done, tool failed": (1, False, False),
        moved.NO_PROBLEM: (2, True, False),
        moved.OTHER: (1, False, True),
    }
    assert len({row["key"] for row in rows}) == 3


def test_feelings_on_feel(observe_project):
    live(observe_project)
    calm = topic(observe_project, "Calm", lens="feel")
    for feeling in ("satisfied", "satisfied", "frustrated", ""):
        fact(observe_project, calm, lens="feel", feeling=feeling)
    result = overview(observe_project, lens="feel")
    assert result["feelings"] == {
        "satisfied": 2,
        "neutral": 0,
        "confused": 0,
        "frustrated": 1,
    }
    assert result["topics"][0]["feelings"]["satisfied"] == 2


def test_overview_sorts_by_position_when_topics_have_one(observe_project):
    live(observe_project)
    big = topic(observe_project, "Big", position=2)
    small = topic(observe_project, "Small", position=1)
    many(observe_project, big, 5, 5)
    many(observe_project, small, 1, 1)
    result = overview(observe_project, compare="none")
    assert [t["name"] for t in result["topics"]] == ["Small", "Big"]
    by_sessions = overview(observe_project, compare="none", sort="sessions")
    assert [t["name"] for t in by_sessions["topics"]] == ["Big", "Small"]


def sort_row(name, sessions, value, delta=None, position=None):
    return {
        "name": name,
        "sessions": sessions,
        "position": position,
        "measure": {"value": value, "delta": delta},
    }


@pytest.mark.parametrize(
    "sort,order",
    [
        (None, ["Billing", "Account access"]),
        ("sessions", ["Billing", "Account access"]),
        ("measure", ["Account access", "Billing"]),
        ("change", ["Account access", "Billing"]),
        ("name", ["Account access", "Billing"]),
        ("position", ["Billing", "Account access"]),
    ],
)
def test_the_catch_all_topic_sorts_last_in_every_order(sort, order):
    # Most sessions, lowest rate, biggest drop, first by name and position:
    # first in every order but for being the catch-all.
    rows = [
        sort_row(" other ", 99, 0.1, -0.5, position=0),
        sort_row("Billing", 10, 0.8, 0.1, position=1),
        sort_row("Account access", 6, 0.3, -0.2, position=2),
    ]
    ordered = analytics.sort_rows(rows, sort, hib=True)
    assert [r["name"] for r in ordered] == [*order, " other "]


def test_only_the_catch_all_topic_is_pinned():
    rows = [sort_row("Billing", 10, 0.8), sort_row("Other payments", 20, 0.5)]
    ordered = analytics.sort_rows(rows, "sessions", hib=True)
    assert [r["name"] for r in ordered] == ["Other payments", "Billing"]


# ── Units ───────────────────────────────────────────────────────────────────
def test_unit_label_for_sessions_voice_and_traces(observe_project):
    assert analytics.unit_label(observe_project) == {
        "one": "session",
        "many": "sessions",
    }
    config = TopicConfig.objects.create(project=observe_project, unit="traces")
    assert analytics.unit_label(observe_project, config) == {
        "one": "run",
        "many": "runs",
    }
    observe_project.source = "simulator"
    assert analytics.unit_label(observe_project, config) == {
        "one": "call",
        "many": "calls",
    }


# ── The bridge ──────────────────────────────────────────────────────────────
def test_bridge_overview_groups_the_report_units(observe_project, monkeypatch):
    from tracer.models.insights import InsightConfig, InsightRun

    config = InsightConfig.objects.create(
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        name="Usage",
        question="What do users want?",
        lens="usage",
        unit="sessions",
    )
    run = InsightRun.objects.create(
        config=config,
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        unit="sessions",
        status="completed",
        result={
            "categories": [
                {"id": "c1", "name": "Refunds", "level": 1},
                {"id": "c2", "name": "Other", "level": 1},
            ]
        },
    )
    facts = [
        {"unit_id": "u1", "outcome": "resolved", "topic_id": "c1"},
        {"unit_id": "u2", "outcome": "unresolved", "topic_id": "c1"},
        {"unit_id": "u3", "outcome": "resolved", "topic_id": "c2"},
    ]
    monkeypatch.setattr(
        store, "report_facts", lambda run, lens: [dict(f) for f in facts]
    )
    result = analytics.bridge_overview(
        observe_project, run, "want", WINDOW, "resolution_rate", None, None
    )
    assert result["source"] == "insights_report"
    assert result["sample"]["run_id"] == str(run.id)
    assert [t["name"] for t in result["topics"]] == ["Refunds"]
    assert result["topics"][0]["outcomes"]["unresolved"] == 1
    assert result["topics"][0]["measure"]["value"] == pytest.approx(0.5)
    assert result["other"]["sessions"] == 1
    assert result["compare"]["mode"] == "none"
    narrowed = analytics.bridge_overview(
        observe_project, run, "want", WINDOW, "resolution_rate", {"u1"}, None
    )
    assert narrowed["totals"]["matched_sessions"] == 1
    assert narrowed["topics"][0]["measure"]["value"] == pytest.approx(1.0)
    # A numeric attribute takes the project catalog's unit, not a rate's.
    monkeypatch.setattr(
        analytics.measures,
        "describe",
        lambda project, measure_id, lens="want": {
            "id": measure_id,
            "label": "Tokens",
            "unit": "score",
            "higher_is_better": True,
        },
    )
    tokens = analytics.bridge_overview(
        observe_project, run, "want", WINDOW, "attr:tokens", None, None
    )
    assert tokens["measure"]["unit"] == "score"
    assert tokens["measure"]["label"] == "Tokens"
