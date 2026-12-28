"""The nightly Topics refit: ``TopicRefitWorkflow`` on Temporal's test server
with stub activities, and the plan, lens, finish and nightly steps run as
plain functions against the database.

The plan skips an organization whose licence refuses Topics, retries an
entitlement service that can't answer, and never fails for a model-gate
denial (new topics are then named from their words). Each later step checks
the gates again."""

from __future__ import annotations

import os
import sys
import time
import types
import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.topics import refit as night
from tracer.models.topics import (
    TopicConfig,
    TopicConfigStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import store
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

QUEUE = "topics-refit-test"


# ─── The workflow, with stub activities ──────────────────────────────────────
class Steps:
    def __init__(self, plan, fails=None):
        self.plan = plan
        self.fails = fails
        self.calls = []

    @activity.defn(name="topics_refit_plan")
    async def plan_step(self, input: dict) -> dict:
        self.calls.append(("plan", None))
        return self.plan

    @activity.defn(name="topics_refit_lens")
    async def refit_step(self, input: dict) -> dict:
        self.calls.append(("refit", input["lens"]))
        if input["lens"] == self.fails:
            raise ApplicationError("it broke", non_retryable=True)
        return {"version": 4, "drifted": True, "topics": 6}

    @activity.defn(name="topics_emerging_lens")
    async def emerging_step(self, input: dict) -> dict:
        self.calls.append(("emerging", input["lens"]))
        return {"items": 2}

    @activity.defn(name="topics_refit_end")
    async def end_step(self, input: dict) -> dict:
        assert input == {"project_id": "p1"}
        self.calls.append(("end", None))
        return {"topics": 1}

    @activity.defn(name="topics_refit_finish")
    async def finish_step(self, input: dict) -> dict:
        self.calls.append(("finish", tuple(input["layout_lenses"])))
        return {"layouts": list(input["layout_lenses"])}


async def _run(steps):
    options = {}
    if os.environ.get("TEMPORAL_TEST_SERVER"):
        options["test_server_existing_path"] = os.environ["TEMPORAL_TEST_SERVER"]
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[night.TopicRefitWorkflow],
            activities=[
                steps.plan_step,
                steps.refit_step,
                steps.emerging_step,
                steps.end_step,
                steps.finish_step,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            return await env.client.execute_workflow(
                night.TopicRefitWorkflow.run,
                {"project_id": "p1", "organization_id": "o1"},
                id=f"topics-refit-test-{uuid.uuid4()}",
                task_queue=QUEUE,
            )


@pytest.mark.asyncio
async def test_the_night_refits_then_finds_new_topics_per_lens_then_finishes():
    steps = Steps(
        {
            "lenses": ["want", "short", "did"],
            "emerging_lenses": ["want", "short"],
            "layout_lenses": ["want", "short", "did"],
            "model_allowed": True,
        }
    )

    result = await _run(steps)

    assert steps.calls == [
        ("plan", None),
        ("refit", "want"),
        ("emerging", "want"),
        ("refit", "short"),
        ("emerging", "short"),
        ("refit", "did"),
        # The night's topics appear before the maps are laid out with them.
        ("end", None),
        ("finish", ("want", "short", "did")),
    ]
    assert result["want"] == {"version": 4, "drifted": True, "topics": 6, "items": 2}
    assert result["did"]["items"] == 0


@pytest.mark.asyncio
async def test_a_night_that_breaks_off_still_ends():
    """What it found until then appears, and the pages are not held until the
    mark lapses."""
    from temporalio.client import WorkflowFailureError

    steps = Steps({"lenses": ["want", "short"], "layout_lenses": []}, fails="short")
    with pytest.raises(WorkflowFailureError):
        await _run(steps)
    assert steps.calls == [
        ("plan", None),
        ("refit", "want"),
        ("refit", "short"),
        ("end", None),
    ]


@pytest.mark.asyncio
async def test_a_skipped_plan_runs_no_lens():
    steps = Steps({"skip": "license"})
    assert await _run(steps) == {}
    assert steps.calls == [("plan", None)]


@pytest.mark.asyncio
async def test_finish_waits_out_a_busy_database(monkeypatch):
    """Finish is one write and the layouts' start, yet on a busy stack it
    waited past two minutes on every attempt and the refit failed. It now
    has minutes, with backoff, and heartbeats so a lost worker still shows."""
    from datetime import timedelta

    calls = []

    async def execute(name, arg, **kwargs):
        calls.append((name, kwargs))
        if name == "topics_refit_plan":
            return {"lenses": [], "layout_lenses": ["want"]}
        return {}

    monkeypatch.setattr(night.workflow, "execute_activity", execute)

    await night.TopicRefitWorkflow().run({"project_id": "p", "organization_id": "o"})

    finish = dict(calls)["topics_refit_finish"]
    assert finish["start_to_close_timeout"] >= timedelta(minutes=10)
    assert finish["heartbeat_timeout"] == night.HEARTBEAT_TIMEOUT
    assert finish["retry_policy"].maximum_attempts >= 5
    assert finish["retry_policy"].initial_interval >= timedelta(seconds=5)


# ─── The steps, against the database ─────────────────────────────────────────
@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


def _lenses():
    return [
        {"id": "want", "name": "What users want", "builtin": True},
        {
            "id": "short",
            "name": "Where AI falls short",
            "builtin": True,
            "enabled": False,
        },
        {"id": "feel", "name": "How users feel", "builtin": True},
    ]


@pytest.mark.django_db
def test_the_plan_lists_enabled_lenses(observe_project, topics_on, monkeypatch):
    live(observe_project, lenses=_lenses())
    monkeypatch.setattr(night, "_map_on", lambda organization: False)

    plan = night.plan(str(observe_project.id), str(observe_project.organization_id))

    assert plan == {
        "lenses": ["want", "feel"],
        "emerging_lenses": ["want", "feel"],
        "layout_lenses": [],
        "model_allowed": True,
    }


@pytest.fixture
def a_night(observe_project, topics_on, monkeypatch):
    """The steps of a night on a live project whose own work is replaced: a
    refit adds the topic ``found``, out of sight, and notes for how long the
    pages were held then. ``hands_over`` are the hand-overs it would find."""
    from tracer.services.topics import night as held

    live(observe_project, lenses=_lenses())
    ran = types.SimpleNamespace(held=held, holds=[], found=[], hands_over=[])

    def refit(project_id, lens):
        ran.holds.append(held.holds(project_id))
        ran.found.append(
            topic(
                observe_project,
                f"Found in {lens}",
                status="hidden",
                origin_ref=dict(held.OUT_OF_SIGHT),
            )
        )
        return {"version": 1, "drifted": False, "topics": 1}

    def handoffs_of(project_id, lenses):
        if isinstance(ran.hands_over, Exception):
            raise ran.hands_over
        return ran.hands_over

    modules = {
        "refit": types.SimpleNamespace(refit=refit, handoffs_of=handoffs_of),
        "grow": types.SimpleNamespace(grow=lambda *asked, **options: 0),
        "emerging": types.SimpleNamespace(find_emerging=lambda *asked, **options: []),
    }
    monkeypatch.setattr(night, "_ee", modules.__getitem__)
    monkeypatch.setattr(night, "_map_on", lambda organization: False)
    return ran


def _statuses(ran) -> list[str]:
    for made in ran.found:
        made.refresh_from_db()
    return [made.status for made in ran.found]


@pytest.mark.django_db(transaction=True)
def test_a_night_holds_the_pages_from_its_first_step_that_runs(
    observe_project, a_night
):
    """Not while it waits for its turn: sixty nights on ten workers held the
    pages of all sixty from the start."""
    held, pid = a_night.held, str(observe_project.id)
    assert "skip" not in night.plan(pid, str(observe_project.organization_id))
    assert held.mark_of(pid) is None and not held.holds(pid)

    night.run_refit_lens(pid, "want")
    mark = held.mark_of(pid)
    assert 0 < a_night.holds[0] <= held.LASTS_S <= 45 * 60
    # And on to the next step, which goes on with the same night.
    assert held.holds(pid)
    night.run_emerging_lens(pid, "want")
    night.run_refit_lens(pid, "feel")
    assert held.mark_of(pid) == mark and _statuses(a_night) == ["hidden"] * 2

    assert night.end_night(pid) == {"topics": 2}
    assert _statuses(a_night) == ["active"] * 2
    assert held.mark_of(pid) is None and not held.holds(pid)


@pytest.mark.django_db(transaction=True)
def test_a_step_that_waited_long_for_its_turn_begins_the_night_anew(
    observe_project, a_night
):
    """Nobody said meanwhile that the night was under way, so its pages were
    let go. What it had found is seen then, not hours later."""
    held, pid = a_night.held, str(observe_project.id)
    night.run_refit_lens(pid, "want")
    first = held.mark_of(pid)
    cache.delete(held._sign_key(pid))
    assert not held.holds(pid) and held.left_behind([pid]) == [pid]

    night.run_refit_lens(pid, "feel")
    assert _statuses(a_night) == ["active", "hidden"]
    assert a_night.holds[1] > 0 and held.mark_of(pid)["began"] > first["began"]
    assert night.end_night(pid) == {"topics": 1}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("which", ["a lens's", "the last"])
def test_a_step_that_hangs_says_no_longer_that_the_night_goes_on(
    observe_project, a_night, monkeypatch, which
):
    """Its workflow was ended from outside: with somebody saying that the night
    is under way, nobody else ended it."""
    held, pid = a_night.held, str(observe_project.id)
    monkeypatch.setattr(held, "RENEW_S", 0.02)
    monkeypatch.setattr(night, "LENS_TIMEOUT", timedelta(seconds=0.5))
    monkeypatch.setattr(night, "END_TIMEOUT", timedelta(seconds=0.5))
    said, say = [], held._say_going_on

    def saying(*args):
        said.append(time.monotonic())
        say(*args)

    monkeypatch.setattr(held, "_say_going_on", saying)

    def hangs(*args, **kwargs):
        time.sleep(1)
        said_until = len(said)
        assert said_until > 5
        time.sleep(0.5)
        assert len(said) == said_until

    if which == "the last":
        night.run_refit_lens(pid, "want")
        said.clear()
        monkeypatch.setattr(held, "settle", hangs)
        night.end_night(pid)
    else:
        with night._step_of_the_night(pid):
            hangs()


@pytest.mark.django_db(transaction=True)
def test_the_sessions_that_wait_are_moved_before_their_hours_are_counted(
    observe_project, a_night, monkeypatch
):
    from tracer.services.topics import hour_counts

    held, pid = a_night.held, str(observe_project.id)
    orders = topic(observe_project, "Orders")
    fact = store.upsert_fact(observe_project, "sessions", "s1")
    night.run_refit_lens(pid, "want")
    place, waits_at = held.place(observe_project, "want", orders.pk)
    store.assign(
        observe_project,
        "want",
        fact,
        place,
        sub_topic_id=waits_at,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    counted = []

    def roll_up(project_id, *, seconds):
        counted.append(store.assignments(observe_project, "want").get().topic_id)
        # The pages say that the next ones are on their way.
        assert held.standing(pid).ending and _statuses(a_night) == ["active"]
        return {"hours": 1, "left": None}

    monkeypatch.setattr(hour_counts, "roll_up", roll_up)
    assert night.end_night(pid) == {"topics": 1}
    assert counted == [orders.pk]
    # It may take longer than the counting alone.
    assert night.END_TIMEOUT.total_seconds() >= 3 * night.COUNT_HOURS_S


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("left", ["under way", "ended by the sweep"])
def test_a_hand_over_is_marked_at_the_end_of_any_night(observe_project, a_night, left):
    """It was kept with the mark of the night, and lost with it."""
    pid = str(observe_project.id)
    human = topic(observe_project, "Talk to a human")
    a_night.hands_over = [str(human.pk)]
    night.run_refit_lens(pid, "want")
    if left != "under way":
        a_night.held.end(pid)
    night.end_night(pid)
    human.refresh_from_db()
    assert human.expected_handoff


@pytest.mark.django_db(transaction=True)
def test_a_night_ends_though_its_hand_overs_cannot_be_read(observe_project, a_night):
    pid = str(observe_project.id)
    a_night.hands_over = OSError("no database")
    night.run_refit_lens(pid, "want")
    assert night.end_night(pid) == {"topics": 1}
    assert _statuses(a_night) == ["active"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("answers", [["busy", "writers", None], ["time"], [OSError()]])
def test_the_hours_a_night_changed_are_counted_before_its_topics_appear(
    observe_project, monkeypatch, answers
):
    """The pages are built again once they do, all of them, and read those
    hours from their sessions until then."""
    from tracer.services.topics import hour_counts
    from tracer.services.topics import night as held

    live(observe_project)
    pid = str(observe_project.id)
    counted = []

    def roll_up(project_id, *, seconds):
        assert project_id == pid and 0 < seconds <= night.COUNT_HOURS_S
        assert held.mark_of(pid) and held.left_behind([pid]) == []
        assert found.status == "hidden"
        counted.append(seconds)
        answer = answers[len(counted) - 1]
        if isinstance(answer, OSError):
            raise answer
        return {"hours": 1, "left": answer}

    monkeypatch.setattr(hour_counts, "roll_up", roll_up)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    held.begin(pid)
    found = topic(
        observe_project, "Found", status="hidden", origin_ref=dict(held.OUT_OF_SIGHT)
    )

    assert night.end_night(pid) == {"topics": 1}
    assert len(counted) == len(answers)
    # Tried again, there is nothing to wait for.
    assert night.end_night(pid) == {"topics": 0}
    assert len(counted) == len(answers)


@pytest.mark.django_db
def test_with_the_map_on_the_did_lens_is_refit_and_laid_out(
    observe_project, topics_on, monkeypatch
):
    live(observe_project, lenses=_lenses())
    monkeypatch.setattr(night, "_map_on", lambda organization: True)
    plan = night.plan(str(observe_project.id), str(observe_project.organization_id))
    assert plan["lenses"] == ["want", "feel", "did"]
    assert plan["emerging_lenses"] == ["want", "feel"]
    assert plan["layout_lenses"] == ["want", "feel", "did"]


@pytest.mark.django_db
def test_a_model_gate_denial_only_switches_naming(
    observe_project, topics_on, monkeypatch
):
    live(observe_project, lenses=_lenses())
    monkeypatch.setattr(night, "_map_on", lambda organization: False)
    monkeypatch.setattr(night, "_model_allowed", lambda organization_id: False)
    plan = night.plan(str(observe_project.id), str(observe_project.organization_id))
    assert plan["model_allowed"] is False
    assert plan["lenses"] == ["want", "feel"]


@pytest.mark.django_db
def test_a_denied_licence_skips_and_an_unreachable_service_retries(
    observe_project, topics_on, monkeypatch
):
    from tfc import ee_gating

    live(observe_project)
    org_id = str(observe_project.organization_id)

    def denied(feature, *, org_id=None, activity=False):
        raise ee_gating.FeatureUnavailable(feature)

    monkeypatch.setattr(ee_gating, "check_ee_feature", denied)
    assert night.plan(str(observe_project.id), org_id) == {"skip": "license"}
    # The lens step checks again and does nothing.
    assert night.run_refit_lens(str(observe_project.id), "want") == {
        "skipped": "license"
    }

    monkeypatch.setattr(ee_gating, "entitlements_unavailable", lambda exc: True)
    with pytest.raises(ApplicationError) as raised:
        night.plan(str(observe_project.id), org_id)
    assert raised.value.non_retryable is False


@pytest.mark.django_db
def test_topics_switched_off_or_not_live_skips(observe_project, topics_on):
    config = live(observe_project)
    org_id = str(observe_project.organization_id)
    TopicConfig.no_workspace_objects.filter(id=config.id).update(
        status=TopicConfigStatus.OFF
    )
    assert night.plan(str(observe_project.id), org_id) == {"skip": "not_live"}
    topics_on.TOPICS_TAB = False
    assert night.plan(str(observe_project.id), org_id) == {"skip": "off"}


@pytest.mark.django_db
def test_the_lens_steps_call_refit_and_emerging(
    observe_project, topics_on, monkeypatch
):
    live(observe_project)
    calls = []
    clock = []

    def refit(project_id, lens):
        clock.append(time.monotonic())
        calls.append(("refit", lens))
        return {"version": 2, "drifted": False, "topics": 3}

    def grow(project_id, lens, *, model_allowed=True, began=None):
        clock.insert(0, began)
        calls.append(("grow", lens, model_allowed))
        return 4

    fake_refit = types.SimpleNamespace(refit=refit)
    fake_emerging = types.SimpleNamespace(
        find_emerging=lambda project_id, lens, *, model_allowed=True: (
            calls.append(("emerging", lens, model_allowed)) or ["a", "b"]
        )
    )
    fake_grow = types.SimpleNamespace(grow=grow)
    modules = {"refit": fake_refit, "grow": fake_grow, "emerging": fake_emerging}
    monkeypatch.setattr(night, "_ee", modules.__getitem__)
    monkeypatch.setattr(night, "_model_allowed", lambda organization_id: False)

    pid = str(observe_project.id)
    assert night.run_refit_lens(pid, "want") == {
        "version": 2,
        "drifted": False,
        "topics": 3,
        "grown": 4,
    }
    assert night.run_emerging_lens(pid, "want") == {"items": 2}
    # The topics a lens lacks come before the suggestions on what is left.
    assert calls == [
        ("refit", "want"),
        ("grow", "want", False),
        ("emerging", "want", False),
    ]
    # Its time counts from before the refit: one activity runs both.
    began, refitted_at = clock
    assert began <= refitted_at


@pytest.fixture
def new_model_night(observe_project, topics_on, monkeypatch):
    """Two lenses of one topic each, sorted with model m1 on a night when m2
    is the model. ``changes`` is how many of the "want" lens's plans a
    person's topic is sorted into the lens during; ``plans``, how many the
    lens has had."""
    refit = pytest.importorskip("ee.agenthub.topics.refit")
    live(observe_project, embed_model="m1")
    night_of = types.SimpleNamespace(changes=0, plans=0)
    lenses = ("want", "short")
    centroids = {
        lens: [{"topic_id": topic(observe_project, "Refunds", lens=lens).pk}]
        for lens in lenses
    }

    def sort_in(lens):
        for row in centroids[lens]:
            row["vector"] = [1.0, 0.0]
        store.write_centroids(observe_project, lens, 1, centroids[lens], "m1")

    def embed_texts(texts, **_):
        return [[1.0, 0.0] for _ in texts], "m2"

    rebuilt = refit._rebuilt_vector

    def planning(project, lens, planned, *args, **options):
        if lens == "want" and str(planned.pk) == str(centroids[lens][0]["topic_id"]):
            night_of.plans += 1
            if night_of.plans <= night_of.changes:
                added = topic(project, f"Added {night_of.plans}", origin="user")
                centroids[lens].append({"topic_id": added.pk})
                sort_in(lens)
        return rebuilt(project, lens, planned, *args, **options)

    for lens in lenses:
        TopicTaxonomyVersion.objects.create(
            project=observe_project, lens=lens, version=1
        )
        sort_in(lens)
    monkeypatch.setattr(refit.embed, "embed_texts", embed_texts)
    monkeypatch.setattr(refit, "_rebuilt_vector", planning)
    return night_of


def _models(project, lens):
    _, rows = store.active_centroids(project, lens)
    return [row.embed_model for row in rows]


@pytest.mark.django_db
def test_a_lens_changed_while_it_was_planned_takes_the_new_model_the_same_night(
    observe_project, new_model_night
):
    """The project has one embedding model, and every lens refitted moves it:
    a lens left on the old one would place none of the units read since."""
    from ee.agenthub.topics import assign

    new_model_night.changes = 1
    pid = str(observe_project.id)

    want = night.run_refit_lens(pid, "want")
    night.run_refit_lens(pid, "short")

    assert want == {"version": 2, "drifted": True, "topics": 2, "grown": 0}
    assert new_model_night.plans == 2
    assert _models(observe_project, "want") == ["m2", "m2"]
    assert _models(observe_project, "short") == ["m2"]
    config = TopicConfig.objects.get(project=observe_project)
    assert config.embed_model == "m2"
    fact = store.upsert_fact(
        observe_project,
        "sessions",
        "s1",
        lens_readings={
            lens: {"label": "", "answer": "A late refund"} for lens in ("want", "short")
        },
        failure_present=True,
        embeddings={"want": [1.0, 0.0], "short": [1.0, 0.0]},
        embed_model=config.embed_model,
    )
    placed = assign.assign_fact(observe_project, fact, ["want", "short"])
    # A lens left on the old model would be passed over. The two topics of
    # "want" are as near as each other, so the unit is in neither.
    assert set(placed) == {"want", "short"} and placed["short"]


@pytest.mark.django_db
def test_a_lens_that_changes_every_time_is_left_to_the_next_night(
    observe_project, new_model_night
):
    new_model_night.changes = night.REFIT_TRIES + 1

    done = night.run_refit_lens(str(observe_project.id), "want")

    assert done["skipped"] == "changed"
    assert new_model_night.plans == night.REFIT_TRIES == 3
    assert set(_models(observe_project, "want")) == {"m1"}


@pytest.fixture
def new_model_night(observe_project, topics_on, monkeypatch):
    """Two lenses of one topic each, sorted with model m1 on a night when m2
    is the model. ``changes`` is how many of the "want" lens's plans a
    person's topic is sorted into the lens during; ``plans``, how many the
    lens has had."""
    refit = pytest.importorskip("ee.agenthub.topics.refit")
    live(observe_project, embed_model="m1")
    night_of = types.SimpleNamespace(changes=0, plans=0)
    lenses = ("want", "short")
    centroids = {
        lens: [{"topic_id": topic(observe_project, "Refunds", lens=lens).pk}]
        for lens in lenses
    }

    def sort_in(lens):
        for row in centroids[lens]:
            row["vector"] = [1.0, 0.0]
        store.write_centroids(observe_project, lens, 1, centroids[lens], "m1")

    def embed_texts(texts, **_):
        return [[1.0, 0.0] for _ in texts], "m2"

    rebuilt = refit._rebuilt_vector

    def planning(project, lens, planned, *args, **options):
        if lens == "want" and str(planned.pk) == str(centroids[lens][0]["topic_id"]):
            night_of.plans += 1
            if night_of.plans <= night_of.changes:
                added = topic(project, f"Added {night_of.plans}", origin="user")
                centroids[lens].append({"topic_id": added.pk})
                sort_in(lens)
        return rebuilt(project, lens, planned, *args, **options)

    for lens in lenses:
        TopicTaxonomyVersion.objects.create(
            project=observe_project, lens=lens, version=1
        )
        sort_in(lens)
    monkeypatch.setattr(refit.embed, "embed_texts", embed_texts)
    monkeypatch.setattr(refit, "_rebuilt_vector", planning)
    return night_of


def _models(project, lens):
    _, rows = store.active_centroids(project, lens)
    return [row.embed_model for row in rows]


@pytest.mark.django_db
def test_a_lens_changed_while_it_was_planned_takes_the_new_model_the_same_night(
    observe_project, new_model_night
):
    """The project has one embedding model, and every lens refitted moves it:
    a lens left on the old one would place none of the units read since."""
    from ee.agenthub.topics import assign

    new_model_night.changes = 1
    pid = str(observe_project.id)

    want = night.run_refit_lens(pid, "want")
    night.run_refit_lens(pid, "short")

    assert want == {"version": 2, "drifted": True, "topics": 2}
    assert new_model_night.plans == 2
    assert _models(observe_project, "want") == ["m2", "m2"]
    assert _models(observe_project, "short") == ["m2"]
    config = TopicConfig.objects.get(project=observe_project)
    assert config.embed_model == "m2"
    fact = store.upsert_fact(
        observe_project,
        "sessions",
        "s1",
        embeddings={"want": [1.0, 0.0], "short": [1.0, 0.0]},
        embed_model=config.embed_model,
    )
    placed = assign.assign_fact(observe_project, fact, ["want", "short"])
    assert set(placed) == {"want", "short"} and all(placed.values())


@pytest.mark.django_db
def test_a_lens_that_changes_every_time_is_left_to_the_next_night(
    observe_project, new_model_night
):
    new_model_night.changes = night.REFIT_TRIES + 1

    done = night.run_refit_lens(str(observe_project.id), "want")

    assert done["skipped"] == "changed"
    assert new_model_night.plans == night.REFIT_TRIES == 3
    assert set(_models(observe_project, "want")) == {"m1"}


@pytest.mark.django_db
def test_finish_records_the_refit_and_starts_each_layout(
    observe_project, topics_on, monkeypatch
):
    config = live(observe_project)
    started = []
    module = types.ModuleType("tfc.temporal.topics.starters")

    def start_layout(project_id, organization_id, lens, place_only=False):
        if lens == "short":
            raise RuntimeError("temporal down")
        started.append((project_id, organization_id, lens, place_only))
        return f"topics-layout-{project_id}-{lens}"

    module.start_layout = start_layout
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", module)
    pid, org = str(observe_project.id), str(observe_project.organization_id)

    result = night.finish(pid, org, ["want", "short", "feel"])

    config.refresh_from_db()
    assert config.last_refit_at is not None
    assert result == {"layouts": ["want", "feel"]}
    assert started == [(pid, org, "want", False), (pid, org, "feel", False)]


@pytest.mark.django_db
def test_nightly_starts_one_refit_per_running_project(
    observe_project, organization, user, topics_on, monkeypatch
):
    from tracer.tests._topics import elsewhere

    live(observe_project)
    failing = elsewhere(organization, user)
    live(failing)
    idle = elsewhere(organization, user)
    TopicConfig.objects.create(project=idle, enabled=False)
    started = []
    module = types.ModuleType("tfc.temporal.topics.starters")

    def start_refit(project_id, organization_id):
        if project_id == str(failing.id):
            raise RuntimeError("temporal down")
        started.append((project_id, organization_id))
        return f"topics-refit-{project_id}"

    module.start_refit = start_refit
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", module)

    night.topics_refit_nightly._original_func()

    assert started == [(str(observe_project.id), str(observe_project.organization_id))]


@pytest.mark.django_db
def test_nightly_skips_organizations_with_topics_off(
    observe_project, topics_on, monkeypatch
):
    live(observe_project)
    topics_on.TOPICS_TAB = False
    started = []
    module = types.ModuleType("tfc.temporal.topics.starters")
    module.start_refit = lambda project_id, organization_id: started.append(project_id)
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", module)

    assert night.nightly() == 0
    assert started == []


def test_enabled_lens_ids_reads_bare_ids_and_entries():
    assert night.enabled_lens_ids(None) == ["want", "short", "feel"]
    assert night.enabled_lens_ids(
        ["want", {"id": "short", "enabled": False}, {"id": "c1"}, {"id": "did"}]
    ) == ["want", "c1"]
