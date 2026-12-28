"""Topics settings V2 (E01 GET and E02 PUT /tracer/topics/config/).

GET says which unit Topics reads and its words, the lenses with whether each
is on, the map-only lens while the map is on, topics per lens, the nightly
refit and the credits (nothing billed without the billing module). PUT saves
the unit only while Topics is off, saves the reading settings, stores a
turned-off built-in lens as a dict, and refuses to turn every lens off.

ClickHouse is never read: the 30-day session count behind the default unit
is stubbed."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicStatus,
)
from tracer.services import instant_eval_rows as rows
from tracer.tests._topics import switch_on, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import config as config_views

pytestmark = pytest.mark.django_db

CONFIG = "/tracer/topics/config/"


class Counts:
    """The 30-day session count the default unit is read from."""

    def __init__(self, monkeypatch, sessions=40):
        self.sessions = sessions
        self.asked = []
        monkeypatch.setattr(rows, "count_population", self.count_population)

    def count_population(self, project_id, unit, filters, **kwargs):
        self.asked.append(unit)
        return rows.Population(self.sessions, False, None, None, filters)


def absent(monkeypatch, dotted: str) -> None:
    """Makes ``import dotted`` (and ``from parent import name``) fail."""
    parent, _, name = dotted.rpartition(".")
    monkeypatch.setitem(sys.modules, dotted, None)
    if parent in sys.modules and sys.modules[parent] is not None:
        monkeypatch.delattr(sys.modules[parent], name, raising=False)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    # No billing module: nothing is billed here.
    absent(monkeypatch, "ee.agenthub.topics.billing")
    # No map gate: the map-only lens stays hidden unless a test turns it on.
    absent(monkeypatch, "tracer.services.topics.map_gate")
    # The facts store's own counts are topics-2's to test.
    monkeypatch.setattr(
        config_views,
        "_coverage",
        lambda project: {
            "sessions_total": None,
            "sessions_sorted": None,
            "last_sorted_at": None,
            "sorting": None,
        },
    )
    cache.clear()
    return settings


@pytest.fixture
def counts(monkeypatch):
    return Counts(monkeypatch)


def get(client, project):
    return client.get(CONFIG, {"project_id": str(project.id)})


def put(client, project, **body):
    return client.put(CONFIG, {"project_id": str(project.id), **body}, format="json")


# ─── E01 ─────────────────────────────────────────────────────────────────────
def test_a_simulator_project_reads_calls(auth_client, observe_project, counts):
    observe_project.source = "simulator"
    observe_project.save(update_fields=["source"])

    result = get(auth_client, observe_project).json()["result"]

    assert result["unit"] == "traces"
    assert result["unit_label"] == {"one": "call", "many": "calls"}
    # A voice project never needs the session count.
    assert counts.asked == []


def test_a_project_without_sessions_reads_runs(auth_client, observe_project, counts):
    counts.sessions = 0

    result = get(auth_client, observe_project).json()["result"]

    assert result["unit"] == "traces"
    assert result["unit_label"] == {"one": "run", "many": "runs"}
    assert counts.asked == ["sessions"]
    # A GET writes nothing.
    assert not TopicConfig.objects.exists()


def test_a_project_with_sessions_reads_sessions(auth_client, observe_project, counts):
    result = get(auth_client, observe_project).json()["result"]

    assert result["unit"] == "sessions"
    assert result["unit_label"] == {"one": "session", "many": "sessions"}


def test_lenses_say_whether_they_are_on(auth_client, observe_project, counts):
    TopicConfig.objects.create(
        project=observe_project, lenses=["want", {"id": "short", "enabled": False}]
    )

    lenses = get(auth_client, observe_project).json()["result"]["lenses"]

    shown = [(lens["id"], lens["enabled"], lens["map_only"]) for lens in lenses]
    assert shown == [("want", True, False), ("short", False, False)]
    assert lenses[1]["builtin"] is True
    assert lenses[1]["name"] == "Where AI falls short"
    assert all(lens["sorting"] is None for lens in lenses)


def test_a_new_lens_says_how_far_its_sorting_got(auth_client, observe_project, counts):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=[
            "want",
            {"id": "plan", "name": "Plan", "question": "Which plan?", "mode": "auto"},
        ],
        backfill_progress={
            "lenses": {"plan": {"done": 41, "total": 100, "finished_at": None}}
        },
    )

    lenses = get(auth_client, observe_project).json()["result"]["lenses"]

    plan = next(lens for lens in lenses if lens["id"] == "plan")
    assert plan["sorting"] == {"done": 41, "total": 100, "pct": 0.41}
    assert plan["enabled"] is True


def test_a_stalled_first_sort_reads_as_a_failed_start(
    auth_client, observe_project, counts, monkeypatch
):
    """Backfilling 0/0 with no enable workflow left reads as a start that
    failed, so the setup page offers Turn on again. Reading writes nothing."""
    from datetime import timedelta

    from tracer.services.topics import enable_state

    started = datetime.now(UTC) - timedelta(hours=1)
    config = TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.BACKFILLING,
        backfill_progress={"done": 0, "total": 0, "started_at": started.isoformat()},
    )
    monkeypatch.setattr(enable_state, "_describe_gone", lambda project_id: True)
    cache.clear()

    result = get(auth_client, observe_project).json()["result"]

    assert (
        result["enabled"],
        result["status"],
        result["paused_reason"],
        result["backfill"],
    ) == (False, "off", "start_failed", None)
    config.refresh_from_db()
    assert config.status == TopicConfigStatus.BACKFILLING

    # While its workflow still runs it reads as sorting.
    monkeypatch.setattr(enable_state, "_describe_gone", lambda project_id: False)
    cache.clear()
    result = get(auth_client, observe_project).json()["result"]
    assert result["status"] == "backfilling"
    assert result["backfill"]["done"] == 0


def test_the_map_only_lens_shows_only_while_the_map_is_on(
    auth_client, observe_project, counts, monkeypatch
):
    first = get(auth_client, observe_project).json()["result"]["lenses"]
    assert "did" not in [lens["id"] for lens in first]

    gate = type(sys)("tracer.services.topics.map_gate")
    gate.map_enabled = lambda organization, user=None: True
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_gate", gate)

    lenses = get(auth_client, observe_project).json()["result"]["lenses"]

    did = lenses[-1]
    assert did["id"] == "did"
    assert did["map_only"] is True
    assert did["name"] == "What the AI did"


def test_credits_without_billing_are_not_billed(auth_client, observe_project, counts):
    result = get(auth_client, observe_project).json()["result"]

    assert result["credits"] == {
        "per_1k_sessions": None,
        "month_to_date": 0,
        "week_estimate": None,
        "cap": None,
        "used": 0,
        "paused": False,
        "billed": False,
    }
    assert result["coverage"]["sorting"] is None


def test_topics_per_lens_counts_open_top_level_topics(
    auth_client, observe_project, counts
):
    parent = Topic.objects.create(project=observe_project, lens="want", name="Orders")
    Topic.objects.create(
        project=observe_project, lens="want", name="Tracking", parent=parent
    )
    Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Refunds",
        status=TopicStatus.CANDIDATE,
    )
    Topic.objects.create(
        project=observe_project, lens="want", name="Gone", status=TopicStatus.HIDDEN
    )
    Topic.objects.create(project=observe_project, lens="short", name="Refused")

    result = get(auth_client, observe_project).json()["result"]

    assert result["topics_per_lens"] == {"want": 2, "short": 1}


def test_the_next_refit_is_the_next_0210_utc():
    assert config_views.next_refit_at(
        datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    ) == datetime(2026, 12, 9, 2, 10, tzinfo=UTC)
    assert config_views.next_refit_at(
        datetime(2026, 12, 9, 2, 10, tzinfo=UTC)
    ) == datetime(2026, 12, 10, 2, 10, tzinfo=UTC)


def test_get_reports_the_pipeline(auth_client, observe_project, counts):
    result = get(auth_client, observe_project).json()["result"]

    assert set(result["pipeline"]) == {"last_refit_at", "next_refit_at", "embed_model"}
    assert result["pipeline"]["last_refit_at"] is None
    assert result["backfill"] is None
    assert result["paused_reason"] == ""
    assert result["reading_model"] == "fast"
    assert result["reading_mode"] == "basic"
    assert result["environment"] == ""


# ─── E02 ─────────────────────────────────────────────────────────────────────
def test_the_unit_is_locked_while_topics_runs(auth_client, observe_project, counts):
    TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.LIVE
    )

    refused = put(auth_client, observe_project, unit="traces")

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["code"] == "topics_unit_locked"


def test_the_unit_changes_while_topics_is_off(auth_client, observe_project, counts):
    saved = put(auth_client, observe_project, unit="traces")

    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert saved.json()["result"]["unit"] == "traces"
    assert TopicConfig.objects.get(project=observe_project).unit == "traces"


def test_a_voice_project_cannot_read_sessions(auth_client, observe_project, counts):
    observe_project.source = "simulator"
    observe_project.save(update_fields=["source"])

    refused = put(auth_client, observe_project, unit="sessions")

    assert refused.status_code == status.HTTP_400_BAD_REQUEST


def test_reading_settings_are_saved(auth_client, observe_project, counts):
    saved = put(
        auth_client,
        observe_project,
        environment="production",
        reading_model="thorough",
        credit_cap=250.0,
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    config = TopicConfig.objects.get(project=observe_project)
    assert config.environment == "production"
    assert config.reading_model == "thorough"
    assert config.credit_cap == 250.0
    assert saved.json()["result"]["credits"]["cap"] == 250.0


def test_what_the_agent_does_is_saved_and_outlives_every_sort(
    auth_client, observe_project, counts, monkeypatch
):
    """The project's word on its agent stays through a start that fails, one
    that can't be asked for and one that ends, and reads back as it was."""
    from tfc.temporal.topics import enable
    from tracer.views.topics import enable as enable_views

    said = "Answers questions about parcels."
    assert get(auth_client, observe_project).json()["result"]["agent_description"] == ""
    saved = put(auth_client, observe_project, agent_description=f"  {said} ")
    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert saved.json()["result"]["agent_description"] == said

    def kept() -> str:
        return TopicConfig.objects.get(project=observe_project).agent_description

    def turn_on():
        body = {"project_id": str(observe_project.id), "confirm": True}
        return auth_client.post("/tracer/topics/setup/enable/", body, format="json")

    def refused(*args):
        raise RuntimeError("no worker")

    monkeypatch.setattr(enable_views, "_start_enable", refused)
    assert turn_on().status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert kept() == said
    monkeypatch.setattr(enable_views, "_start_enable", lambda *args: "started")
    assert turn_on().status_code == status.HTTP_200_OK
    assert kept() == said
    step = {"project_id": str(observe_project.id), "lens": None}
    enable.run_progress({**step, "done": 5, "total": 10, "whole": True})
    enable.run_fail({**step, "reason": ""})
    config = TopicConfig.objects.get(project=observe_project)
    assert config.agent_description == said
    assert "done" not in config.backfill_progress

    # Another setting leaves it; an empty one takes it back.
    put(auth_client, observe_project, readiness_s=300)
    assert kept() == said
    cleared = put(auth_client, observe_project, agent_description="")
    assert cleared.json()["result"]["agent_description"] == ""
    assert put(
        auth_client, observe_project, agent_description="x" * 501
    ).status_code == (status.HTTP_400_BAD_REQUEST)


def test_a_turned_off_builtin_lens_is_stored_as_a_dict(
    auth_client, observe_project, counts
):
    saved = put(
        auth_client,
        observe_project,
        lenses=[{"id": "want"}, {"id": "short", "enabled": False}, {"id": "feel"}],
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    config = TopicConfig.objects.get(project=observe_project)
    assert config.lenses == ["want", {"id": "short", "enabled": False}, "feel"]
    shown = {lens["id"]: lens["enabled"] for lens in saved.json()["result"]["lenses"]}
    assert shown == {"want": True, "short": False, "feel": True}


def test_every_lens_off_is_refused(auth_client, observe_project, counts):
    refused = put(
        auth_client,
        observe_project,
        lenses=[{"id": "want", "enabled": False}, {"id": "feel", "enabled": False}],
    )

    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert not TopicConfig.objects.exists()


def test_the_map_only_lens_sent_back_is_not_stored(
    auth_client, observe_project, counts
):
    saved = put(auth_client, observe_project, lenses=[{"id": "want"}, {"id": "did"}])

    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert TopicConfig.objects.get(project=observe_project).lenses == ["want"]


def test_a_custom_lens_keeps_where_it_came_from(auth_client, observe_project, counts):
    origin = {"kind": "ask", "task_id": "t1", "config_id": None}
    TopicConfig.objects.create(
        project=observe_project,
        lenses=[
            "want",
            {
                "id": "plan",
                "name": "Plan",
                "question": "Which plan?",
                "mode": "auto",
                "labels": [],
                "from": origin,
            },
        ],
    )

    saved = put(
        auth_client,
        observe_project,
        lenses=[
            {"id": "want"},
            {"id": "plan", "name": "Plan", "question": "Which plan?", "enabled": False},
        ],
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    stored = TopicConfig.objects.get(project=observe_project).lenses[1]
    assert stored["from"] == origin
    assert stored["enabled"] is False


PLAN = {"id": "plan", "name": "Plan", "question": "Which plan?", "mode": "auto"}


def test_a_grouping_switched_off_is_not_sorting(auth_client, observe_project, counts):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want", {**PLAN, "enabled": False}],
        backfill_progress={
            "lenses": {"plan": {"done": 41, "total": 100, "finished_at": None}}
        },
    )

    lenses = get(auth_client, observe_project).json()["result"]["lenses"]

    plan = next(lens for lens in lenses if lens["id"] == "plan")
    assert plan["enabled"] is False
    assert plan["sorting"] is None


def test_a_grouping_switched_back_on_sorts_again_from_where_it_stopped(
    auth_client, observe_project, counts, monkeypatch
):
    from tracer.views.topics import lenses as lens_views

    started = []

    def start(project_id, organization_id, lens_id, restart=False):
        started.append((lens_id, restart))

    monkeypatch.setattr(lens_views, "_start_lens_backfill", start)
    begun = "2026-12-20T10:00:00+00:00"
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want", {**PLAN, "enabled": False}],
        backfill_progress={
            "lenses": {
                "plan": {
                    "done": 400,
                    "total": 900,
                    "started_at": begun,
                    "finished_at": None,
                }
            }
        },
    )

    saved = put(
        auth_client, observe_project, lenses=[{"id": "want"}, {**PLAN, "enabled": True}]
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    # A sort still running pages a window that no longer holds: it ends,
    # and the new one starts from the top.
    assert started == [("plan", True)]
    config = TopicConfig.objects.get(project=observe_project)
    # What is left is counted again, over the 30 days up to the switch-on.
    entry = config.backfill_progress["lenses"]["plan"]
    assert {k: v for k, v in entry.items() if k != "started_at"} == {
        "done": 0,
        "total": None,
        "finished_at": None,
    }
    resumed_at = datetime.fromisoformat(entry["started_at"])
    assert resumed_at > datetime.fromisoformat(begun)
    plan = next(x for x in saved.json()["result"]["lenses"] if x["id"] == "plan")
    assert plan["sorting"] == {"done": 0, "total": None, "pct": None}


def test_a_grouping_switched_back_on_sorts_what_was_read_while_it_was_off(
    auth_client, observe_project, counts, monkeypatch
):
    """The live sort leaves a switched-off grouping out, so the units read
    while it was off lack its reading: the resumed sort's 30 days end at the
    switch-on, so they are in it, with the ones before its first start."""
    from tfc.temporal.topics import enable
    from tracer.services.topics import store
    from tracer.views.topics import lenses as lens_views

    monkeypatch.setattr(lens_views, "_start_lens_backfill", lambda *a, **k: "ok")
    monkeypatch.setattr(enable, "_unit", lambda config, project: "sessions")
    now = timezone.now()
    begun = now - timedelta(days=3)
    for unit_id, days in [("before", 4), ("while-off", 1)]:
        store.upsert_fact(
            observe_project,
            "sessions",
            unit_id,
            started_at=now - timedelta(days=days),
            lens_readings={"want": {"answer": "x"}},
        )
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want", {**PLAN, "enabled": False}],
        backfill_progress={
            "lenses": {
                "plan": {
                    "done": 1,
                    "total": 2,
                    "started_at": begun.isoformat(),
                    "finished_at": None,
                }
            }
        },
    )

    saved = put(
        auth_client, observe_project, lenses=[{"id": "want"}, {**PLAN, "enabled": True}]
    )
    page = enable.run_backfill_ids(
        {"project_id": str(observe_project.id), "window": "recent", "lens": "plan"}
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert sorted(page["unit_ids"]) == ["before", "while-off"]
    assert page["total"] == 2


def test_a_grouping_whose_sort_cannot_start_again_is_switched_off_again(
    auth_client, observe_project, counts, monkeypatch
):
    """As a new grouping that could not start is taken back: the grouping is
    off again with its progress as it was, so it does not read as sorting
    with nothing running, and the save says so."""
    from tracer.views.topics import lenses as lens_views

    def down(*args, **kwargs):
        raise RuntimeError("temporal is down")

    monkeypatch.setattr(lens_views, "_start_lens_backfill", down)
    before = {
        "done": 400,
        "total": 900,
        "started_at": "2026-12-20T10:00:00+00:00",
        "finished_at": None,
    }
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want", {**PLAN, "enabled": False}],
        backfill_progress={"lenses": {"plan": dict(before)}},
    )

    saved = put(
        auth_client,
        observe_project,
        environment="production",
        lenses=[{"id": "want"}, {**PLAN, "enabled": True}],
    )

    assert saved.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, saved.content
    assert config_views.SORT_NOT_RESUMED in saved.content.decode()
    config = TopicConfig.objects.get(project=observe_project)
    plan = next(x for x in config.lenses if isinstance(x, dict))
    assert plan["enabled"] is False
    assert config.backfill_progress["lenses"]["plan"] == before
    # The rest of the save stands, as the message says.
    assert config.environment == "production"
    lenses = get(auth_client, observe_project).json()["result"]["lenses"]
    shown = next(lens for lens in lenses if lens["id"] == "plan")
    assert shown["enabled"] is False
    assert shown["sorting"] is None


def test_a_grouping_whose_sort_finished_is_not_sorted_again(
    auth_client, observe_project, counts, monkeypatch
):
    from tracer.views.topics import lenses as lens_views

    started = []
    monkeypatch.setattr(
        lens_views,
        "_start_lens_backfill",
        lambda project_id, organization_id, lens_id: started.append(lens_id),
    )
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want", {**PLAN, "enabled": False}],
        backfill_progress={
            "lenses": {"plan": {"done": 9, "total": 9, "finished_at": "2026-12-20"}}
        },
    )

    saved = put(
        auth_client, observe_project, lenses=[{"id": "want"}, {**PLAN, "enabled": True}]
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert started == []


def test_a_viewer_cannot_save(organization, workspace, observe_project, counts):
    client = viewer(organization, workspace)
    response = put(client, observe_project, reading_model="fast")
    assert response.status_code == status.HTTP_403_FORBIDDEN
