"""Score analytics for one Observe project (row 56).

Scores live in Postgres (``model_hub.Score``) and carry the observability
tenancy key ``tracer_project_id``; the endpoint is one bounded PG read per
requested score name. These tests pin each aggregate on fixtures (histogram
buckets, daily trend, Pearson/Spearman, Cohen's kappa, insufficient overlap),
the project/organization scoping, the date range and the read bound.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.utils import annotation_queue_helpers
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.services import score_analytics
from tracer.services.score_analytics import (
    cohen_kappa,
    daily_trend,
    numeric_histogram,
    pearson,
    spearman,
)

pytestmark = pytest.mark.django_db

URL = "/tracer/score-analytics/"
DAY1 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
DAY2 = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
WINDOW = {"start_date": "2026-10-31T00:00:00Z", "end_date": "2026-11-05T00:00:00Z"}


def _result(response):
    body = response.json()
    assert body["status"] is True, body
    return body["result"]


# ── pure aggregate math ─────────────────────────────────────────────────────


class TestAggregates:
    def test_numeric_histogram_buckets_use_label_range(self):
        buckets = numeric_histogram(
            [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10], bins=5, lower=0, upper=10
        )
        assert [(b["lower"], b["upper"], b["count"]) for b in buckets] == [
            (0, 2, 2),
            (2, 4, 2),
            (4, 6, 2),
            (6, 8, 2),
            # The last bucket is closed: the maximum is counted.
            (8, 10, 3),
        ]

    def test_numeric_histogram_widens_to_out_of_range_values(self):
        buckets = numeric_histogram([-2, 0, 12], bins=2, lower=0, upper=10)
        assert buckets[0]["lower"] == -2
        assert buckets[-1]["upper"] == 12
        assert sum(b["count"] for b in buckets) == 3

    def test_numeric_histogram_edge_values_open_their_bucket(self):
        buckets = numeric_histogram([0.3, 0.6, 0.7], bins=10, lower=0, upper=1)
        assert [b["count"] for b in buckets] == [0, 0, 0, 1, 0, 0, 1, 1, 0, 0]

    def test_categorical_string_answer_is_one_choice(self):
        assert score_analytics.categorical_values(
            {"selected": "Yes, partially"}, "categorical"
        ) == ["Yes, partially"]

    def test_numeric_histogram_single_value(self):
        assert numeric_histogram([3, 3, 3], bins=10) == [
            {"lower": 3, "upper": 3, "count": 3}
        ]

    def test_numeric_histogram_empty(self):
        assert numeric_histogram([], bins=10) == []

    def test_daily_trend_numeric_mean(self):
        rows = [(DAY1, 2.0), (DAY1, 4.0), (DAY2, 5.0)]
        assert daily_trend(rows, "numeric") == [
            {"date": "2026-11-01", "n": 2, "mean": 3.0, "ratios": []},
            {"date": "2026-11-02", "n": 1, "mean": 5.0, "ratios": []},
        ]

    def test_daily_trend_categorical_ratio(self):
        rows = [(DAY1, ["up"]), (DAY1, ["down"]), (DAY1, ["up"]), (DAY2, ["down"])]
        trend = daily_trend(rows, "categorical", categories=["up", "down"])
        assert trend[0]["date"] == "2026-11-01"
        assert trend[0]["n"] == 3
        assert trend[0]["mean"] is None
        assert trend[0]["ratios"] == [
            {"value": "up", "ratio": pytest.approx(2 / 3)},
            {"value": "down", "ratio": pytest.approx(1 / 3)},
        ]
        assert trend[1]["ratios"] == [
            {"value": "up", "ratio": 0.0},
            {"value": "down", "ratio": 1.0},
        ]

    def test_pearson_and_spearman(self):
        x, y = [1, 2, 3, 4, 5], [2, 1, 4, 3, 5]
        assert pearson(x, y) == pytest.approx(0.8)
        assert spearman(x, y) == pytest.approx(0.8)
        assert pearson([1, 2, 3], [3, 2, 1]) == pytest.approx(-1.0)
        # Spearman is rank-based: a monotone non-linear relation is perfect.
        assert spearman([1, 2, 3, 4], [1, 4, 9, 100]) == pytest.approx(1.0)
        assert pearson([1, 2, 3, 4], [1, 4, 9, 100]) < 1.0

    def test_correlation_undefined_without_variance(self):
        assert pearson([1, 1, 1], [1, 2, 3]) is None
        assert spearman([1, 1, 1], [1, 2, 3]) is None
        assert pearson([1], [1]) is None

    def test_cohen_kappa(self):
        # 10 items: 4 yes/yes, 4 no/no, 1 yes/no, 1 no/yes.
        a = ["yes"] * 4 + ["no"] * 4 + ["yes", "no"]
        b = ["yes"] * 4 + ["no"] * 4 + ["no", "yes"]
        result = cohen_kappa(a, b)
        # p_o = 0.8, p_e = 0.5 → kappa = 0.6.
        assert result["accuracy"] == pytest.approx(0.8)
        assert result["kappa"] == pytest.approx(0.6)
        assert result["labels"] == ["no", "yes"]
        # Rows are the first score, columns the second.
        assert result["matrix"] == [[4, 1], [1, 4]]

    def test_cohen_kappa_perfect_single_category_is_undefined(self):
        result = cohen_kappa(["a", "a"], ["a", "a"])
        assert result["accuracy"] == 1.0
        assert result["kappa"] is None


# ── API ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name="Score Analytics Project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _label(organization, workspace, project, name, label_type, settings=None):
    return AnnotationsLabels.objects.create(
        name=name,
        type=label_type,
        settings=settings or {},
        organization=organization,
        workspace=workspace,
        project=project,
    )


@pytest.fixture
def numeric_label(organization, workspace, project):
    return _label(
        organization,
        workspace,
        project,
        "helpfulness",
        AnnotationTypeChoices.NUMERIC.value,
        {"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )


@pytest.fixture
def numeric_label_b(organization, workspace, project):
    return _label(
        organization,
        workspace,
        project,
        "accuracy",
        AnnotationTypeChoices.NUMERIC.value,
        {"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )


@pytest.fixture
def thumbs_label(organization, workspace, project):
    return _label(
        organization,
        workspace,
        project,
        "thumbs",
        AnnotationTypeChoices.THUMBS_UP_DOWN.value,
    )


@pytest.fixture
def category_label(organization, workspace, project):
    return _label(
        organization,
        workspace,
        project,
        "verdict",
        AnnotationTypeChoices.CATEGORICAL.value,
        {
            "options": [{"label": "pass"}, {"label": "fail"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )


@pytest.fixture
def category_label_b(organization, workspace, project):
    return _label(
        organization,
        workspace,
        project,
        "verdict-llm",
        AnnotationTypeChoices.CATEGORICAL.value,
        {
            "options": [{"label": "pass"}, {"label": "fail"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )


def _score(
    label,
    value,
    *,
    project,
    trace_id=None,
    created_at=DAY1,
    annotator=None,
    score_source=ScoreSource.HUMAN.value,
    source_type="trace",
    organization=None,
    tracer_project_id=None,
    span_id=None,
):
    """A trace or span score. Score.trace has no DB constraint (CH-resident
    traces), so a made-up trace id is a valid fixture. Production span scores
    also carry their trace id as a lookup field."""
    trace_id = trace_id or uuid.uuid4()
    kwargs = {}
    if source_type == "trace":
        kwargs["trace_id"] = trace_id
    elif source_type == "observation_span":
        kwargs["observation_span_id"] = span_id or f"span-{uuid.uuid4().hex[:12]}"
        kwargs["trace_id"] = trace_id
    score = Score.no_workspace_objects.create(
        source_type=source_type,
        label=label,
        value=value,
        annotator=annotator,
        score_source=score_source,
        organization=organization or project.organization,
        workspace=project.workspace,
        tracer_project_id=tracer_project_id or project.id,
        **kwargs,
    )
    Score.all_objects.filter(pk=score.pk).update(created_at=created_at)
    return score


def _get(client, project, **params):
    return client.get(URL, {"project_id": str(project.id), **WINDOW, **params})


class TestScoreAnalyticsApi:
    def test_labels_list_without_selection(
        self, auth_client, project, numeric_label, thumbs_label
    ):
        _score(numeric_label, {"value": 3}, project=project)
        result = _result(_get(auth_client, project))
        names = {label["name"]: label["type"] for label in result["labels"]}
        assert names["helpfulness"] == "numeric"
        assert names["thumbs"] == "thumbs_up_down"
        assert result["distribution"] is None
        assert result["trend"] == []
        assert result["agreement"] is None

    def test_numeric_distribution_and_trend(self, auth_client, project, numeric_label):
        for value, day in [(2, DAY1), (4, DAY1), (9, DAY2), (10, DAY2)]:
            _score(numeric_label, {"value": value}, project=project, created_at=day)
        result = _result(
            _get(auth_client, project, label_id=str(numeric_label.id), bins=5)
        )
        dist = result["distribution"]
        assert dist["kind"] == "numeric"
        assert dist["n"] == 4
        assert dist["mean"] == pytest.approx(6.25)
        assert dist["min"] == 2 and dist["max"] == 10
        assert [b["count"] for b in dist["buckets"]] == [0, 1, 1, 0, 2]
        assert dist["buckets"][0]["lower"] == 0
        assert dist["buckets"][-1]["upper"] == 10
        assert [(p["date"], p["n"], p["mean"]) for p in result["trend"]] == [
            ("2026-11-01", 2, 3.0),
            ("2026-11-02", 2, 9.5),
        ]

    def test_categorical_distribution_counts(
        self, auth_client, project, category_label, thumbs_label
    ):
        _score(category_label, {"selected": ["pass"]}, project=project)
        _score(category_label, {"selected": ["pass"]}, project=project)
        _score(category_label, {"selected": ["fail"]}, project=project)
        dist = _result(_get(auth_client, project, label_id=str(category_label.id)))[
            "distribution"
        ]
        assert dist["kind"] == "categorical"
        assert dist["n"] == 3
        assert dist["categories"] == [
            {"value": "pass", "count": 2},
            {"value": "fail", "count": 1},
        ]

        _score(thumbs_label, {"value": "up"}, project=project)
        _score(thumbs_label, {"value": True}, project=project)
        _score(thumbs_label, {"value": "down"}, project=project, created_at=DAY2)
        result = _result(_get(auth_client, project, label_id=str(thumbs_label.id)))
        assert result["distribution"]["categories"] == [
            {"value": "up", "count": 2},
            {"value": "down", "count": 1},
        ]
        assert result["trend"][0]["ratios"] == [
            {"value": "up", "ratio": 1.0},
            {"value": "down", "ratio": 0.0},
        ]

    def test_numeric_agreement_on_shared_traces(
        self, auth_client, project, numeric_label, numeric_label_b
    ):
        xs, ys = [1, 2, 3, 4, 5], [2, 1, 4, 3, 5]
        for x, y in zip(xs, ys, strict=True):
            trace_id = uuid.uuid4()
            _score(numeric_label, {"value": x}, project=project, trace_id=trace_id)
            _score(numeric_label_b, {"value": y}, project=project, trace_id=trace_id)
        # Scored by only one of the two: not part of the comparison.
        _score(numeric_label, {"value": 10}, project=project)
        _score(numeric_label_b, {"value": 0}, project=project)

        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(numeric_label_b.id),
            )
        )["agreement"]
        assert agreement["kind"] == "numeric"
        assert agreement["status"] == "ok"
        assert agreement["n"] == 5
        assert agreement["pearson"] == pytest.approx(0.8)
        assert agreement["spearman"] == pytest.approx(0.8)
        assert agreement["kappa"] is None
        assert sorted((p["x"], p["y"]) for p in agreement["points"]) == sorted(
            zip(xs, ys, strict=True)
        )

    def test_agreement_uses_per_trace_mean_and_span_scores(
        self, auth_client, project, numeric_label, numeric_label_b, user
    ):
        other = User.objects.create_user(
            email=f"second-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Second",
            organization=project.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        pairs = []
        for i in range(3):
            trace_id = uuid.uuid4()
            # Two annotators on one trace: the trace's value is their mean.
            _score(
                numeric_label,
                {"value": i},
                project=project,
                trace_id=trace_id,
                annotator=user,
            )
            _score(
                numeric_label,
                {"value": i + 2},
                project=project,
                trace_id=trace_id,
                annotator=other,
            )
            _score(
                numeric_label_b, {"value": i * 2}, project=project, trace_id=trace_id
            )
            pairs.append((i + 1.0, i * 2.0))
        for i in range(3, 6):
            # Span scores carry no trace id (Score.clean()); they pair with
            # the other score on the same span.
            span_id = f"span-{uuid.uuid4().hex[:12]}"
            for value, annotator in ((i, user), (i + 2, other)):
                _score(
                    numeric_label,
                    {"value": value},
                    project=project,
                    source_type="observation_span",
                    span_id=span_id,
                    annotator=annotator,
                )
            _score(
                numeric_label_b,
                {"value": i * 2},
                project=project,
                source_type="observation_span",
                span_id=span_id,
            )
            pairs.append((i + 1.0, i * 2.0))
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(numeric_label_b.id),
            )
        )["agreement"]
        assert agreement["status"] == "ok"
        assert agreement["n"] == 6
        assert sorted((p["x"], p["y"]) for p in agreement["points"]) == pairs
        assert agreement["pearson"] == pytest.approx(1.0)

    def test_categorical_agreement_kappa_and_confusion_matrix(
        self, auth_client, project, category_label, category_label_b
    ):
        a = ["pass"] * 4 + ["fail"] * 4 + ["pass", "fail"]
        b = ["pass"] * 4 + ["fail"] * 4 + ["fail", "pass"]
        for left, right in zip(a, b, strict=True):
            trace_id = uuid.uuid4()
            _score(
                category_label, {"selected": [left]}, project=project, trace_id=trace_id
            )
            _score(
                category_label_b,
                {"selected": [right]},
                project=project,
                trace_id=trace_id,
            )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(category_label.id),
                compare_label_id=str(category_label_b.id),
            )
        )["agreement"]
        assert agreement["kind"] == "categorical"
        assert agreement["status"] == "ok"
        assert agreement["n"] == 10
        assert agreement["kappa"] == pytest.approx(0.6)
        assert agreement["accuracy"] == pytest.approx(0.8)
        assert agreement["labels"] == ["fail", "pass"]
        assert agreement["matrix"] == [[4, 1], [1, 4]]
        assert agreement["pearson"] is None

    def test_insufficient_overlap(
        self, auth_client, project, numeric_label, numeric_label_b
    ):
        for x in range(3):
            trace_id = uuid.uuid4()
            _score(numeric_label, {"value": x}, project=project, trace_id=trace_id)
            _score(numeric_label_b, {"value": x}, project=project, trace_id=trace_id)
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(numeric_label_b.id),
            )
        )["agreement"]
        assert agreement["status"] == "insufficient_overlap"
        assert agreement["n"] == 3
        assert agreement["min_overlap"] == score_analytics.MIN_OVERLAP
        assert agreement["pearson"] is None
        assert agreement["spearman"] is None
        assert agreement["kappa"] is None

    def test_numeric_vs_categorical_is_incompatible(
        self, auth_client, project, numeric_label, category_label
    ):
        trace_id = uuid.uuid4()
        _score(numeric_label, {"value": 1}, project=project, trace_id=trace_id)
        _score(
            category_label, {"selected": ["pass"]}, project=project, trace_id=trace_id
        )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(category_label.id),
            )
        )["agreement"]
        assert agreement["status"] == "incompatible"
        assert agreement["kappa"] is None and agreement["pearson"] is None

    def test_same_label_comparison_rejected(self, auth_client, project, numeric_label):
        response = _get(
            auth_client,
            project,
            label_id=str(numeric_label.id),
            compare_label_id=str(numeric_label.id),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_date_range_excludes_outside_scores(
        self, auth_client, project, numeric_label
    ):
        _score(numeric_label, {"value": 1}, project=project, created_at=DAY1)
        _score(
            numeric_label,
            {"value": 9},
            project=project,
            created_at=DAY1 - timedelta(days=30),
        )
        _score(
            numeric_label,
            {"value": 9},
            project=project,
            created_at=DAY1 + timedelta(days=30),
        )
        dist = _result(_get(auth_client, project, label_id=str(numeric_label.id)))[
            "distribution"
        ]
        assert dist["n"] == 1
        assert dist["mean"] == 1.0

    def test_invalid_date_ranges_rejected(self, auth_client, project):
        reversed_window = auth_client.get(
            URL,
            {
                "project_id": str(project.id),
                "start_date": "2026-11-05T00:00:00Z",
                "end_date": "2026-11-01T00:00:00Z",
            },
        )
        assert reversed_window.status_code == status.HTTP_400_BAD_REQUEST
        too_long = auth_client.get(
            URL,
            {
                "project_id": str(project.id),
                "start_date": "2020-01-01T00:00:00Z",
                "end_date": "2026-11-01T00:00:00Z",
            },
        )
        assert too_long.status_code == status.HTTP_400_BAD_REQUEST

    def test_score_source_filter(self, auth_client, project, numeric_label):
        _score(numeric_label, {"value": 2}, project=project)
        _score(
            numeric_label,
            {"value": 8},
            project=project,
            score_source=ScoreSource.API.value,
        )
        dist = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                score_source="api",
            )
        )["distribution"]
        assert dist["n"] == 1
        assert dist["mean"] == 8.0

    def test_scores_of_other_projects_are_excluded(
        self, auth_client, project, organization, workspace, numeric_label
    ):
        other_project = Project.objects.create(
            name="Other Project Same Org",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        _score(numeric_label, {"value": 1}, project=project)
        _score(
            numeric_label,
            {"value": 7},
            project=project,
            tracer_project_id=other_project.id,
        )
        dist = _result(_get(auth_client, project, label_id=str(numeric_label.id)))[
            "distribution"
        ]
        assert dist["n"] == 1

    def test_other_organizations_project_and_label_not_found(
        self, auth_client, project, numeric_label
    ):
        other_org = Organization.objects.create(name="Other Org")
        other_owner = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name="Other WS",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_owner,
        )
        other_project = Project.no_workspace_objects.create(
            name="Other Org Project",
            organization=other_org,
            workspace=other_ws,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        other_label = AnnotationsLabels.no_workspace_objects.create(
            name="foreign",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 5, "step_size": 1, "display_type": "slider"},
            organization=other_org,
            workspace=other_ws,
            project=other_project,
        )
        assert _get(auth_client, other_project).status_code == 404
        # A label of another project in the same organization is not this
        # project's score name.
        sibling = Project.objects.create(
            name="Sibling",
            organization=project.organization,
            workspace=project.workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        sibling_label = _label(
            project.organization,
            project.workspace,
            sibling,
            "sibling-score",
            AnnotationTypeChoices.NUMERIC.value,
            {"min": 0, "max": 5, "step_size": 1, "display_type": "slider"},
        )
        response = _get(auth_client, project, label_id=str(sibling_label.id))
        assert response.status_code == 404
        response = _get(auth_client, project, label_id=str(other_label.id))
        assert response.status_code == 404
        # A score row naming this project from another organization is ignored.
        _score(
            numeric_label,
            {"value": 5},
            project=project,
            organization=other_org,
        )
        dist = _result(_get(auth_client, project, label_id=str(numeric_label.id)))[
            "distribution"
        ]
        assert dist["n"] == 0

    def test_read_bound_fails_closed(self, project, numeric_label, monkeypatch):
        """Never statistics over a silently cut sample: the caller hears of
        the bound, and the page (test_score_page) says from when it counts."""
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 2)
        for value in range(3):
            _score(numeric_label, {"value": value}, project=project)
        with pytest.raises(
            score_analytics.ScoreAnalyticsReadBoundExceeded, match="narrow"
        ):
            score_analytics.score_analytics(
                project,
                project.organization,
                start=DAY1 - timedelta(days=1),
                end=DAY1 + timedelta(days=1),
                label=numeric_label,
            )

    def test_answers_given_at_one_instant_over_the_bound_are_refused(
        self, auth_client, project, numeric_label, monkeypatch
    ):
        """There is no later instant to count from."""
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_ROWS", 2)
        for value in range(3):
            _score(numeric_label, {"value": value}, project=project)
        response = _get(auth_client, project, label_id=str(numeric_label.id))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "too_many_scores"

    def test_tenant_filter_is_the_shared_helper(self):
        # The read once took this name via getattr with a pass-through
        # fallback; the helper was missing, so the filter never applied.
        assert (
            score_analytics.scores_in_their_own_organization
            is annotation_queue_helpers.scores_in_their_own_organization
        )

    def test_score_from_another_organizations_queue_is_excluded(
        self, auth_client, project, numeric_label
    ):
        """A score naming this project but provenanced through a queue item
        of another organization's project is left out."""
        other_org = Organization.objects.create(name="Other Org Queue")
        other_owner = User.objects.create_user(
            email=f"other-q-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name="Other Queue WS",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_owner,
        )
        other_project = Project.no_workspace_objects.create(
            name="Other Org Queue Project",
            organization=other_org,
            workspace=other_ws,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        other_queue = AnnotationQueue.no_workspace_objects.create(
            name="foreign-queue",
            organization=other_org,
            workspace=other_ws,
            project=other_project,
        )
        trace_id = uuid.uuid4()
        # QueueItem.trace has no DB constraint (CH-resident traces).
        foreign_item = QueueItem.no_workspace_objects.create(
            queue=other_queue,
            source_type="trace",
            trace_id=trace_id,
            organization=other_org,
            workspace=other_ws,
            project=other_project,
        )
        _score(numeric_label, {"value": 1}, project=project)
        foreign = _score(numeric_label, {"value": 9}, project=project)
        Score.all_objects.filter(pk=foreign.pk).update(queue_item=foreign_item)

        dist = _result(_get(auth_client, project, label_id=str(numeric_label.id)))[
            "distribution"
        ]
        assert dist["n"] == 1
        assert dist["mean"] == 1.0

    def test_unauthenticated(self, api_client, project):
        response = api_client.get(URL, {"project_id": str(project.id), **WINDOW})
        assert response.status_code in (401, 403)


# ── review r2: span pairing, bounded name list, truncation, bad data ───────


@pytest.fixture
def star_label(organization, workspace, project):
    return _label(
        organization,
        workspace,
        project,
        "stars",
        AnnotationTypeChoices.STAR.value,
        {"no_of_stars": 5},
    )


class TestScoreAnalyticsReviewR2:
    def test_span_scores_pair_by_span_with_trace_locator(
        self, auth_client, project, numeric_label, numeric_label_b, user
    ):
        """Two scores on the same 10 spans carrying the same trace locator are
        compared span by span."""
        shared_trace = uuid.uuid4()
        for i in range(10):
            span_id = f"span-{uuid.uuid4().hex[:12]}"
            for label, value in ((numeric_label, i), (numeric_label_b, i * 3)):
                _score(
                    label,
                    {"value": value},
                    project=project,
                    annotator=user,
                    source_type="observation_span",
                    span_id=span_id,
                    trace_id=shared_trace,
                )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(numeric_label_b.id),
            )
        )["agreement"]
        assert agreement["status"] == "ok"
        assert agreement["n"] == 10
        assert agreement["pearson"] == pytest.approx(1.0)
        point = agreement["points"][0]
        # The trace says where the span is opened; it is not what pairs them.
        assert point["trace_id"] == str(shared_trace)
        assert point["span_id"].startswith("span-")

    def test_spans_of_one_trace_are_not_merged(
        self, auth_client, project, numeric_label, numeric_label_b, user
    ):
        """5 traces x 2 spans with opposing values agree per span (n=10)."""
        for _ in range(5):
            trace_id = uuid.uuid4()
            for val in (1, 9):
                span_id = f"span-{uuid.uuid4().hex[:12]}"
                for label in (numeric_label, numeric_label_b):
                    _score(
                        label,
                        {"value": val},
                        project=project,
                        annotator=user,
                        source_type="observation_span",
                        span_id=span_id,
                        trace_id=trace_id,
                    )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(numeric_label_b.id),
            )
        )["agreement"]
        assert agreement["status"] == "ok"
        assert agreement["n"] == 10
        assert agreement["pearson"] == pytest.approx(1.0)
        assert agreement["spearman"] == pytest.approx(1.0)
        assert all(p["span_id"] is not None for p in agreement["points"])

    def test_categorical_span_ties_do_not_drop_traces(
        self, auth_client, project, category_label, category_label_b, user
    ):
        """Opposite choices on two spans of one trace pair per span, not tie."""
        for _ in range(5):
            trace_id = uuid.uuid4()
            for choice in ("pass", "fail"):
                span_id = f"span-{uuid.uuid4().hex[:12]}"
                for label in (category_label, category_label_b):
                    _score(
                        label,
                        {"selected": [choice]},
                        project=project,
                        annotator=user,
                        source_type="observation_span",
                        span_id=span_id,
                        trace_id=trace_id,
                    )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(category_label.id),
                compare_label_id=str(category_label_b.id),
            )
        )["agreement"]
        assert agreement["status"] == "ok"
        assert agreement["n"] == 10
        assert agreement["kappa"] == pytest.approx(1.0)

    def test_trace_and_span_pairings_do_not_mix(
        self, auth_client, project, numeric_label, numeric_label_b
    ):
        """A trace score and a span score never pair with each other, even
        when the span score carries the same trace_id locator."""
        for i in range(5):
            trace_id = uuid.uuid4()
            _score(numeric_label, {"value": i}, project=project, trace_id=trace_id)
            _score(
                numeric_label_b,
                {"value": i},
                project=project,
                source_type="observation_span",
                span_id=str(trace_id),
                trace_id=trace_id,
            )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(numeric_label.id),
                compare_label_id=str(numeric_label_b.id),
            )
        )["agreement"]
        assert agreement["n"] == 0
        assert agreement["status"] == "insufficient_overlap"

    def test_score_name_list_is_an_exists_per_label(
        self, project, organization, workspace, numeric_label
    ):
        """The name list must not semi-join every score of the project
        (``label_id IN (SELECT ...)``); each label is an EXISTS probe."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        sibling = Project.objects.create(
            name="Sibling scored here",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        foreign_label = _label(
            organization,
            workspace,
            sibling,
            "borrowed",
            AnnotationTypeChoices.NUMERIC.value,
            {"min": 0, "max": 5, "step_size": 1, "display_type": "slider"},
        )
        _score(foreign_label, {"value": 1}, project=project)
        with CaptureQueriesContext(connection) as ctx:
            labels, truncated = score_analytics.project_labels(project, organization)
        assert {label.name for label in labels} == {"helpfulness", "borrowed"}
        assert truncated is False
        assert len(ctx.captured_queries) == 1
        sql = ctx.captured_queries[0]["sql"].upper()
        assert "EXISTS" in sql
        assert '"LABEL_ID" FROM' not in sql
        # The probe is correlated to the label row.
        assert '"LABEL_ID" = (' in sql

    def test_score_names_over_the_cap_are_flagged_truncated(
        self, auth_client, project, numeric_label, numeric_label_b, monkeypatch
    ):
        monkeypatch.setattr(score_analytics, "SCORE_ANALYTICS_MAX_LABELS", 1)
        result = _result(_get(auth_client, project))
        assert len(result["labels"]) == 1
        assert result["labels_truncated"] is True

    def test_score_names_under_the_cap_are_not_truncated(
        self, auth_client, project, numeric_label
    ):
        assert _result(_get(auth_client, project))["labels_truncated"] is False

    def test_categories_over_the_cap_are_flagged_truncated(
        self, auth_client, project, category_label, monkeypatch
    ):
        monkeypatch.setattr(score_analytics, "MAX_CATEGORIES", 1)
        _score(category_label, {"selected": ["pass"]}, project=project)
        _score(category_label, {"selected": ["fail"]}, project=project)
        dist = _result(_get(auth_client, project, label_id=str(category_label.id)))[
            "distribution"
        ]
        assert dist["categories"] == [{"value": "pass", "count": 1}]
        assert dist["categories_truncated"] is True

    def test_categories_under_the_cap_are_not_truncated(
        self, auth_client, project, category_label
    ):
        _score(category_label, {"selected": ["pass"]}, project=project)
        dist = _result(_get(auth_client, project, label_id=str(category_label.id)))[
            "distribution"
        ]
        assert dist["categories_truncated"] is False

    def test_non_finite_span_is_refused_not_500(
        self, auth_client, project, numeric_label
    ):
        # Each value is finite, but max - min overflows to inf.
        _score(numeric_label, {"value": -1.5e308}, project=project)
        _score(numeric_label, {"value": 1.5e308}, project=project)
        response = _get(auth_client, project, label_id=str(numeric_label.id))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_histogram_rejects_non_finite_span(self):
        with pytest.raises(score_analytics.ScoreAnalyticsInvalidData):
            numeric_histogram([-1.5e308, 1.5e308], bins=10)

    def test_star_histogram_is_clamped_to_configured_stars(
        self, auth_client, project, star_label
    ):
        for rating in (1, 5, 5, 1000):
            _score(star_label, {"rating": rating}, project=project)
        dist = _result(_get(auth_client, project, label_id=str(star_label.id)))[
            "distribution"
        ]
        assert [b["lower"] for b in dist["buckets"]] == [1, 2, 3, 4, 5]
        assert [b["count"] for b in dist["buckets"]] == [1, 0, 0, 0, 2]

    def test_star_histogram_pure_clamp(self):
        buckets = score_analytics.star_histogram([1, 3, 10**4], 5)
        assert len(buckets) == 5

    def test_thumbs_and_categorical_are_not_comparable(
        self, auth_client, project, thumbs_label, category_label
    ):
        for _ in range(6):
            trace_id = uuid.uuid4()
            _score(thumbs_label, {"value": "up"}, project=project, trace_id=trace_id)
            _score(
                category_label,
                {"selected": ["pass"]},
                project=project,
                trace_id=trace_id,
            )
        agreement = _result(
            _get(
                auth_client,
                project,
                label_id=str(thumbs_label.id),
                compare_label_id=str(category_label.id),
            )
        )["agreement"]
        assert agreement["status"] == "incompatible"
        assert agreement["kappa"] is None

    def test_histogram_rejects_span_whose_scaled_index_overflows(self):
        # hi - lo is finite, but (value - lo) * bins is not.
        with pytest.raises(score_analytics.ScoreAnalyticsInvalidData):
            numeric_histogram([0, 1e308], bins=10)

    def test_overflowing_histogram_is_400_not_500(
        self, auth_client, project, numeric_label
    ):
        _score(numeric_label, {"value": 0}, project=project)
        _score(numeric_label, {"value": 1e308}, project=project)
        response = _get(auth_client, project, label_id=str(numeric_label.id))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_item_whose_mean_overflows_is_left_out_of_agreement(
        self, auth_client, project, numeric_label, numeric_label_b, user
    ):
        second = User.objects.create_user(
            email=f"third-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Third",
            organization=project.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        for i in range(5):
            trace_id = uuid.uuid4()
            _score(numeric_label, {"value": i}, project=project, trace_id=trace_id)
            _score(numeric_label_b, {"value": i}, project=project, trace_id=trace_id)
        # Two 1e308 answers on one trace: their mean overflows.
        trace_id = uuid.uuid4()
        _score(numeric_label, {"value": 1}, project=project, trace_id=trace_id)
        for annotator in (user, second):
            _score(
                numeric_label_b,
                {"value": 1e308},
                project=project,
                trace_id=trace_id,
                annotator=annotator,
            )
        response = _get(
            auth_client,
            project,
            label_id=str(numeric_label.id),
            compare_label_id=str(numeric_label_b.id),
        )
        assert response.status_code == status.HTTP_200_OK
        agreement = _result(response)["agreement"]
        assert agreement["status"] == "ok"
        assert agreement["n"] == 5
        assert agreement["pearson"] == pytest.approx(1.0)
