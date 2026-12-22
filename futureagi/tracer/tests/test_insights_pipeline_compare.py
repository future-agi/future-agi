"""A report that compares two groups, run through the built-in engine's
stages on a real database (the harness of ``test_insights_pipeline``): each
unit keeps the group it was sampled into through the read, and the finished
report says what differs between the groups (``result["contrast"]``). Only
the edges are faked: the unit text, the embeddings and the model's replies,
the contrast stage's own one included."""

from datetime import UTC, datetime

import pytest

pytest.importorskip("ee.agenthub.insights")

from ee.agenthub.insights import contrast, pipeline  # noqa: E402
from ee.agenthub.insights.llm import InsightModelError  # noqa: E402
from tracer.models.insights import InsightUnit  # noqa: E402
from tracer.tests.test_insights_pipeline import (  # noqa: E402
    WINDOW,
    ids,
)
from tracer.tests.test_insights_pipeline import (  # noqa: E402
    insight_enabled as insight_enabled,
)
from tracer.tests.test_insights_pipeline import loaded as loaded  # noqa: E402
from tracer.tests.test_insights_pipeline import model as model  # noqa: E402
from tracer.tests.test_insights_pipeline import report as report  # noqa: E402

SPLIT = {
    "a": {"label": "Prompt v2.4"},
    "b": {"label": "earlier versions"},
    "split": {"lane": "prompt", "value": "00000000-0000-4000-8000-0000000000a4"},
}


def run_compare(config, user, population, compare):
    """Create a run comparing ``compare``'s groups and drive it through every
    stage, as InsightReportWorkflow does."""
    run = pipeline.create_run(
        config=config,
        scope={"window": WINDOW, "preset": "Custom", "compare": compare},
        population=population,
        sample_size=len(population),
        user=user,
    )
    ready = pipeline.prepare(str(run.id))
    groups = {
        u.unit_id: (u.metrics or {}).get("group")
        for u in InsightUnit.objects.filter(run=run)
    }
    pipeline.extract_batch(str(run.id), ready)
    retry = pipeline.retry_failed(str(run.id))
    if retry:
        pipeline.extract_batch(str(run.id), retry)
    pipeline.organise(str(run.id))
    pipeline.finish(str(run.id))
    run.refresh_from_db()
    return run, groups


def analysed(run):
    return list(InsightUnit.objects.filter(run=run, status="done", included=True))


@pytest.mark.django_db(transaction=True)
def test_a_split_report_keeps_each_units_group_and_says_what_differs(
    report, user, model, loaded, monkeypatch
):
    asked = []

    def unavailable(system, user_text, **kwargs):
        asked.append(user_text)
        raise InsightModelError("The analysis model is unavailable right now.")

    monkeypatch.setattr(contrast, "chat_json", unavailable)
    unit_ids = ids(order=6, refund=6)
    group_of = {u: ("a" if u.startswith("order") else "b") for u in unit_ids}
    run, groups = run_compare(
        report,
        user,
        [{"id": u, "group": group_of[u]} for u in unit_ids],
        SPLIT,
    )
    # The read's own metrics replace the unit's, and its group stays.
    assert groups == group_of
    units = analysed(run)
    assert all(u.metrics.get("turns") == 3 for u in units)
    assert run.status == "completed"

    found = run.result["contrast"]
    counts = {
        name: sum(1 for u in units if u.metrics.get("group") == name)
        for name in ("a", "b")
    }
    assert found["groups"] == {
        "a": {"label": "Prompt v2.4", "n": counts["a"]},
        "b": {"label": "earlier versions", "n": counts["b"]},
    }
    assert found["split"] == SPLIT["split"]
    # Every order conversation ran v2.4 and every refund one an earlier
    # version, so their categories' shares differ the most there can be.
    assert found["differences"]
    assert {d["kind"] for d in found["differences"]} == {"share"}
    tops = [row for row in found["rows"] if not row["parent_id"]]
    assert tops
    assert all(abs(row["delta"]) == 1.0 for row in tops)
    # One call to the model; without it, the numbers say each difference.
    assert len(asked) == 1
    assert found["status"] == contrast.MEASURED
    assert [s["difference_id"] for s in found["statements"]] == [
        d["id"] for d in found["differences"]
    ]


@pytest.mark.django_db(transaction=True)
def test_a_report_compared_by_days_puts_each_unit_in_the_group_of_its_start(
    report, user, model, loaded, monkeypatch
):
    monkeypatch.setattr(contrast, "chat_json", lambda *a, **k: {"statements": []})
    change = datetime(2026, 10, 4, tzinfo=UTC)
    by_days = {
        "a": {"label": "After the change", "window": [change.isoformat(), WINDOW[1]]},
        "b": {"label": "Before the change", "window": [WINDOW[0], change.isoformat()]},
    }
    unit_ids = ids(order=5, refund=5)
    run, groups = run_compare(report, user, [{"id": u} for u in unit_ids], by_days)
    # No unit was sampled into a group: the days place them.
    assert set(groups.values()) == {None}
    units = analysed(run)
    after = sum(1 for u in units if u.time >= change)
    assert 0 < after < len(units)
    found = run.result["contrast"]
    assert found["groups"]["a"] == {"label": "After the change", "n": after}
    assert found["groups"]["b"] == {
        "label": "Before the change",
        "n": len(units) - after,
    }
    assert "split" not in found
