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

pytestmark = pytest.mark.django_db

OVERVIEW = "/tracer/score-analytics/overview/"
DAY = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)
WEEK = {"start_date": "2026-11-01T00:00:00Z", "end_date": "2026-11-08T00:00:00Z"}
BEFORE = DAY - timedelta(days=7)
NO_ITEMS = {"traces": 0, "spans": 0, "sessions": 0}


def _overview(client, project, **params):  # noqa: F811
    return client.get(OVERVIEW, {"project_id": str(project.id), **WEEK, **params})


def _one(client, project, label, **params):  # noqa: F811
    return _result(_get(client, project, label_id=str(label.id), **WEEK, **params))


def _options(*names):
    return {
        "options": [{"label": name} for name in names],
        "multi_choice": False,
        "rule_prompt": "",
        "auto_annotate": False,
        "strategy": None,
    }


def _session_score(label, value, *, project, at=DAY, annotator=None):  # noqa: F811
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
def text_label(organization, workspace, project):  # noqa: F811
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
    """Titles come from ClickHouse; the tests that want them set their own."""
    monkeypatch.setattr(score_details, "add_titles", lambda project, refs: None)


# ── the overview ────────────────────────────────────────────────────────────


class TestOverview:
    def test_one_row_per_score_with_the_number_read_first(
        self,
        auth_client,
        project,  # noqa: F811
        thumbs_label,  # noqa: F811
        star_label,  # noqa: F811
        category_label,  # noqa: F811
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
        assert rows["thumbs"]["headline"] == {"value": 0.75, "category": "up"}
        assert rows["thumbs"]["spread"] == [
            {"value": "up", "lower": None, "upper": None, "count": 3},
            {"value": "down", "lower": None, "upper": None, "count": 1},
        ]
        assert rows["stars"]["headline"] == {"value": 4.0, "category": None}
        assert rows["stars"]["scale"] == {"min": 1, "max": 5}
        assert [bar["count"] for bar in rows["stars"]["spread"]] == [0, 0, 1, 1, 1]
        assert rows["verdict"]["headline"]["value"] == 0.5
        assert rows["why"]["latest"] == "the newest"
        assert rows["why"]["headline"] == {"value": None, "category": None}
        assert result["unscored"] == []
        assert result["last_at"] is None

    def test_a_score_without_an_answer_in_the_range_is_named(
        self, auth_client, project, thumbs_label, star_label  # noqa: F811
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
        self, auth_client, project, thumbs_label  # noqa: F811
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

    def test_a_project_without_scores(self, auth_client, project):  # noqa: F811
        result = _result(_overview(auth_client, project))
        assert (result["n"], result["scores"], result["unscored"]) == (0, [], [])
        assert result["last_at"] is None

    def test_who_gave_it(
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
    ):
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
        self, auth_client, project, thumbs_label, star_label, numeric_label  # noqa: F811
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

    def test_one_read_whatever_the_number_of_scores(
        self, project, organization, workspace  # noqa: F811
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
        self, auth_client, project, thumbs_label, monkeypatch  # noqa: F811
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
        self, auth_client, project, thumbs_label, monkeypatch  # noqa: F811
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
        self, auth_client, project, thumbs_label, monkeypatch  # noqa: F811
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
        self, auth_client, project, thumbs_label, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(score_overview, "OVERVIEW_MAX_ROWS", 3)
        for at in (DAY, DAY, BEFORE, BEFORE, BEFORE):
            _score(thumbs_label, {"value": "up"}, project=project, created_at=at)
        result = _result(_overview(auth_client, project))
        # The range itself was read whole.
        assert (result["n"], result["counted_from"]) == (2, None)
        assert result["before_counted"] is False
        assert result["scores"][0]["change"] is None

    def test_the_source_filter(
        self, auth_client, project, thumbs_label  # noqa: F811
    ):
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
        assert row["headline"] == {"value": 0.0, "category": "up"}

    def test_many_categories_end_in_one_bar(
        self, auth_client, project, organization, workspace  # noqa: F811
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
            _score(
                label, {"selected": [f"t{index}"]}, project=project, created_at=DAY
            )
        [row] = _result(_overview(auth_client, project))["scores"]
        assert len(row["spread"]) == score_overview.OVERVIEW_CATEGORIES + 1
        assert row["spread"][-1]["value"] is None
        assert sum(bar["count"] for bar in row["spread"]) == 9

    def test_answers_too_far_apart_to_draw_do_not_fail_the_page(
        self, auth_client, project, numeric_label, thumbs_label  # noqa: F811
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
        self, auth_client, project, thumbs_label  # noqa: F811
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
        self, auth_client, project, organization, workspace, thumbs_label  # noqa: F811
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

    def test_unauthenticated(self, api_client, project):  # noqa: F811
        assert _overview(api_client, project).status_code in (401, 403)

    def test_a_deleted_score_is_not_counted(
        self, auth_client, project, thumbs_label  # noqa: F811
    ):
        _score(thumbs_label, {"value": "up"}, project=project, created_at=DAY)
        gone = _score(thumbs_label, {"value": "down"}, project=project, created_at=DAY)
        Score.all_objects.filter(pk=gone.pk).update(deleted=True)
        assert _result(_overview(auth_client, project))["n"] == 1
        assert _one(auth_client, project, thumbs_label)["distribution"]["n"] == 1


# ── one score ───────────────────────────────────────────────────────────────


class TestOneScore:
    def test_each_bar_says_how_many_traces_spans_and_sessions_it_opens(
        self, auth_client, project, star_label, make_reviewer  # noqa: F811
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
        self, auth_client, project, organization, workspace  # noqa: F811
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

    def test_categories_say_what_they_open(
        self, auth_client, project, category_label  # noqa: F811
    ):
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

    def test_a_day_is_the_readers_day(
        self, auth_client, project, numeric_label  # noqa: F811
    ):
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

    def test_a_day_at_the_edge_covers_only_the_asked_range(
        self, auth_client, project, numeric_label  # noqa: F811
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

    def test_an_unknown_time_zone_is_refused(
        self, auth_client, project, numeric_label  # noqa: F811
    ):
        response = _get(
            auth_client,
            project,
            label_id=str(numeric_label.id),
            timezone="Mars/Olympus",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_long_range_is_drawn_by_the_week(
        self, auth_client, project, numeric_label  # noqa: F811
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

    def test_the_period_before_and_the_change(
        self, auth_client, project, thumbs_label  # noqa: F811
    ):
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
        assert details["headline"] == {"value": 0.4, "category": "up"}
        assert details["before"] == {"n": 50, "value": 0.9}
        assert details["change"]["clear"] is True
        assert details["change"]["better"] is False

    def test_too_many_scores_before_leave_the_range_itself_standing(
        self, auth_client, project, thumbs_label, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 2)
        for at in (DAY, BEFORE, BEFORE, BEFORE):
            _score(thumbs_label, {"value": "up"}, project=project, created_at=at)
        details = _one(auth_client, project, thumbs_label)["details"]
        assert details["before_too_many"] is True
        assert details["before"] is None and details["change"] is None

    def test_who_scored(
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
    ):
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

    def test_a_person_without_a_name_is_their_address(
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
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
        self, auth_client, project, thumbs_label, numeric_label  # noqa: F811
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
        assert details["headline"] == {"value": None, "category": None}
        assert details["people"] == []

    def test_no_score_named_no_details(
        self, auth_client, project, thumbs_label  # noqa: F811
    ):
        assert _result(_get(auth_client, project))["details"] is None

    def test_the_reads_do_not_grow_with_the_scores(
        self, project, organization, thumbs_label, make_reviewer  # noqa: F811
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
        # Score names, the range, the period before, comments and people.
        assert few == queries() == 5


# ── do they agree ───────────────────────────────────────────────────────────


class TestReviewers:
    def _both(self, label, project, people, values, at=DAY, **kwargs):  # noqa: F811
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
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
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
        assert found["differences"][0]["answers"] == [
            {
                "annotator_id": str(people[0].id),
                "name": "Asha",
                "value": None,
                "values": ["down"],
            },
            {
                "annotator_id": str(people[1].id),
                "name": "Ben",
                "value": None,
                "values": ["up"],
            },
        ]

    def test_numbers_differ_by_how_far_they_are_apart(
        self, auth_client, project, star_label, make_reviewer  # noqa: F811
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
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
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
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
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

    def test_a_trace_and_its_span_are_two_things(
        self, auth_client, project, thumbs_label, make_reviewer  # noqa: F811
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
        self, auth_client, project, category_label, organization, workspace  # noqa: F811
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


# ── what they wrote ─────────────────────────────────────────────────────────


class TestWritten:
    def test_the_latest_written_answers(
        self, auth_client, project, text_label, make_reviewer, monkeypatch  # noqa: F811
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

    def test_comments_beside_other_answers(
        self, auth_client, project, thumbs_label  # noqa: F811
    ):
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
        [entry] = _one(auth_client, project, thumbs_label)["details"]["written"]
        assert entry["text"] == "No answer at all."
        assert entry["values"] == ["down"]
        assert (entry["score_source"], entry["name"]) == ("end_user", None)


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
        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", Reader)
        return calls

    def _ref(self, trace_id, session_id=None):
        return {"trace_id": trace_id, "session_id": session_id, "title": None}

    def test_the_message_a_trace_began_with(self, project, monkeypatch):  # noqa: F811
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

    def test_the_message_a_session_began_with(self, project, monkeypatch):  # noqa: F811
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

    def test_sessions_of_very_many_traces_keep_their_ids(
        self, project, monkeypatch  # noqa: F811
    ):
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

    def test_the_page_stands_without_titles(self, project, monkeypatch):  # noqa: F811
        self._reader(monkeypatch, error=RuntimeError("clickhouse is away"))
        refs = [self._ref("t1")]
        score_details.add_titles(project, refs)
        assert refs[0]["title"] is None

    def test_nothing_to_name_reads_nothing(self, project, monkeypatch):  # noqa: F811
        calls = self._reader(monkeypatch)
        score_details.add_titles(project, [self._ref(None)])
        assert calls == []
