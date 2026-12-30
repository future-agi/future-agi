# ruff: noqa: F811 -- the fixtures of test_score_analytics
"""The Annotation scores page: every score at once, and one in full.

``test_score_analytics`` pins the distribution, trend and two-score agreement.
This pins what the page adds to them: the overview in one read, what each bar
and day opens, the period before, who scored, where reviewers differ, the
written answers, and the range that holds scores when the asked one does not.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from model_hub.models.score import Score
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    evidence_execute_for,
)
from model_hub.utils.score_recording_gate import ScoreRecordingGate
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.services import score_analytics, score_details, score_overview
from tracer.tests.test_score_analytics import (
    _get,
    _label,
    _result,
    _score,
    category_label,  # noqa: F401 -- pytest fixture
    numeric_label,  # noqa: F401 -- pytest fixture
    project,  # noqa: F401 -- pytest fixture
    star_label,  # noqa: F401 -- pytest fixture
    thumbs_label,  # noqa: F401 -- pytest fixture
)
from tracer.tests.test_simulation_call_recordings import linked_attributes, linked_call

pytestmark = pytest.mark.django_db

OVERVIEW = "/tracer/score-analytics/overview/"
DAY = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)
WEEK = {"start_date": "2026-11-01T00:00:00Z", "end_date": "2026-11-08T00:00:00Z"}
BEFORE = DAY - timedelta(days=7)
NO_ITEMS = {"traces": 0, "spans": 0, "sessions": 0}


def _overview(client, project, **params):
    return client.get(OVERVIEW, {"project_id": str(project.id), **WEEK, **params})


def _one(client, project, label, **params):
    return _result(_get(client, project, label_id=str(label.id), **WEEK, **params))


def _words(client, project, label, **params):
    return client.get(
        "/tracer/score-analytics/written/",
        {"project_id": str(project.id), "label_id": str(label.id), **WEEK, **params},
    )


def _head(value, category=None, second=None):
    return {"value": value, "category": category, "second": second}


def _options(*names):
    return {
        "options": [{"label": name} for name in names],
        "multi_choice": False,
        "rule_prompt": "",
        "auto_annotate": False,
        "strategy": None,
    }


def _session_score(label, value, *, project, at=DAY, annotator=None):
    score = Score.no_workspace_objects.create(
        source_type="trace_session",
        trace_session_id=uuid.uuid4(),
        label=label,
        value=value,
        annotator=annotator,
        organization=project.organization,
        workspace=project.workspace,
        tracer_project_id=project.id,
    )
    Score.all_objects.filter(pk=score.pk).update(created_at=at)
    return score


@pytest.fixture
def text_label(organization, workspace, project):
    return _label(
        organization, workspace, project, "why", AnnotationTypeChoices.TEXT.value
    )


@pytest.fixture
def make_reviewer(organization):
    def make(name):
        return User.objects.create_user(
            email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name=name,
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )

    return make


@pytest.fixture(autouse=True)
def no_titles(monkeypatch):
    """Titles, and when the first trace began, come from ClickHouse; the tests
    that want them set their own."""
    monkeypatch.setattr(score_details, "add_titles", lambda *_: None)
    monkeypatch.setattr(score_details, "lists_begin_at", lambda *_: None)


# ── the overview ────────────────────────────────────────────────────────────


class TestOverview:
    def test_one_row_per_score_with_the_number_read_first(
        self,
        auth_client,
        project,
        thumbs_label,
        star_label,
        category_label,
        text_label,
        user,
    ):
        for value in ("up", "up", "up", "down"):
            _score(thumbs_label, {"value": value}, project=project, created_at=DAY)
        for rating in (5, 4, 3):
            _score(
                star_label,
                {"rating": rating},
                project=project,
                created_at=DAY,
                annotator=user,
            )
        for choice in ("pass", "fail"):
            _score(
                category_label, {"selected": [choice]}, project=project, created_at=DAY
            )
        _score(text_label, {"text": "older"}, project=project, created_at=DAY)
        _score(
            text_label,
            {"text": "the\nnewest"},
            project=project,
            created_at=DAY + timedelta(hours=1),
        )
        result = _result(_overview(auth_client, project))
        rows = {row["label"]["name"]: row for row in result["scores"]}
        assert [row["n"] for row in result["scores"]] == [4, 3, 2, 2]
        assert result["n"] == 11
        assert result["items"] == {"traces": 11, "spans": 0, "sessions": 0}
        assert rows["thumbs"]["headline"] == _head(0.75, "up")
        assert rows["thumbs"]["spread"] == [
            {"value": "up", "lower": None, "upper": None, "count": 3},
            {"value": "down", "lower": None, "upper": None, "count": 1},
        ]
        assert rows["stars"]["headline"] == _head(4.0)
        assert rows["stars"]["scale"] == {"min": 1, "max": 5}
        assert [bar["count"] for bar in rows["stars"]["spread"]] == [0, 0, 1, 1, 1]
        assert rows["verdict"]["headline"]["value"] == 0.5
        # Nothing was written twice: the latest.
        assert rows["why"]["said_most"] == {"text": "the newest", "n": 1}
        assert rows["thumbs"]["said_most"] is None
        assert rows["why"]["headline"] == _head(None)
        assert result["unscored"] == []
        assert result["last_at"] is None

    def test_a_text_score_says_what_its_own_page_says_first(
        self, auth_client, project, text_label
    ):
        texts = ("Too long", "Rude", "too long", "No date", {"other": 1}, "  ")
        for index, text in enumerate(texts):
            _score(
                text_label,
                text if isinstance(text, dict) else {"text": text},
                project=project,
                created_at=DAY + timedelta(hours=index),
            )
        # As an import may store it, and one before the range.
        _score(text_label, "TOO LONG", project=project, created_at=DAY)
        _score(text_label, {"text": "Rude"}, project=project, created_at=BEFORE)
        [row] = _result(_overview(auth_client, project))["scores"]
        page = _one(auth_client, project, text_label)
        assert row["said_most"] == {"text": "too long", "n": 3}
        most = page["details"]["said_most"][0]
        assert (most["text"], most["n"]) == ("too long", 3)
        # What holds no words is no answer, here and there.
        assert row["n"] == page["distribution"]["n"] == 5
        assert row["before"]["n"] == page["details"]["before"]["n"] == 1

    def test_answers_count_in_every_shape_they_are_stored_in(
        self, auth_client, project, star_label, text_label
    ):
        """The API and end users leave others than the annotation forms do."""
        for label, stored in (
            (star_label, {"rating": 1}),
            (star_label, {"value": 1.0}),
            (star_label, 1),
            (star_label, {"value": "good"}),
            (text_label, {"text": "Too long"}),
            (text_label, {"value": "Too long"}),
            (text_label, "Too long"),
            (text_label, {"text": 5}),
            (text_label, {"text": None, "value": "Too long"}),
        ):
            _score(
                label,
                stored,
                project=project,
                created_at=DAY,
                score_source=ScoreSource.END_USER.value,
            )
        rows = _result(_overview(auth_client, project))["scores"]
        assert {row["label"]["name"]: row["n"] for row in rows} == {
            star_label.name: 3,
            text_label.name: 3,
        }
        stars = _one(auth_client, project, star_label)
        assert stars["distribution"]["buckets"][0]["count"] == 3
        assert stars["distribution"]["bucket_items"][0]["traces"] == 3
        assert stars["details"]["items"]["traces"] == 3
        texts = _one(auth_client, project, text_label)
        assert texts["distribution"]["n"] == 3
        assert [entry["n"] for entry in texts["details"]["said_most"]] == [3]
        words = _result(_words(auth_client, project, text_label))
        assert words["total"] == 3
        assert {entry["text"] for entry in words["written"]} == {"Too long"}

    def test_a_score_without_an_answer_in_the_range_is_named(
        self, auth_client, project, thumbs_label, star_label
    ):
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        _score(
            star_label,
            {"rating": 3},
            project=project,
            created_at=DAY - timedelta(days=90),
        )
        result = _result(_overview(auth_client, project))
        assert [row["label"]["name"] for row in result["scores"]] == ["thumbs"]
        assert [label["name"] for label in result["unscored"]] == ["stars"]
        # The range holds something: no other range is offered.
        assert result["last_at"] is None

    def test_a_project_whose_scores_lie_outside_the_range(
        self, auth_client, project, thumbs_label
    ):
        long_ago = DAY - timedelta(days=90)
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            created_at=long_ago - timedelta(days=5),
        )
        _score(thumbs_label, {"value": "up"}, project=project, created_at=long_ago)
        result = _result(_overview(auth_client, project))
        assert result["n"] == 0
        assert datetime.fromisoformat(result["last_at"]) == long_ago

    def test_a_deleted_score_name_leads_to_no_range(
        self, auth_client, project, thumbs_label, star_label
    ):
        """Its answers stay stored, and no range shows them."""
        _score(
            star_label,
            {"rating": 3},
            project=project,
            created_at=DAY - timedelta(days=30),
        )
        star_label.deleted = True
        star_label.save()
        assert Score.no_workspace_objects.filter(label=star_label).count() == 1
        result = _result(_overview(auth_client, project))
        assert [label["name"] for label in result["unscored"]] == ["thumbs"]
        assert result["last_at"] is None
        # One of a name that is listed does, also where it is the older one.
        long_ago = DAY - timedelta(days=90)
        _score(thumbs_label, {"value": "up"}, project=project, created_at=long_ago)
        result = _result(_overview(auth_client, project))
        assert datetime.fromisoformat(result["last_at"]) == long_ago

    def test_a_project_without_scores(self, auth_client, project):
        result = _result(_overview(auth_client, project))
        assert (result["n"], result["scores"], result["unscored"]) == (0, [], [])
        assert result["last_at"] is None

    def test_who_gave_it(self, auth_client, project, thumbs_label, make_reviewer):
        asha, ben = make_reviewer("Asha"), make_reviewer("Ben")
        for person in (asha, asha, ben):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY,
                annotator=person,
            )
        _score(
            thumbs_label,
            {"value": "down"},
            project=project,
            created_at=DAY + timedelta(hours=3),
            score_source=ScoreSource.END_USER.value,
        )
        # A script signs in as a person; it is still the API that scored.
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            created_at=DAY,
            annotator=asha,
            score_source=ScoreSource.API.value,
        )
        result = _result(_overview(auth_client, project))
        [row] = result["scores"]
        assert row["people"] == result["people"] == 2
        assert {entry["score_source"]: entry["n"] for entry in row["sources"]} == {
            "human": 3,
            "end_user": 1,
            "api": 1,
        }
        assert datetime.fromisoformat(row["last_at"]) == DAY + timedelta(hours=3)

    def test_change_against_the_period_before(
        self, auth_client, project, thumbs_label, star_label, numeric_label
    ):
        for index in range(60):
            _score(
                thumbs_label,
                {"value": "up" if index < 54 else "down"},
                project=project,
                created_at=DAY,
            )
            _score(
                thumbs_label,
                {"value": "up" if index < 24 else "down"},
                project=project,
                created_at=BEFORE,
            )
        for index in range(30):
            _score(
                numeric_label,
                {"value": 8 + index % 2},
                project=project,
                created_at=DAY,
            )
            _score(
                numeric_label,
                {"value": 2 + index % 2},
                project=project,
                created_at=BEFORE,
            )
        for rating, at in ((5, DAY), (4, DAY), (4, BEFORE), (3, BEFORE)):
            _score(star_label, {"rating": rating}, project=project, created_at=at)
        rows = {
            row["label"]["name"]: row
            for row in _result(_overview(auth_client, project))["scores"]
        }
        assert rows["thumbs"]["before"] == {"n": 60, "value": 0.4}
        assert rows["thumbs"]["change"]["delta"] == pytest.approx(0.5)
        assert rows["thumbs"]["change"]["clear"] is True
        assert rows["thumbs"]["change"]["better"] is True
        # A number goes up; whether that is good nobody has said.
        assert rows["helpfulness"]["change"]["delta"] == pytest.approx(6)
        assert rows["helpfulness"]["change"]["clear"] is True
        assert rows["helpfulness"]["change"]["better"] is None
        # Two answers against two: shown, and never called clear.
        assert rows["stars"]["change"] == {"delta": 1.0, "clear": False, "better": None}

    def test_answers_about_one_trace_are_one_piece_of_evidence(
        self, auth_client, project, thumbs_label, star_label, make_reviewer
    ):
        """100 answers are 60 % up after 40 % were: clear on 100 traces, and
        not on 50 where two people each say the same."""
        people = [make_reviewer("Asha"), make_reviewer("Ben")]

        def scored(label, value_of, traces, at):
            for index in range(100):
                _score(
                    label,
                    value_of(index % traces),
                    project=project,
                    trace_id=uuid.uuid5(uuid.NAMESPACE_OID, f"{at}{index % traces}"),
                    created_at=at,
                    annotator=people[index // traces],
                )

        def up_to(limit):
            return lambda trace: {"value": "up" if trace < limit else "down"}

        def change(label):
            [row] = [
                row
                for row in _result(_overview(auth_client, project))["scores"]
                if row["label"]["id"] == str(label.id)
            ]
            details = _one(auth_client, project, label)["details"]
            # The list and the score's own page say the same.
            assert row["change"] == details["change"]
            assert row["before"] == details["before"]
            return row["change"]

        scored(thumbs_label, up_to(60), 100, DAY)
        scored(thumbs_label, up_to(40), 100, BEFORE)
        assert change(thumbs_label)["clear"] is True
        Score.all_objects.filter(label=thumbs_label).delete()
        scored(thumbs_label, up_to(30), 50, DAY)
        scored(thumbs_label, up_to(20), 50, BEFORE)
        assert change(thumbs_label)["delta"] == pytest.approx(0.2)
        assert change(thumbs_label)["clear"] is False

        def stars(limit):
            return lambda trace: {"rating": 5 if trace < limit else 4}

        scored(star_label, stars(30), 50, DAY)
        scored(star_label, stars(20), 50, BEFORE)
        assert change(star_label)["clear"] is False

    def test_one_read_whatever_the_number_of_scores(
        self, project, organization, workspace
    ):
        def queries(number_of_labels):
            for index in range(number_of_labels):
                label = _label(
                    organization,
                    workspace,
                    project,
                    f"score {number_of_labels}-{index}",
                    AnnotationTypeChoices.STAR.value,
                    {"no_of_stars": 5},
                )
                for rating in (2, 4):
                    _score(label, {"rating": rating}, project=project, created_at=DAY)
            with CaptureQueriesContext(connection) as captured:
                report = score_overview.score_overview(
                    project,
                    organization,
                    start=datetime(2026, 11, 1, tzinfo=UTC),
                    end=datetime(2026, 11, 8, tzinfo=UTC),
                )
            return len(report["scores"]), len(captured.captured_queries)

        # The names, where the latest scores begin, and the scores.
        assert queries(3) == (3, 3)
        assert queries(27) == (30, 3)

    def test_more_scores_than_are_read_says_from_when_it_counts(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_overview, "OVERVIEW_MAX_ROWS", 3)
        for hour in range(5):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY + timedelta(hours=hour),
            )
        _score(thumbs_label, {"value": "up"}, project=project, created_at=BEFORE)
        result = _result(_overview(auth_client, project))
        assert result["n"] == 3
        assert datetime.fromisoformat(result["counted_from"]) == DAY + timedelta(
            hours=2
        )
        assert result["before_counted"] is False
        assert result["scores"][0]["before"] is None
        assert result["scores"][0]["change"] is None

    def test_older_scores_than_are_counted_are_not_read(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_overview, "OVERVIEW_MAX_ROWS", 3)
        for hour in range(5):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY + timedelta(hours=hour),
            )
        with CaptureQueriesContext(connection) as captured:
            _result(_overview(auth_client, project))
        cut = (DAY + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        [statement] = [
            query["sql"] for query in captured if "MATERIALIZED" in query["sql"]
        ]
        assert f'"created_at" >= \'{cut}' in statement

    def test_a_filter_looks_through_more_and_says_from_when(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_overview, "OVERVIEW_MAX_FILTERED_ROWS", 3)
        for hour, source in enumerate(("human", "human", "api", "human", "api")):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY + timedelta(hours=hour),
                score_source=source,
            )
        third = DAY + timedelta(hours=2)
        result = _result(_overview(auth_client, project, score_source="human"))
        assert result["n"] == 1
        assert datetime.fromisoformat(result["counted_from"]) == third
        assert result["before_counted"] is False
        # None among those looked through: it still says from when, and when
        # the last one was given.
        result = _result(_overview(auth_client, project, score_source="end_user"))
        assert result["scores"] == []
        assert datetime.fromisoformat(result["counted_from"]) == third
        # The whole range fits without the filter's bound.
        assert _result(_overview(auth_client, project))["counted_from"] is None

    def test_a_cut_period_before_is_not_compared(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_overview, "OVERVIEW_MAX_ROWS", 3)
        for at in (DAY, DAY, BEFORE, BEFORE, BEFORE):
            _score(thumbs_label, {"value": "up"}, project=project, created_at=at)
        result = _result(_overview(auth_client, project))
        # The range itself was read whole.
        assert (result["n"], result["counted_from"]) == (2, None)
        assert result["before_counted"] is False
        assert result["scores"][0]["change"] is None

    def test_the_source_filter(self, auth_client, project, thumbs_label):
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        _score(
            thumbs_label,
            {"value": "down"},
            project=project,
            created_at=DAY,
            score_source=ScoreSource.END_USER.value,
        )
        [row] = _result(_overview(auth_client, project, score_source="end_user"))[
            "scores"
        ]
        assert row["n"] == 1
        assert row["headline"] == _head(0.0, "up")

    def test_the_choice_of_givers_stays_while_one_is_chosen(
        self, auth_client, project, thumbs_label, star_label, make_reviewer
    ):
        asha, ben = make_reviewer("Asha"), make_reviewer("Ben")
        for label, value, person in (
            (thumbs_label, {"value": "up"}, asha),
            (star_label, {"rating": 4}, asha),
            (thumbs_label, {"value": "down"}, ben),
        ):
            _score(label, value, project=project, created_at=DAY, annotator=person)
        for source in (ScoreSource.END_USER.value, ScoreSource.API.value):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY,
                score_source=source,
            )
        # Given before the range: no choice in it.
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            created_at=BEFORE,
            score_source=ScoreSource.IMPORTED.value,
        )
        everyone = _result(_overview(auth_client, project))["given_by"]
        assert [
            (entry["score_source"], entry["name"], entry["n"]) for entry in everyone
        ][:2] == [("human", "Asha", 2), ("human", "Ben", 1)]
        assert sorted(entry["score_source"] for entry in everyone[2:]) == [
            "api",
            "end_user",
        ]
        chosen = _result(
            _overview(
                auth_client, project, score_source="human", annotator_id=str(asha.id)
            )
        )
        assert chosen["n"] == 2
        assert chosen["given_by"] == everyone
        one = _one(auth_client, project, thumbs_label, score_source="end_user")
        assert one["distribution"]["n"] == 1
        assert [
            (entry["score_source"], entry["name"], entry["n"])
            for entry in one["details"]["given_by"][:2]
        ] == [("human", "Asha", 1), ("human", "Ben", 1)]
        assert len(one["details"]["given_by"]) == 4

    def test_on_how_many_the_reviewers_differ(
        self, auth_client, project, thumbs_label, category_label, make_reviewer
    ):
        """The same number as the score's own page gives."""
        asha, ben = make_reviewer("Asha"), make_reviewer("Ben")

        def both(label, first, second, at=DAY):
            trace_id = uuid.uuid4()
            for person, value in ((asha, first), (ben, second)):
                _score(
                    label,
                    value,
                    project=project,
                    trace_id=trace_id,
                    created_at=at,
                    annotator=person,
                )
            return trace_id

        both(thumbs_label, {"value": "up"}, {"value": "down"})
        both(thumbs_label, {"value": "up"}, {"value": "up"})
        both(thumbs_label, {"value": "up"}, {"value": "down"}, at=BEFORE)
        # The same choices, stored in two orders.
        both(category_label, {"selected": ["a", "b"]}, {"selected": ["b", "a"]})
        both(category_label, {"selected": ["a"]}, {"selected": ["b"]})
        # An end user is not a reviewer.
        noted = both(thumbs_label, {"value": "down"}, {"value": "down"})
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            trace_id=noted,
            created_at=DAY,
            score_source=ScoreSource.END_USER.value,
        )
        # A third answer gives this one a majority.
        mei = make_reviewer("Mei")
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            trace_id=both(thumbs_label, {"value": "down"}, {"value": "up"}),
            created_at=DAY,
            annotator=mei,
        )
        rows = {
            row["label"]["id"]: (row["differ"], row["tied"])
            for row in _result(_overview(auth_client, project))["scores"]
        }
        assert rows == {str(thumbs_label.id): (2, 1), str(category_label.id): (1, 1)}
        for label in (thumbs_label, category_label):
            found = _one(auth_client, project, label)["details"]["reviewers"]
            assert (found["differ"], found["tied"]) == rows[str(label.id)]

    def test_many_categories_end_in_one_bar(
        self, auth_client, project, organization, workspace
    ):
        label = _label(
            organization,
            workspace,
            project,
            "topic",
            AnnotationTypeChoices.CATEGORICAL.value,
            _options("t0", "t1"),
        )
        for index in range(9):
            _score(label, {"selected": [f"t{index}"]}, project=project, created_at=DAY)
        [row] = _result(_overview(auth_client, project))["scores"]
        assert len(row["spread"]) == score_overview.OVERVIEW_CATEGORIES + 1
        assert row["spread"][-1]["value"] is None
        assert sum(bar["count"] for bar in row["spread"]) == 9

    def test_answers_too_far_apart_to_draw_do_not_fail_the_page(
        self, auth_client, project, numeric_label, thumbs_label
    ):
        for value in (-1.5e308, 1.5e308):
            _score(numeric_label, {"value": value}, project=project, created_at=DAY)
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        response = _overview(auth_client, project)
        assert response.status_code == status.HTTP_200_OK
        rows = {row["label"]["name"]: row for row in _result(response)["scores"]}
        assert rows["helpfulness"]["spread"] == []
        assert rows["thumbs"]["n"] == 1


# ── who may read ────────────────────────────────────────────────────────────


class TestTenancy:
    def test_another_organization_reads_nothing(
        self, auth_client, project, thumbs_label
    ):
        other_org = Organization.objects.create(name="Elsewhere")
        owner = User.objects.create_user(
            email=f"else-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Else",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name="Elsewhere WS",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=owner,
        )
        foreign = Project.no_workspace_objects.create(
            name="Foreign",
            organization=other_org,
            workspace=other_ws,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        assert _overview(auth_client, foreign).status_code == 404
        # A row of the other organization that names this project is not counted.
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        _score(
            thumbs_label,
            {"value": "down"},
            project=project,
            created_at=DAY,
            organization=other_org,
        )
        result = _result(_overview(auth_client, project))
        assert result["n"] == 1
        assert result["items"]["traces"] == 1

    def test_scores_of_a_sibling_project_are_not_mixed_in(
        self, auth_client, project, organization, workspace, thumbs_label
    ):
        sibling = Project.objects.create(
            name="Sibling",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            tracer_project_id=sibling.id,
            created_at=DAY,
        )
        assert _result(_overview(auth_client, project))["n"] == 0

    def test_unauthenticated(self, api_client, project):
        assert _overview(api_client, project).status_code in (401, 403)

    def test_a_deleted_score_is_not_counted(self, auth_client, project, thumbs_label):
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        gone = _score(thumbs_label, {"value": "down"}, project=project, created_at=DAY)
        Score.all_objects.filter(pk=gone.pk).update(deleted=True)
        assert _result(_overview(auth_client, project))["n"] == 1
        assert _one(auth_client, project, thumbs_label)["distribution"]["n"] == 1


# ── one score ───────────────────────────────────────────────────────────────


class TestOneScore:
    def test_each_bar_says_how_many_traces_spans_and_sessions_it_opens(
        self, auth_client, project, star_label, make_reviewer
    ):
        shared = uuid.uuid4()
        for person in (make_reviewer("Asha"), make_reviewer("Ben")):
            _score(
                star_label,
                {"rating": 1},
                project=project,
                trace_id=shared,
                created_at=DAY,
                annotator=person,
            )
        _score(
            star_label,
            {"rating": 1},
            project=project,
            source_type="observation_span",
            trace_id=shared,
            created_at=DAY,
        )
        _session_score(star_label, {"rating": 5}, project=project)
        result = _one(auth_client, project, star_label)
        distribution = result["distribution"]
        assert [bucket["count"] for bucket in distribution["buckets"]] == [
            3,
            0,
            0,
            0,
            1,
        ]
        # Three answers of one star, on one trace and one span.
        assert distribution["bucket_items"][0] == {
            "traces": 1,
            "spans": 1,
            "sessions": 0,
        }
        assert distribution["bucket_items"][1] == NO_ITEMS
        assert distribution["bucket_items"][4]["sessions"] == 1
        assert result["details"]["items"] == {"traces": 1, "spans": 1, "sessions": 1}

    def test_an_answer_on_an_edge_is_in_the_bar_that_names_it(
        self, auth_client, project, organization, workspace
    ):
        """A list filtered by a bar asks for ``lower <= answer < upper``. The
        edges are what people can type, so 0.3 is at the edge 0.3 and not
        below 0.30000000000000004."""
        label = _label(
            organization,
            workspace,
            project,
            "risk",
            AnnotationTypeChoices.NUMERIC.value,
            {"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
        )
        values = [round(step * 0.1, 1) for step in range(11)]
        for value in values:
            _score(label, {"value": value}, project=project, created_at=DAY)
        buckets = _one(auth_client, project, label)["distribution"]["buckets"]
        for index, bucket in enumerate(buckets):
            last = index == len(buckets) - 1
            inside = [
                value
                for value in values
                if bucket["lower"] <= value
                and (value <= bucket["upper"] if last else value < bucket["upper"])
            ]
            assert len(inside) == bucket["count"], bucket
        assert [bucket["count"] for bucket in buckets] == [1] * 9 + [2]

    def test_categories_say_what_they_open(self, auth_client, project, category_label):
        both = uuid.uuid4()
        _score(
            category_label,
            {"selected": ["pass", "fail"]},
            project=project,
            trace_id=both,
            created_at=DAY,
        )
        _score(category_label, {"selected": ["pass"]}, project=project, created_at=DAY)
        distribution = _one(auth_client, project, category_label)["distribution"]
        assert [
            (entry["value"], entry["count"], items["traces"])
            for entry, items in zip(
                distribution["categories"], distribution["category_items"], strict=True
            )
        ] == [("pass", 2, 2), ("fail", 1, 1)]

    def _verdicts(self, label, project, *given, at=DAY, annotator=None):
        for value, times in given:
            for _ in range(times):
                _score(
                    label,
                    {"selected": [value]},
                    project=project,
                    created_at=at,
                    annotator=annotator,
                )

    def test_two_categories_that_chance_could_have_put_first(
        self, auth_client, project, category_label
    ):
        def head():
            details = _one(auth_client, project, category_label)["details"]
            [row] = _result(_overview(auth_client, project))["scores"]
            assert row["headline"] == details["headline"]
            return details["headline"]

        self._verdicts(category_label, project, ("pass", 13), ("fail", 12))
        assert head() == _head(0.52, "pass", {"value": 0.48, "category": "fail"})
        # Forty more leave no doubt.
        self._verdicts(category_label, project, ("pass", 40))
        assert head() == _head(pytest.approx(53 / 65), "pass")

    def test_the_numbers_are_about_the_category_one_asks_for(
        self, auth_client, project, category_label
    ):
        self._verdicts(category_label, project, ("pass", 40), ("fail", 10))
        self._verdicts(category_label, project, ("pass", 20), ("fail", 60), at=BEFORE)

        def details(**params):
            return _one(auth_client, project, category_label, **params)["details"]

        fail = details(category="fail")
        assert fail["headline"] == _head(0.2, "fail")
        assert fail["before"] == {"n": 80, "value": 0.75}
        assert fail["change"]["delta"] == pytest.approx(-0.55)
        assert fail["change"]["clear"] is True
        assert [entry["value"] for entry in fail["people"]] == [0.2]
        # The period before of every bar, whichever is asked for.
        assert fail["before_shares"] == details()["before_shares"] == [0.25, 0.75]
        # One the score does not have is no question.
        assert details(category="maybe")["headline"]["category"] == "pass"

    def test_one_giver_is_measured_by_what_everyone_says_most(
        self, auth_client, project, category_label, make_reviewer
    ):
        asha, ben = make_reviewer("Asha"), make_reviewer("Ben")
        self._verdicts(category_label, project, ("pass", 30), annotator=asha)
        self._verdicts(category_label, project, ("pass", 2), ("fail", 8), annotator=ben)
        own = {"annotator_id": str(ben.id)}
        details = _one(auth_client, project, category_label, **own)["details"]
        assert details["headline"] == _head(0.2, "pass")
        [row] = _result(_overview(auth_client, project, **own))["scores"]
        assert row["headline"] == details["headline"]
        asked = _one(auth_client, project, category_label, category="fail", **own)
        assert asked["details"]["headline"] == _head(0.8, "fail")

    def test_the_stars_of_the_period_before(
        self, auth_client, project, star_label, numeric_label
    ):
        for rating, at in ((5, DAY), (4, BEFORE), (4, BEFORE), (3.6, BEFORE)):
            _score(star_label, {"rating": rating}, project=project, created_at=at)
        details = _one(auth_client, project, star_label)["details"]
        assert details["before_shares"] == [0, 0, 0, 1, 0]
        # The ranges of a number follow its answers: another period has others.
        for at in (DAY, BEFORE):
            _score(numeric_label, {"value": 4}, project=project, created_at=at)
        details = _one(auth_client, project, numeric_label)["details"]
        assert details["before_shares"] == []

    def test_a_day_is_the_readers_day(self, auth_client, project, numeric_label):
        # 20:00 in London on the 3rd is 01:30 on the 4th in Kolkata.
        late = datetime(2026, 11, 3, 20, 0, tzinfo=UTC)
        _score(numeric_label, {"value": 4}, project=project, created_at=late)
        [utc] = _one(auth_client, project, numeric_label)["trend"]
        assert utc["date"] == "2026-11-03"
        [local] = _one(auth_client, project, numeric_label, timezone="Asia/Kolkata")[
            "trend"
        ]
        assert local["date"] == "2026-11-04"
        assert datetime.fromisoformat(local["start"]) == datetime(
            2026, 11, 3, 18, 30, tzinfo=UTC
        )
        assert datetime.fromisoformat(local["end"]) == datetime(
            2026, 11, 4, 18, 30, tzinfo=UTC
        )
        assert local["items"] == {"traces": 1, "spans": 0, "sessions": 0}
        # Without a time zone the days are those of the range that is asked for.
        [offset] = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                start_date="2026-11-01T00:00:00+05:30",
                end_date="2026-11-08T00:00:00+05:30",
            )
        )["trend"]
        assert offset == local

    def test_a_day_at_the_edge_covers_only_the_asked_range(
        self, auth_client, project, numeric_label
    ):
        _score(numeric_label, {"value": 4}, project=project, created_at=DAY)
        result = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                start_date="2026-11-03T09:00:00Z",
                end_date="2026-11-03T12:00:00Z",
            )
        )
        [point] = result["trend"]
        assert datetime.fromisoformat(point["start"]) == datetime(
            2026, 11, 3, 9, tzinfo=UTC
        )
        assert datetime.fromisoformat(point["end"]) == datetime(
            2026, 11, 3, 12, tzinfo=UTC
        )

    def test_an_unknown_time_zone_is_refused(self, auth_client, project, numeric_label):
        response = _get(
            auth_client,
            project,
            label_id=str(numeric_label.id),
            timezone="Mars/Olympus",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_long_range_is_drawn_by_the_week(
        self, auth_client, project, numeric_label
    ):
        monday = datetime(2026, 11, 2, 9, tzinfo=UTC)
        for offset in (0, 6, 7):
            _score(
                numeric_label,
                {"value": 4},
                project=project,
                created_at=monday + timedelta(days=offset),
            )
        result = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                start_date="2026-06-01T00:00:00Z",
                end_date="2026-12-01T00:00:00Z",
            )
        )
        assert result["trend_step"] == "week"
        assert [(point["date"], point["n"]) for point in result["trend"]] == [
            ("2026-11-02", 2),
            ("2026-11-09", 1),
        ]

    @pytest.mark.parametrize(
        ("days", "n", "step"),
        [
            (30, 149, "week"),  # fewer than five a day
            (30, 150, "day"),
            (27, 1, "day"),  # not four weeks to draw
            (93, 465, "day"),
            (94, 100_000, "week"),
        ],
    )
    def test_days_with_few_answers_are_drawn_by_the_week(self, days, n, step):
        end = datetime(2026, 11, 30, tzinfo=UTC)
        assert score_details.trend_step(end - timedelta(days=days), end, n) == step

    def test_the_period_before_and_the_change(self, auth_client, project, thumbs_label):
        for index in range(50):
            _score(
                thumbs_label,
                {"value": "up" if index < 20 else "down"},
                project=project,
                created_at=DAY,
            )
            _score(
                thumbs_label,
                {"value": "up" if index < 45 else "down"},
                project=project,
                created_at=BEFORE,
            )
        details = _one(auth_client, project, thumbs_label)["details"]
        assert details["headline"] == _head(0.4, "up")
        assert details["before"] == {"n": 50, "value": 0.9}
        assert details["change"]["clear"] is True
        assert details["change"]["better"] is False

    def test_more_of_the_lowest_stars_under_an_average_that_stands_still(
        self, auth_client, project, star_label, category_label, thumbs_label
    ):
        def scored(label, at, given):
            for value, times in given:
                for _ in range(times):
                    _score(label, value, project=project, created_at=at)

        def moved(label):
            details = _one(auth_client, project, label)["details"]
            [row] = [
                row
                for row in _result(_overview(auth_client, project))["scores"]
                if row["label"]["id"] == str(label.id)
            ]
            # The list and the score's own page say the same.
            assert row["moved_answer"] == details["moved_answer"]
            return details["change"]["clear"], details["moved_answer"]

        def stars(ones, threes, fives):
            return [
                ({"rating": 1}, ones),
                ({"rating": 3}, threes),
                ({"rating": 5}, fives),
            ]

        scored(star_label, BEFORE, stars(5, 90, 5))
        scored(star_label, DAY, stars(25, 55, 20))
        # Fewer threes and more fives too: what is worse is said first.
        assert moved(star_label) == (
            False,
            {"answer": "1", "now": 0.25, "before": 0.05, "better": False},
        )
        Score.all_objects.filter(label=star_label).delete()
        scored(star_label, BEFORE, stars(5, 90, 5))
        scored(star_label, DAY, stars(5, 90, 5))
        assert moved(star_label) == (False, None)

        def chosen(*counts):
            return [
                ({"selected": [value]}, times)
                for value, times in zip(("pass", "fail", "rude"), counts, strict=True)
            ]

        scored(category_label, BEFORE, chosen(60, 38, 2))
        scored(category_label, DAY, chosen(60, 20, 20))
        assert moved(category_label) == (
            False,
            {"answer": "rude", "now": 0.2, "before": 0.02, "better": None},
        )
        # Of two thumbs the headline is all there is to ask.
        scored(thumbs_label, BEFORE, [({"value": "up"}, 60), ({"value": "down"}, 40)])
        scored(thumbs_label, DAY, [({"value": "up"}, 62), ({"value": "down"}, 38)])
        assert moved(thumbs_label) == (False, None)

    def test_too_many_scores_before_leave_the_range_itself_standing(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 2)
        for at in (DAY, BEFORE, BEFORE, BEFORE):
            _score(thumbs_label, {"value": "up"}, project=project, created_at=at)
        details = _one(auth_client, project, thumbs_label)["details"]
        assert details["before_too_many"] is True
        assert details["before"] is None and details["change"] is None

    def test_more_answers_than_one_read_covers_are_counted_from_the_latest(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 3)
        for hour, value in enumerate(("down", "down", "up", "up", "up")):
            _score(
                thumbs_label,
                {"value": value},
                project=project,
                created_at=DAY + timedelta(hours=hour),
            )
        result = _one(auth_client, project, thumbs_label)
        assert result["distribution"]["n"] == 3
        assert result["details"]["headline"]["value"] == 1.0
        begins = datetime.fromisoformat(result["counted_from"])
        # The bars open lists that begin where the count does.
        assert datetime.fromisoformat(result["window"]["start"]) == begins
        assert DAY + timedelta(hours=1) < begins <= DAY + timedelta(hours=2)
        assert (
            _one(auth_client, project, thumbs_label, score_source="api")["counted_from"]
            is None
        )

    def test_a_score_compared_with_that_has_too_many_is_refused(
        self, auth_client, project, thumbs_label, organization, workspace, monkeypatch
    ):
        other = _label(
            organization,
            workspace,
            project,
            "other thumbs",
            AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        )
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 2)
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        for _ in range(3):
            _score(other, {"value": "up"}, project=project, created_at=DAY)
        response = _get(
            auth_client,
            project,
            label_id=str(thumbs_label.id),
            compare_label_id=str(other.id),
            **WEEK,
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "too_many_scores"

    def test_a_day_further_off_than_chance_explains_is_marked(
        self, auth_client, project, thumbs_label, star_label
    ):
        for day in range(6):
            at = datetime(2026, 11, 1 + day, 9, tzinfo=UTC)
            for index in range(10):
                bad = day == 3 or index == 0
                _score(
                    thumbs_label,
                    {"value": "down" if bad else "up"},
                    project=project,
                    created_at=at,
                )
                _score(
                    star_label,
                    {"rating": 1 if day == 3 else 4 + index % 2},
                    project=project,
                    created_at=at,
                )
        for label in (thumbs_label, star_label):
            trend = _one(auth_client, project, label)["trend"]
            assert [point["unusual"] for point in trend] == [
                False,
                False,
                False,
                True,
                False,
                False,
            ]

    def test_only_scores_that_share_enough_traces_can_be_compared(
        self,
        auth_client,
        project,
        organization,
        workspace,
        star_label,
        numeric_label,
        thumbs_label,
        monkeypatch,
    ):
        few = _label(
            organization,
            workspace,
            project,
            "few",
            AnnotationTypeChoices.NUMERIC.value,
            {"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
        )
        for index in range(7):
            trace_id = uuid.uuid4()
            for label, value in (
                (star_label, {"rating": 4}),
                (numeric_label, {"value": index}),
                (thumbs_label, {"value": "up"}),
                *([(few, {"value": 1})] if index < 4 else []),
            ):
                _score(label, value, project=project, trace_id=trace_id, created_at=DAY)
        # Scores of other traces do not make one in common.
        for _ in range(9):
            _score(few, {"value": 2}, project=project, created_at=DAY)
        offered = _one(auth_client, project, star_label)["details"]["compare_with"]
        assert [(entry["id"], entry["n"]) for entry in offered] == [
            (str(numeric_label.id), 7)
        ]
        agreement = _one(
            auth_client, project, star_label, compare_label_id=str(numeric_label.id)
        )["agreement"]
        assert agreement["n"] == 7
        assert agreement["scale"] == {"min": 0.0, "max": 10.0}
        # Too many scores in the range to pair: all that can be, without a count.
        monkeypatch.setattr(score_details, "MAX_SCORES_TO_PAIR", 5)
        offered = _one(auth_client, project, star_label)["details"]["compare_with"]
        assert {entry["id"] for entry in offered} == {
            str(numeric_label.id),
            str(few.id),
        }
        assert {entry["n"] for entry in offered} == {None}

    def test_who_scored(self, auth_client, project, thumbs_label, make_reviewer):
        asha, ben = make_reviewer("Asha"), make_reviewer("Ben")
        for person, value in ((asha, "up"), (asha, "up"), (ben, "down")):
            _score(
                thumbs_label,
                {"value": value},
                project=project,
                created_at=DAY,
                annotator=person,
            )
        for _ in range(4):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY,
                score_source=ScoreSource.END_USER.value,
            )
        details = _one(auth_client, project, thumbs_label)["details"]
        assert [
            (entry["score_source"], entry["name"], entry["n"], entry["value"])
            for entry in details["people"]
        ] == [
            ("human", "Asha", 2, 1.0),
            ("human", "Ben", 1, 0.0),
            ("end_user", None, 4, 1.0),
        ]
        assert details["people"][0]["annotator_id"] == str(asha.id)
        assert details["people"][0]["items"]["traces"] == 2
        assert details["people_total"] == 3

    def test_who_is_apart_from_the_others_on_the_same_traces(
        self, auth_client, project, star_label, thumbs_label, make_reviewer
    ):
        people = [make_reviewer(name) for name in ("Asha", "Ben", "Mei")]

        def scored(label, index, answers):
            trace_id = uuid.uuid4()
            for person, value in zip(people, answers, strict=False):
                _score(
                    label,
                    value,
                    project=project,
                    trace_id=trace_id,
                    created_at=DAY + timedelta(minutes=index),
                    annotator=person,
                )

        for index in range(24):
            good = 4 + index % 2
            # Ben is a star or two below, Mei now and then one off either way.
            scored(
                star_label,
                index,
                [
                    {"rating": stars}
                    for stars in (good, good - 1 - index % 3 // 2, good + index % 4 - 1)
                    if stars <= 5
                ],
            )
            scored(
                thumbs_label,
                index,
                [{"value": "up"}, {"value": "down" if index % 5 == 0 else "up"}],
            )

        def apart(label):
            people = _one(auth_client, project, label)["details"]["people"]
            return {entry["name"]: entry["apart"] for entry in people}

        found = apart(star_label)
        assert found["Ben"]["n"] == 24
        assert found["Ben"]["delta"] < -1
        assert found["Mei"] is None
        # One in five the other way can be chance.
        assert apart(thumbs_label) == {"Asha": None, "Ben": None}

    def test_a_person_without_a_name_is_their_address(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        person = make_reviewer("Nameless")
        User.objects.filter(pk=person.pk).update(name="  ")
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            created_at=DAY,
            annotator=person,
        )
        [entry] = _one(auth_client, project, thumbs_label)["details"]["people"]
        assert entry["name"] == person.email

    def test_an_empty_range_says_when_the_last_score_was_given(
        self, auth_client, project, thumbs_label, numeric_label
    ):
        long_ago = DAY - timedelta(days=200)
        _score(thumbs_label, {"value": "up"}, project=project, created_at=long_ago)
        _session_score(
            thumbs_label,
            {"value": "up"},
            project=project,
            at=long_ago + timedelta(days=2),
        )
        # Another score's answers do not stand in for this one's.
        _score(numeric_label, {"value": 1}, project=project, created_at=DAY)
        details = _one(auth_client, project, thumbs_label)["details"]
        assert datetime.fromisoformat(details["last_at"]) == long_ago + timedelta(
            days=2
        )
        assert details["headline"] == _head(None)
        assert details["people"] == []

    def test_beside_one_giver_only_the_latest_of_the_others_are_read(
        self, auth_client, project, category_label, make_reviewer, monkeypatch
    ):
        """As many as the page of everybody counts, and the picked one's own."""
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 3)
        asha = make_reviewer("Asha")
        for hour in range(2):
            _score(
                category_label,
                {"selected": ["fail"]},
                project=project,
                created_at=DAY + timedelta(hours=hour),
                annotator=asha,
            )
        for hour in range(4, 10):
            _score(
                category_label,
                {"selected": ["pass" if hour > 6 else "fail"]},
                project=project,
                created_at=DAY + timedelta(hours=hour),
                score_source=ScoreSource.API.value,
            )
        with CaptureQueriesContext(connection) as captured:
            details = _one(
                auth_client,
                project,
                category_label,
                score_source="human",
                annotator_id=str(asha.id),
            )["details"]
        begin = (DAY + timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        grouped = [
            query["sql"]
            for query in captured
            if "GROUP BY" in query["sql"] and "model_hub_score" in query["sql"]
        ]
        # What everybody gives most, and who the givers are.
        assert len(grouped) == 2
        assert all(f'"created_at" >= \'{begin}' in sql for sql in grouped)
        assert details["headline"] == _head(0.0, "pass")
        assert [
            (entry["score_source"], entry["name"], entry["n"])
            for entry in details["given_by"]
        ] == [("human", "Asha", 2), ("api", None, 3)]

    def test_where_the_counting_begins_is_found_without_checking_every_score(
        self, auth_client, project, organization, workspace, thumbs_label
    ):
        """That each is of the organization is asked of those that are read."""
        _label(
            organization,
            workspace,
            project,
            "second",
            AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        )
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        for asked in ({}, {"score_source": "human"}):
            with CaptureQueriesContext(connection) as captured:
                _one(auth_client, project, thumbs_label, **asked)
            begins = [query["sql"] for query in captured if "OFFSET" in query["sql"]]
            # Of this score, of everybody beside the picked giver, and of all
            # that could be paired.
            assert len(begins) == 2 + len(asked)
            assert not any("NOT EXISTS" in sql for sql in begins)

    def test_the_last_score_of_one_giver_is_looked_for_only_so_long(
        self, auth_client, project, thumbs_label, monkeypatch
    ):
        long_ago = DAY - timedelta(days=90)
        for days, source in enumerate(("imported", "api")):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=long_ago + timedelta(days=days),
                score_source=source,
            )
        asked = {"score_source": "imported"}
        found = [
            _result(_overview(auth_client, project, **asked))["last_at"],
            _one(auth_client, project, thumbs_label, **asked)["details"]["last_at"],
        ]
        assert [datetime.fromisoformat(at) for at in found] == [long_ago] * 2
        # A search that would take longer is given up, and the page goes on.
        monkeypatch.setattr(score_details, "LAST_SCORED_WITHIN_MS", 50)
        slow = Score.no_workspace_objects.extra(
            where=["(SELECT true FROM pg_sleep(0.5))"]
        )
        for label in (None, thumbs_label):
            assert score_details.last_scored_at(slow, label) is None
        assert Score.no_workspace_objects.filter(label=thumbs_label).count() == 2

    def test_no_score_named_no_details(self, auth_client, project, thumbs_label):
        assert _result(_get(auth_client, project))["details"] is None

    def test_the_reads_do_not_grow_with_the_scores(
        self, project, organization, thumbs_label, make_reviewer
    ):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                score_details.score_report(
                    project,
                    organization,
                    start=datetime(2026, 11, 1, tzinfo=UTC),
                    end=datetime(2026, 11, 8, tzinfo=UTC),
                    label=thumbs_label,
                    tz=UTC,
                )
            return len(captured.captured_queries)

        people = [make_reviewer(name) for name in ("Asha", "Ben", "Mei")]
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            created_at=DAY,
            annotator=people[0],
        )
        few = queries()
        for index in range(30):
            _score(
                thumbs_label,
                {"value": "up"},
                project=project,
                created_at=DAY + timedelta(minutes=index),
                annotator=people[index % 3],
            )
        # Score names, whether one read covers the range, the range, the period
        # before, comments and people.
        assert few == queries() == 6


# ── do they agree ───────────────────────────────────────────────────────────


class TestReviewers:
    def _both(self, label, project, people, values, at=DAY, **kwargs):
        trace_id = uuid.uuid4()
        for person, value in zip(people, values, strict=True):
            _score(
                label,
                value,
                project=project,
                trace_id=trace_id,
                created_at=at,
                annotator=person,
                **kwargs,
            )
        return trace_id

    def test_agreement_in_counts_and_where_they_differ(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        people = [make_reviewer("Asha"), make_reviewer("Ben")]
        up, down = {"value": "up"}, {"value": "down"}
        for _ in range(4):
            self._both(thumbs_label, project, people, (up, up))
            self._both(thumbs_label, project, people, (down, down))
        older = self._both(thumbs_label, project, people, (up, down))
        newer = self._both(
            thumbs_label, project, people, (down, up), at=DAY + timedelta(hours=5)
        )
        # Scored by one person only: nothing to agree with.
        _score(thumbs_label, up, project=project, created_at=DAY, annotator=people[0])
        found = _one(auth_client, project, thumbs_label)["details"]["reviewers"]
        assert (found["n"], found["agreed"], found["differ"]) == (10, 8, 2)
        assert found["expected"] == pytest.approx(10 * 9 / 19)
        assert [entry["item"]["trace_id"] for entry in found["differences"]] == [
            str(newer),
            str(older),
        ]
        answers = found["differences"][0]["answers"]
        assert {answer.pop("id") for answer in answers} == {
            str(pk)
            for pk in Score.all_objects.filter(trace_id=newer).values_list(
                "pk", flat=True
            )
        }
        assert answers == [
            {
                "score_source": "human",
                "annotator_id": str(people[0].id),
                "name": "Asha",
                "value": None,
                "values": ["down"],
                "comment": None,
            },
            {
                "score_source": "human",
                "annotator_id": str(people[1].id),
                "name": "Ben",
                "value": None,
                "values": ["up"],
                "comment": None,
            },
        ]

    def test_a_third_answer_gives_a_difference_a_majority(
        self, auth_client, project, thumbs_label, star_label, make_reviewer
    ):
        people = [make_reviewer(name) for name in ("Asha", "Ben", "Mei")]
        up, down = {"value": "up"}, {"value": "down"}
        later = DAY + timedelta(hours=5)
        most = self._both(thumbs_label, project, people, (up, down, down), at=later)
        tied = self._both(thumbs_label, project, people[:2], (up, down))
        found = _one(auth_client, project, thumbs_label)["details"]["reviewers"]
        assert (found["differ"], found["tied"]) == (2, 1)
        # What another answer would settle comes first, also when it is older.
        assert [
            (entry["item"]["trace_id"], entry["majority"])
            for entry in found["differences"]
        ] == [
            (str(tied), None),
            (str(most), {"value": None, "values": ["down"], "n": 2}),
        ]
        stars = [{"rating": rating} for rating in (1, 5, 5)]
        self._both(star_label, project, people, stars)
        self._both(star_label, project, people, [{"rating": n} for n in (3, 4, 5)])
        found = _one(auth_client, project, star_label)["details"]["reviewers"]
        # Three who all differ have no majority, however near they are.
        assert [entry["majority"] for entry in found["differences"]] == [
            None,
            {"value": 5.0, "values": [], "n": 2},
        ]

    def test_why_they_differ_comes_with_the_answers(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        people = [make_reviewer("Asha"), make_reviewer("Ben")]
        trace_id = self._both(
            thumbs_label, project, people, ({"value": "up"}, {"value": "down"})
        )
        Score.all_objects.filter(trace_id=trace_id, annotator=people[1]).update(
            notes=" It never says when. "
        )
        Score.all_objects.filter(trace_id=trace_id, annotator=people[0]).update(
            notes="  "
        )
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            trace_id=trace_id,
            created_at=DAY,
            score_source=ScoreSource.END_USER.value,
        )
        details = _one(auth_client, project, thumbs_label)["details"]
        for part in ("reviewers", "end_users"):
            [entry] = details[part]["differences"]
            assert [(answer["name"], answer["comment"]) for answer in entry["answers"]][
                :2
            ] == [("Asha", None), ("Ben", "It never says when.")]

    def test_what_an_answer_can_be(
        self, auth_client, project, thumbs_label, numeric_label, organization, workspace
    ):
        many = _label(
            organization,
            workspace,
            project,
            "problems",
            AnnotationTypeChoices.CATEGORICAL.value,
            {**_options("Too long", "Rude"), "multi_choice": True},
        )
        many.allow_notes = True
        many.save()

        def form(label):
            return _one(auth_client, project, label)["details"]["form"]

        assert form(many) == {
            # Every option, also those nobody has picked.
            "choices": ["Too long", "Rude"],
            "multi_choice": True,
            "step": None,
            "allow_notes": True,
        }
        plain = {"choices": [], "multi_choice": False, "allow_notes": False}
        assert form(thumbs_label) == {**plain, "step": None}
        assert form(numeric_label) == {**plain, "step": 1.0}

    def test_numbers_differ_by_how_far_they_are_apart(
        self, auth_client, project, star_label, make_reviewer
    ):
        people = [make_reviewer("Asha"), make_reviewer("Ben")]
        near = self._both(
            star_label,
            project,
            people,
            ({"rating": 4}, {"rating": 5}),
            at=DAY + timedelta(hours=1),
        )
        far = self._both(star_label, project, people, ({"rating": 1}, {"rating": 5}))
        self._both(star_label, project, people, ({"rating": 3}, {"rating": 3}))
        found = _one(auth_client, project, star_label)["details"]["reviewers"]
        assert [
            (entry["item"]["trace_id"], entry["gap"]) for entry in found["differences"]
        ] == [(str(far), 4.0), (str(near), 1.0)]
        assert found["typical_gap"] == pytest.approx(5 / 3)

    def test_the_latest_answer_of_a_person_counts(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        """One person may score a trace in two queues: their last word is it."""
        people = [make_reviewer("Asha"), make_reviewer("Ben")]
        trace_id = self._both(
            thumbs_label, project, people, ({"value": "up"}, {"value": "down"})
        )
        Score.all_objects.filter(trace_id=trace_id).update(queue_item=None)
        first = Score.all_objects.get(trace_id=trace_id, annotator=people[0])
        answers = [
            score_details.Answer(
                value=(value,),
                at=at,
                source_type="trace",
                trace_id=str(trace_id),
                span_id=None,
                session_id=None,
                annotator_id=str(person.id),
                score_source="human",
            )
            for person, value, at in (
                (people[0], "up", first.created_at),
                (people[0], "down", first.created_at + timedelta(minutes=5)),
                (people[1], "down", first.created_at),
            )
        ]
        found = score_details.reviewers(thumbs_label, answers, {})
        assert (found["n"], found["agreed"]) == (1, 1)

    def test_end_users_and_the_api_are_not_reviewers(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        trace_id = uuid.uuid4()
        asha = make_reviewer("Asha")
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            trace_id=trace_id,
            created_at=DAY,
            annotator=asha,
        )
        for source in (ScoreSource.END_USER.value, ScoreSource.API.value):
            _score(
                thumbs_label,
                {"value": "down"},
                project=project,
                trace_id=trace_id,
                created_at=DAY,
                score_source=source,
            )
        found = _one(auth_client, project, thumbs_label)["details"]["reviewers"]
        assert (found["n"], found["differ"]) == (0, 0)

    def test_reviewers_and_end_users(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        people = [make_reviewer("Asha"), make_reviewer("Ben")]
        up, down = {"value": "up"}, {"value": "down"}

        def scored(reviewed, asked, at=DAY):
            trace_id = self._both(thumbs_label, project, people, reviewed, at=at)
            _score(
                thumbs_label,
                asked,
                project=project,
                trace_id=trace_id,
                created_at=at,
                score_source=ScoreSource.END_USER.value,
            )
            return str(trace_id)

        scored((up, up), up)
        pleased = [
            scored((down, down), up, at=DAY + timedelta(hours=hour)) for hour in (1, 2)
        ]
        scored((up, up), down)
        split = scored((up, down), up, at=DAY + timedelta(hours=9))
        # Without an end user, and an end user alone: nothing to compare.
        self._both(thumbs_label, project, people, (up, down))
        _score(
            thumbs_label,
            down,
            project=project,
            created_at=DAY,
            score_source=ScoreSource.END_USER.value,
        )
        details = _one(auth_client, project, thumbs_label)["details"]
        found = details["end_users"]
        assert (found["n"], found["same"], found["differ"]) == (5, 1, 4)
        assert found["items"] == {"traces": 5, "spans": 0, "sessions": 0}
        assert found["opposed"] == [
            {"reviewers": ["down"], "end_user": ["up"], "n": 2},
            {"reviewers": ["up"], "end_user": ["down"], "n": 1},
        ]
        listed = [entry["item"]["trace_id"] for entry in found["differences"]]
        # Where the reviewers are of one mind first, the latest of those first.
        assert listed[:2] == pleased[::-1]
        assert listed[-1] == split
        assert [
            (answer["score_source"], answer["name"], answer["values"])
            for answer in found["differences"][0]["answers"]
        ] == [
            ("human", "Asha", ["down"]),
            ("human", "Ben", ["down"]),
            ("end_user", None, ["up"]),
        ]
        # Asked of one side only there is nothing to say.
        for source in ("human", "end_user"):
            narrowed = _one(auth_client, project, thumbs_label, score_source=source)
            assert narrowed["details"]["end_users"] is None

    def test_reviewers_and_end_users_in_numbers(
        self, auth_client, project, star_label, make_reviewer
    ):
        people = [make_reviewer("Asha"), make_reviewer("Ben")]
        traces = []
        for reviewed, asked in (((3, 4), 5), ((1, 1), 5), ((4, 4), 4)):
            trace_id = self._both(
                star_label,
                project,
                people,
                tuple({"rating": rating} for rating in reviewed),
            )
            traces.append(str(trace_id))
            _score(
                star_label,
                {"rating": asked},
                project=project,
                trace_id=trace_id,
                created_at=DAY,
                score_source=ScoreSource.END_USER.value,
            )
        found = _one(auth_client, project, star_label)["details"]["end_users"]
        assert (found["n"], found["same"], found["differ"]) == (3, 1, 2)
        assert found["reviewers_mean"] == pytest.approx((3.5 + 1 + 4) / 3)
        assert found["end_users_mean"] == pytest.approx(14 / 3)
        assert [
            (entry["item"]["trace_id"], entry["gap"])
            for entry in found["differences"]
            # Two of three said the same of the second: that one can wait.
        ] == [(traces[0], 1.5), (traces[1], 4.0)]

    def test_a_trace_and_its_span_are_two_things(
        self, auth_client, project, thumbs_label, make_reviewer
    ):
        trace_id = uuid.uuid4()
        asha, ben = make_reviewer("Asha"), make_reviewer("Ben")
        _score(
            thumbs_label,
            {"value": "up"},
            project=project,
            trace_id=trace_id,
            created_at=DAY,
            annotator=asha,
        )
        _score(
            thumbs_label,
            {"value": "down"},
            project=project,
            trace_id=trace_id,
            created_at=DAY,
            annotator=ben,
            source_type="observation_span",
        )
        found = _one(auth_client, project, thumbs_label)["details"]["reviewers"]
        assert found["n"] == 0

    def test_two_scores_compared_name_the_items_they_differ_on_first(
        self, auth_client, project, category_label, organization, workspace
    ):
        other = _label(
            organization,
            workspace,
            project,
            "second",
            AnnotationTypeChoices.CATEGORICAL.value,
            _options("pass", "fail"),
        )
        differ = uuid.uuid4()
        for trace_id, a, b in [
            *((uuid.uuid4(), "pass", "pass") for _ in range(5)),
            (differ, "pass", "fail"),
        ]:
            _score(
                category_label,
                {"selected": [a]},
                project=project,
                trace_id=trace_id,
                created_at=DAY,
            )
            _score(
                other,
                {"selected": [b]},
                project=project,
                trace_id=trace_id,
                created_at=DAY,
            )
        agreement = _one(
            auth_client, project, category_label, compare_label_id=str(other.id)
        )["agreement"]
        assert agreement["pairs"][0] == {
            "a": "pass",
            "b": "fail",
            "trace_id": str(differ),
            "span_id": None,
        }
        assert len(agreement["pairs"]) == agreement["n"] == 6

    def test_a_compared_span_names_the_trace_it_is_opened_in(
        self,
        auth_client,
        project,
        category_label,
        star_label,
        organization,
        workspace,
        make_reviewer,
    ):
        asha = make_reviewer("Asha")

        def second(kind, settings):
            return _label(
                organization, workspace, project, f"second {kind}", kind, settings
            )

        verdict = second(
            AnnotationTypeChoices.CATEGORICAL.value, _options("pass", "fail")
        )
        stars = second(AnnotationTypeChoices.STAR.value, {"no_of_stars": 5})
        trace_id = uuid.uuid4()
        spans = [f"span-{index}" for index in range(5)]
        for index, span_id in enumerate(spans):
            for label, value in (
                (category_label, {"selected": ["pass"]}),
                (verdict, {"selected": ["pass"]}),
                (star_label, {"rating": index + 1}),
                (stars, {"rating": index + 1}),
            ):
                _score(
                    label,
                    value,
                    project=project,
                    trace_id=trace_id,
                    source_type="observation_span",
                    span_id=span_id,
                    created_at=DAY,
                    annotator=asha,
                )
        for label, other, key in (
            (category_label, verdict, "pairs"),
            (star_label, stars, "points"),
        ):
            agreement = _one(
                auth_client, project, label, compare_label_id=str(other.id)
            )["agreement"]
            assert sorted(
                (entry["trace_id"], entry["span_id"]) for entry in agreement[key]
            ) == [(str(trace_id), span_id) for span_id in spans]


# ── what they wrote ─────────────────────────────────────────────────────────


class TestWritten:
    def test_the_latest_written_answers(
        self, auth_client, project, text_label, make_reviewer, monkeypatch
    ):
        monkeypatch.setattr(score_details, "MAX_WRITTEN", 2)
        asha = make_reviewer("Asha")
        traces = [uuid.uuid4() for _ in range(3)]
        for index, trace_id in enumerate(traces):
            _score(
                text_label,
                {"text": f"answer {index}"},
                project=project,
                trace_id=trace_id,
                created_at=DAY + timedelta(hours=index),
                annotator=asha,
            )
        result = _one(auth_client, project, text_label)
        assert result["distribution"]["n"] == 3
        written = result["details"]["written"]
        assert [(entry["text"], entry["name"]) for entry in written] == [
            ("answer 2", "Asha"),
            ("answer 1", "Asha"),
        ]
        assert written[0]["item"]["trace_id"] == str(traces[2])
        assert result["details"]["reviewers"] is None

    def test_comments_beside_other_answers(self, auth_client, project, thumbs_label):
        plain = _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        noted = _score(
            thumbs_label,
            {"value": "down"},
            project=project,
            created_at=DAY,
            score_source=ScoreSource.END_USER.value,
        )
        Score.all_objects.filter(pk=plain.pk).update(notes="")
        Score.all_objects.filter(pk=noted.pk).update(notes=" No answer at all. ")
        details = _one(auth_client, project, thumbs_label)["details"]
        [entry] = details["written"]
        assert entry["text"] == "No answer at all."
        assert entry["values"] == ["down"]
        assert (entry["score_source"], entry["name"]) == ("end_user", None)
        assert details["written_total"] == 1
        assert details["said_most"] == []

    def test_all_of_them_a_page_at_a_time(
        self, auth_client, project, text_label, thumbs_label, monkeypatch
    ):
        monkeypatch.setattr(score_details, "MAX_WRITTEN", 2)
        for index in range(5):
            at = DAY + timedelta(hours=index)
            _score(
                text_label, {"text": f"Answer {index}"}, project=project, created_at=at
            )
            noted = _score(
                thumbs_label, {"value": "up"}, project=project, created_at=at
            )
            Score.all_objects.filter(pk=noted.pk).update(notes=f"Answer {index}")
        # Blank ones are none, and one outside the range is not counted.
        _score(text_label, {"text": "  "}, project=project, created_at=DAY)
        _score(text_label, {"text": "Answer 9"}, project=project, created_at=BEFORE)
        for label in (text_label, thumbs_label):
            details = _one(auth_client, project, label)["details"]
            assert details["written_total"] == 5
            assert [entry["text"] for entry in details["written"]] == [
                "Answer 4",
                "Answer 3",
            ]
            page = _result(_words(auth_client, project, label, offset=2, limit=2))
            assert page["total"] == 5
            assert [entry["text"] for entry in page["written"]] == [
                "Answer 2",
                "Answer 1",
            ]
            found = _result(_words(auth_client, project, label, search="answer 3"))
            assert found["total"] == 1
            assert [entry["text"] for entry in found["written"]] == ["Answer 3"]
            nothing = _result(_words(auth_client, project, label, search="100%"))
            assert nothing == {"total": 0, "written": []}

    def test_words_of_another_project_or_score_are_not_found(
        self, auth_client, project, text_label
    ):
        _score(text_label, {"text": "Ours"}, project=project, created_at=DAY)
        response = _words(auth_client, project, SimpleNamespace(id=uuid.uuid4()))
        assert response.status_code == 404
        elsewhere = SimpleNamespace(id=uuid.uuid4())
        assert _words(auth_client, elsewhere, text_label).status_code == 404

    def test_what_was_written_most(self, auth_client, project, text_label):
        for index, text in enumerate(
            ("Too long", "too long", "Wrong order", "Too long", "Wrong order", "Once")
        ):
            _score(
                text_label,
                {"text": text},
                project=project,
                created_at=DAY + timedelta(hours=index),
            )
        said = _one(auth_client, project, text_label)["details"]["said_most"]
        assert said == [
            {
                "text": "Too long",
                "n": 3,
                "items": {"traces": 3, "spans": 0, "sessions": 0},
            },
            {
                "text": "Wrong order",
                "n": 2,
                "items": {"traces": 2, "spans": 0, "sessions": 0},
            },
        ]

    @pytest.mark.parametrize("level", [NO_RECORDING_LEVELS[-1], RECORDING_LEVELS[0]])
    def test_the_address_of_a_recording_that_is_not_served_is_left_out(
        self,
        auth_client,
        project,
        thumbs_label,
        text_label,
        make_reviewer,
        organization,
        workspace,
        monkeypatch,
        level,
    ):
        """As in the list of scores and in the annotation queues."""
        trace_id = uuid.uuid4()
        call = linked_call(organization, workspace, level)
        monkeypatch.setattr(
            "tracer.services.simulation_recordings.evidence_execute",
            evidence_execute_for(
                {str(trace_id): [(linked_attributes(call.id), {}, {})]}
            ),
        )
        for name, thumb in (("Asha", "up"), ("Ben", "down")):
            person = make_reviewer(name)
            noted = _score(
                thumbs_label,
                {"value": thumb},
                project=project,
                trace_id=trace_id,
                created_at=DAY,
                annotator=person,
            )
            Score.all_objects.filter(pk=noted.pk).update(notes=f"At {RECORDING_URL}")
            _score(
                text_label,
                {"text": f"Heard {RECORDING_URL}"},
                project=project,
                trace_id=trace_id,
                created_at=DAY,
                annotator=person,
            )
        kept = level in RECORDING_LEVELS
        note, text = (
            (f"At {RECORDING_URL}", f"Heard {RECORDING_URL}")
            if kept
            else ("At", "Heard")
        )
        details = _one(auth_client, project, thumbs_label)["details"]
        [difference] = details["reviewers"]["differences"]
        assert [answer["comment"] for answer in difference["answers"]] == [note] * 2
        assert [entry["text"] for entry in details["written"]] == [note] * 2
        details = _one(auth_client, project, text_label)["details"]
        assert [entry["text"] for entry in details["written"]] == [text] * 2
        # No list is found by a text that is not the one that was written.
        assert details["said_most"] == [
            {"text": text, "n": 2, "items": {**NO_ITEMS, "traces": int(kept)}}
        ]
        for label, words in ((thumbs_label, note), (text_label, text)):
            page = _result(_words(auth_client, project, label))
            assert [entry["text"] for entry in page["written"]] == [words] * 2
        # The line in the list of all scores names no trace to ask about.
        rows = _result(_overview(auth_client, project))["scores"]
        [said] = [row["said_most"] for row in rows if row["said_most"]]
        assert said == {"text": "Heard", "n": 2}

    def test_words_without_an_address_are_served_without_asking(
        self, auth_client, project, text_label, monkeypatch
    ):
        def asked(*_):
            raise AssertionError("no recording can be meant")

        monkeypatch.setattr(ScoreRecordingGate, "prime_targets", asked)
        _score(text_label, {"text": "Too long"}, project=project, created_at=DAY)
        [entry] = _one(auth_client, project, text_label)["details"]["written"]
        assert entry["text"] == "Too long"


# ── titles ──────────────────────────────────────────────────────────────────


class TestTitles:
    def _reader(self, monkeypatch, spans=(), error=None, sessions=()):
        calls = []

        class Reader:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def roots_by_trace_ids(self, trace_ids, **kwargs):
                calls.append((trace_ids, kwargs))
                if error:
                    raise error
                return list(spans)

            def root_ids_by_session_ids(self, session_ids, **kwargs):
                calls.append((session_ids, kwargs))
                return list(sessions)

        monkeypatch.undo()
        monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", Reader)
        return calls

    def _ref(self, trace_id, session_id=None):
        return {"trace_id": trace_id, "session_id": session_id, "title": None}

    def test_the_message_a_trace_began_with(self, project, monkeypatch):
        class Span:
            trace_id, name = "t1", "support.reply"
            input = '[{"role": "user", "content": "Where is  my refund?"}]'

        class Unread:
            trace_id, name, input = "t2", "support.reply", ""

        calls = self._reader(monkeypatch, [Span, Unread])
        refs = [self._ref("t1"), self._ref("t2"), self._ref("t1"), self._ref("t3")]
        score_details.add_titles(project, refs)
        assert [ref["title"] for ref in refs] == [
            "Where is my refund?",
            "support.reply",
            "Where is my refund?",
            None,
        ]
        # One read, inside the project.
        [(trace_ids, kwargs)] = calls
        assert trace_ids == ["t1", "t2", "t3"]
        assert kwargs["project_id"] == str(project.id)

    def test_the_message_a_session_began_with(self, project, monkeypatch):
        def root(session, trace):
            return SimpleNamespace(trace_session_id=session, trace_id=trace)

        spans = [
            SimpleNamespace(trace_id=trace, name="support.reply", input=text)
            for trace, text in (("t1", "Do you deliver to Porto?"), ("t9", "Hello"))
        ]
        # The reader's order: by session, its oldest trace first.
        sessions = [root("s1", "t1"), root("s1", "t2"), root("s2", "t9")]
        calls = self._reader(monkeypatch, spans, sessions=sessions)
        refs = [self._ref(None, "s2"), self._ref(None, "s1"), self._ref("t9")]
        score_details.add_titles(project, refs)
        assert [ref["title"] for ref in refs] == [
            "Hello",
            "Do you deliver to Porto?",
            "Hello",
        ]
        [(session_ids, first), (trace_ids, _)] = calls
        assert session_ids == ["s1", "s2"]
        assert first["project_id"] == str(project.id)
        assert trace_ids == ["t1", "t9"]

    def test_sessions_of_very_many_traces_keep_their_ids(self, project, monkeypatch):
        sessions = [
            SimpleNamespace(trace_session_id="s1", trace_id=trace)
            for trace in ("t1", "t2")
        ]
        calls = self._reader(monkeypatch, sessions=sessions)
        refs = [self._ref(None, "s1")]
        monkeypatch.setattr(score_details, "MAX_SESSION_TRACES", 1)
        score_details.add_titles(project, refs)
        assert refs[0]["title"] is None
        assert calls[0][1]["limit"] == 2

    def test_the_page_stands_without_titles(self, project, monkeypatch):
        self._reader(monkeypatch, error=RuntimeError("clickhouse is away"))
        refs = [self._ref("t1")]
        score_details.add_titles(project, refs)
        assert refs[0]["title"] is None

    def test_nothing_to_name_reads_nothing(self, project, monkeypatch):
        calls = self._reader(monkeypatch)
        score_details.add_titles(project, [self._ref(None)])
        assert calls == []


class TestFirstItem:
    BEGAN = datetime(2026, 9, 1, tzinfo=UTC)
    PROJECT_BEGAN = datetime(2026, 8, 20, 7, tzinfo=UTC)

    @pytest.fixture
    def asked(self, monkeypatch):
        calls = []

        class Reader:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def earliest_start(self, **kwargs):
                calls.append(kwargs)
                return TestFirstItem.BEGAN

            def first_hour(self, **kwargs):
                calls.append(kwargs)
                return TestFirstItem.PROJECT_BEGAN

        monkeypatch.undo()
        monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", Reader)
        return calls

    def _answer(self, source_type="trace", trace_id=None, session_id=None):
        return SimpleNamespace(
            source_type=source_type, trace_id=trace_id, session_id=session_id
        )

    def test_traces_spans_and_sessions_each_by_their_id(self, project, asked):
        answers = [
            self._answer(trace_id="t1"),
            self._answer("observation_span", trace_id="t2"),
            self._answer("trace_session", session_id="s1"),
        ]
        assert score_details.first_item_at(project, answers) == self.BEGAN
        assert asked == [
            {
                "project_id": str(project.id),
                "trace_ids": {"t1", "t2"},
                "session_ids": {"s1"},
                "deadline": None,
            }
        ]

    def test_the_page_waits_only_so_long_for_it(
        self, auth_client, project, thumbs_label, asked
    ):
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        details = _one(auth_client, project, thumbs_label)["details"]
        assert datetime.fromisoformat(details["items_from"]) == self.BEGAN
        [call] = asked
        assert call["deadline"].total_ms == 3_000

    def test_too_many_or_none_are_not_looked_up(self, project, asked, monkeypatch):
        monkeypatch.setattr(score_details, "MAX_ITEMS_TO_DATE", 1)
        answers = [self._answer(trace_id="t1"), self._answer(trace_id="t2")]
        assert score_details.first_item_at(project, answers) is None
        assert score_details.first_item_at(project, []) is None
        assert asked == []

    def test_of_too_many_the_lists_begin_with_the_project(
        self, auth_client, project, thumbs_label, asked, monkeypatch
    ):
        monkeypatch.setattr(score_details, "MAX_ITEMS_TO_DATE", 0)
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        details = _one(auth_client, project, thumbs_label)["details"]
        assert datetime.fromisoformat(details["items_from"]) == self.PROJECT_BEGAN
        [call] = asked
        assert call["project_id"] == str(project.id)
        assert call["deadline"].total_ms == 1_000
        assert score_details.lists_begin_at(project, []) is None

    def test_the_page_stands_when_the_read_fails(self, project, asked, monkeypatch):
        class Away:
            def __enter__(self):
                raise RuntimeError("clickhouse is away")

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", Away)
        answers = [self._answer(trace_id="t")]
        assert score_details.first_item_at(project, answers) is None
        assert score_details.lists_begin_at(project, answers) is None
