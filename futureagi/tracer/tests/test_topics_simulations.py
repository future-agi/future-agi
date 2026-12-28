"""What Simulate found when it tried each topic's fix: GET
/tracer/topics/simulations/ and the read behind it.

An import made from a topic belongs to it, any other to the topic holding at
least half of its sources; each topic shows its newest run with a winning change,
as the winner's target pass rate with the fix and before it. The route needs
the Topics entitlement, answers 409 while Topics is not live and 404 for a
project that is not the caller's, and Viewers can read it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.urls import path
from django.utils import timezone
from rest_framework import status

from tracer.services.topics import simulations, store
from tracer.tests import _topics
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.simulations import TopicSimulationsView

URL = "/tracer/topics/simulations/"

urlpatterns = [
    path(URL.lstrip("/"), TopicSimulationsView.as_view()),
    *import_module(django_settings.ROOT_URLCONF).urlpatterns,
]

T0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def _run(import_id, *, with_fix=0.9, was=0.2, hours=0, cases=40):
    return {
        "fix_run_id": str(uuid.uuid4()),
        "import_id": import_id,
        "environment_id": str(uuid.uuid4()),
        "finished_at": T0 - timedelta(hours=hours),
        "with_fix": with_fix,
        "was": was,
        "cases": cases,
    }


class TestPickResults:
    pytestmark = [pytest.mark.unit]

    def test_a_run_belongs_to_the_topic_holding_most_of_its_sources(self):
        run = _run("i1")
        sources = {"i1": ["s1", "s2", "s3"]}
        topic_of = {"s1": "refunds", "s2": "refunds", "s3": "orders"}

        [result] = simulations.pick_results([run], sources, topic_of)

        assert result["topic_id"] == "refunds"
        assert (result["with_fix"], result["was"]) == (0.9, 0.2)
        assert result["cases"] == 40
        assert result["fix_run_id"] == run["fix_run_id"]

    def test_each_topic_shows_its_newest_run(self):
        newest, older = _run("i1", with_fix=0.88), _run("i2", with_fix=0.5, hours=5)
        sources = {"i1": ["s1"], "i2": ["s2"]}
        topic_of = {"s1": "refunds", "s2": "refunds"}

        results = simulations.pick_results([newest, older], sources, topic_of)

        assert [(r["topic_id"], r["with_fix"]) for r in results] == [("refunds", 0.88)]

    def test_a_run_on_another_topics_sessions_says_so(self):
        """Tried on what two topics share, in two lenses: it is the one's whose
        page sent them, and the other's only until it has one of its own."""
        prompts = simulations.Owner("prompts", "want", "Prompt generation")
        shared, own = _run("i1"), _run("i2", with_fix=0.5, hours=5)
        sources = {"i1": ["s1", "s2", "s3"], "i2": ["s9"]}
        owners = {"i1": prompts}
        ignored = {"s1": "ignored", "s2": "ignored", "s9": "ignored"}

        def picked(*runs, topic_of, lens):
            results = simulations.pick_results(
                list(runs), sources, topic_of, owners, lens
            )
            return [
                (r["topic_id"], r["through"], r["held"], r["tried"]) for r in results
            ]

        assert picked(shared, topic_of=ignored, lens="short") == [
            ("ignored", "Prompt generation", 2, 3)
        ]
        assert picked(shared, own, topic_of=ignored, lens="short") == [
            ("ignored", None, 1, 1)
        ]
        # The topic that sent them keeps it, wherever they are sorted now.
        assert picked(shared, topic_of={"s1": "other"}, lens="want") == [
            ("prompts", None, 0, 3)
        ]

    def test_a_run_spread_over_topics_belongs_to_none(self):
        sources = {"i1": ["s1", "s2", "s3", "s4", "s5"]}
        # Two of five in one topic, the rest in Other or elsewhere.
        topic_of = {"s1": "refunds", "s2": "refunds", "s3": "orders"}

        assert simulations.pick_results([_run("i1")], sources, topic_of) == []

    def test_a_run_whose_sources_topics_never_read_belongs_to_none(self):
        assert simulations.pick_results([_run("i1")], {"i1": ["s1"]}, {}) == []
        assert simulations.pick_results([_run("i1")], {}, {"s1": "t"}) == []


@pytest.mark.django_db
class TestRead:
    def test_reads_nothing_where_simulate_tried_no_fix(self, observe_project):
        # The reads run against the real tables: no run, no import.
        assert simulations._finished_runs(observe_project) == []
        assert simulations._import_sources([str(uuid.uuid4())]) == {}
        assert simulations.simulation_results(observe_project, "want") == []

    def test_joins_an_imports_sessions_to_the_lens_topics(self, observe_project):
        _topics.live(observe_project)
        refunds = _topics.topic(observe_project, "Refunds")
        failing = _topics.topic(observe_project, "Refund failed", lens="short")
        session = uuid.uuid4()
        for lens, topic in (("want", refunds), ("short", failing)):
            fact = store.upsert_fact(
                observe_project,
                "sessions",
                str(session),
                started_at=timezone.now() - timedelta(hours=1),
            )
            store.assign(
                observe_project,
                lens,
                fact,
                str(topic.id),
                assigned_by="centroid",
                taxonomy_version=1,
            )
        run = _run(str(uuid.uuid4()))
        # Simulate keeps the id as Observe handed it: any spelling of the uuid.
        ids = [store.canonical_unit_id(session.hex.upper())]
        sources = {run["import_id"]: ids}
        with (
            patch.object(simulations, "_finished_runs", return_value=[run]),
            patch.object(simulations, "_import_sources", return_value=sources),
        ):
            want = simulations.simulation_results(observe_project, "want")
            short = simulations.simulation_results(observe_project, "short")

        assert [r["topic_id"] for r in want] == [str(refunds.id)]
        assert [r["topic_id"] for r in short] == [str(failing.id)]


@pytest.mark.django_db
@pytest.mark.urls(__name__)
class TestRoute:
    @pytest.fixture(autouse=True)
    def topics_on(self, _keep_service_state, settings):
        enterprise("topics", "insights")
        settings.CLOUD_DEPLOYMENT = ""
        settings.TOPICS_TAB = True

    def _get(self, client, project, **params):
        return client.get(URL, {"project_id": str(project.id), **params})

    def test_answers_each_topics_result(self, auth_client, observe_project):
        _topics.live(observe_project)
        topic_id = str(uuid.uuid4())
        found = [
            {
                "topic_id": topic_id,
                "with_fix": 0.88,
                "was": 0.61,
                "cases": 40,
                "tried": 50,
                "held": 45,
                "through": None,
                "finished_at": T0,
                "fix_run_id": str(uuid.uuid4()),
                "environment_id": str(uuid.uuid4()),
            }
        ]
        with patch(
            "tracer.views.topics.simulations.simulation_results",
            return_value=found,
        ) as read:
            response = self._get(auth_client, observe_project, lens="short")

        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["lens"] == "short"
        [only] = result["results"]
        assert only["topic_id"] == topic_id
        assert (only["with_fix"], only["was"], only["cases"]) == (0.88, 0.61, 40)
        assert (only["tried"], only["held"], only["through"]) == (50, 45, None)
        assert read.call_args.args[1] == "short"

    def test_reads_what_users_want_by_default(self, auth_client, observe_project):
        _topics.live(observe_project)
        with patch(
            "tracer.views.topics.simulations.simulation_results", return_value=[]
        ) as read:
            response = self._get(auth_client, observe_project)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"] == {"lens": "want", "results": []}
        assert read.call_args.args[1] == "want"

    def test_waits_for_topics_to_be_live(self, auth_client, observe_project):
        response = self._get(auth_client, observe_project)
        assert response.status_code == status.HTTP_409_CONFLICT, response.content

    def test_another_workspaces_project_is_not_found(
        self, auth_client, organization, user
    ):
        elsewhere = _topics.elsewhere(organization, user)
        _topics.live(elsewhere)
        response = self._get(auth_client, elsewhere)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content

    def test_a_viewer_reads_it(self, organization, workspace, observe_project):
        _topics.live(observe_project)
        client = _topics.viewer(organization, workspace)
        with patch(
            "tracer.views.topics.simulations.simulation_results", return_value=[]
        ):
            response = self._get(client, observe_project)
        assert response.status_code == status.HTTP_200_OK, response.content
