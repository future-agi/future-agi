"""TH-8704: read-only judge-vs-human agreement report."""

import uuid
from collections import namedtuple
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    FeedbackSourceChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, Feedback, UserEvalMetric
from model_hub.utils.annotation_queue_helpers import _cohens_kappa
from model_hub.utils.judge_agreement import (
    confusion,
    normalize_human,
    normalize_judge,
    parse_cell_value,
    slice_pairs,
)

ENTITLEMENT_TARGET = "ee.usage.services.entitlements.Entitlements.check_feature"
FeatCheck = namedtuple("FeatCheck", ["allowed", "reason"])


def _url(template_id):
    return f"/model-hub/eval-templates/{template_id}/judge-agreement/"


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestNormalisers:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ('["A", "B"]', ["A", "B"]),
            ("['A']", ["A"]),
            ("Passed", "Passed"),
            ("0.5", 0.5),
            ("true", True),
            (None, None),
        ],
    )
    def test_parse_cell_value(self, raw, expected):
        assert parse_cell_value(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Passed", "pass"),
            ("passed", "pass"),
            ("FAILED", "fail"),
            ("true", "pass"),
            (False, "fail"),
            ("maybe", None),
            (None, None),
        ],
    )
    def test_pass_fail_case_insensitive(self, raw, expected):
        assert normalize_judge(raw, "pass_fail") == expected
        assert normalize_human(raw, "pass_fail") == expected

    def test_score_bins_at_threshold(self):
        assert normalize_judge("0.8", "score", 0.5) == "pass"
        assert normalize_judge(0.5, "score", 0.5) == "pass"
        assert normalize_human("0.2", "score", 0.5) == "fail"
        assert normalize_judge("n/a", "score", 0.5) is None
        assert normalize_judge(float("nan"), "score", 0.5) is None
        assert normalize_judge(5, "score", 0.5) == "pass"  # clamped to 1.0
        assert normalize_human("failed", "score", 0.5) == "fail"

    def test_single_choice(self):
        assert normalize_judge('["A"]', "choice") == "A"
        assert normalize_human("A", "choice") == "A"
        assert normalize_judge('["A", "B"]', "choice") is None
        assert normalize_judge("[]", "choice") is None

    def test_multi_choice_is_order_insensitive(self):
        left = normalize_judge('["B", "A"]', "multi_choice")
        right = normalize_human("['A', 'B']", "multi_choice")
        assert left == right is not None
        scored = '{"score": 0.5, "choices": ["B", "A"]}'
        assert normalize_judge(scored, "multi_choice") == right
        assert left != normalize_human('["A"]', "multi_choice")


@pytest.mark.unit
class TestConfusion:
    PAIRS = (
        [("pass", "pass")] * 3
        + [("pass", "fail")]
        + [("fail", "fail")] * 2
        + [("fail", "pass")] * 2
    )

    def test_accuracy_kappa_and_grid(self):
        stats = confusion(self.PAIRS, ("pass", "fail"))
        assert stats["n"] == 8
        assert stats["accuracy"] == pytest.approx(0.625)
        assert stats["cohens_kappa"] == pytest.approx(0.25)
        assert stats["categories"] == ["pass", "fail"]
        assert stats["confusion"] == [[3, 1], [2, 2]]

    def test_kappa_parity_with_annotation_helper(self):
        label_map = {
            (index, "judge"): [("judge", judge), ("human", human)]
            for index, (judge, human) in enumerate(self.PAIRS)
        }
        expected = _cohens_kappa(label_map, "judge")
        assert confusion(self.PAIRS)["cohens_kappa"] == pytest.approx(
            expected, abs=1e-4
        )

    def test_kappa_null_when_expected_agreement_is_one(self):
        stats = confusion([("pass", "pass")] * 4, ("pass", "fail"))
        assert stats["accuracy"] == 1.0
        assert stats["cohens_kappa"] is None

    def test_empty_and_detail_off(self):
        empty = confusion([])
        assert empty["n"] == 0
        assert empty["accuracy"] is None
        assert empty["cohens_kappa"] is None
        plain = confusion(self.PAIRS, detail=False)
        assert plain["accuracy"] == pytest.approx(0.625)
        assert plain["cohens_kappa"] is None
        assert plain["confusion"] == []

    def test_slice_pairs_groups_by_key(self):
        rows = [
            {"judge": "pass", "human": "pass", "metric": "m1"},
            {"judge": "pass", "human": "fail", "metric": "m1"},
            {"judge": "fail", "human": "fail", "metric": "m2"},
        ]
        slices = slice_pairs(rows, "metric", ("pass", "fail"))
        assert [(s["key"], s["n"], s["accuracy"]) for s in slices] == [
            ("m1", 2, 0.5),
            ("m2", 1, 1.0),
        ]


# ---------------------------------------------------------------------------
# API tests
# ---------------------------------------------------------------------------


@pytest.fixture
def allow_agreement():
    """Allow has_agreement_metrics so tests are not stopped at the gate."""
    try:
        import ee.usage.services.entitlements  # noqa: F401
    except ImportError:
        yield
        return
    with patch(ENTITLEMENT_TARGET, return_value=FeatCheck(True, "test-allowed")):
        yield


def _make_graph(organization, user, workspace, output="Pass/Fail", **template_extra):
    dataset = Dataset.objects.create(
        name=f"agreement-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    template = EvalTemplate.objects.create(
        name=f"agreement-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": output, "eval_type_id": "test_eval_type"},
        **template_extra,
    )
    metric = UserEvalMetric.objects.create(
        name="agreement metric",
        organization=organization,
        workspace=workspace,
        user=user,
        template=template,
        dataset=dataset,
        config={},
        status=StatusType.COMPLETED.value,
    )
    column = Column.objects.create(
        name="eval",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        status=StatusType.COMPLETED.value,
    )
    return {
        "dataset": dataset,
        "template": template,
        "metric": metric,
        "column": column,
    }


def _add_row(graph, judge_value, cell_status=CellStatus.PASS.value, order=0):
    row = Row.objects.create(dataset=graph["dataset"], order=order)
    cell = Cell.objects.create(
        dataset=graph["dataset"],
        column=graph["column"],
        row=row,
        value=judge_value,
        status=cell_status,
    )
    return row, cell


def _add_feedback(user, workspace, graph, row, value, **overrides):
    fields = {
        "source": FeedbackSourceChoices.DATASET.value,
        "source_id": str(graph["column"].id),
        "user_eval_metric": graph["metric"],
        "eval_template": graph["template"],
        "value": value,
        "user": user,
        "row_id": str(row.id),
        "organization": user.organization,
        "workspace": workspace,
    }
    fields.update(overrides)
    return Feedback.no_workspace_objects.create(**fields)


def _result(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.usefixtures("allow_agreement")
class TestJudgeAgreementApi:
    @pytest.fixture
    def graph(self, user, workspace):
        return _make_graph(user.organization, user, workspace)

    def test_dataset_join_and_overall(self, auth_client, user, workspace, graph):
        for order, (judge, human) in enumerate(
            [("Passed", "passed"), ("Passed", "failed"), ("Failed", "failed")]
        ):
            row, _ = _add_row(graph, judge, order=order)
            _add_feedback(user, workspace, graph, row, human)

        result = _result(auth_client.get(_url(graph["template"].id)))

        assert result["comparable"] is True
        assert result["output_type"] == "pass_fail"
        assert result["n_feedback"] == 3
        assert result["n_pairs"] == 3
        assert result["overall"]["n"] == 3
        assert result["overall"]["accuracy"] == pytest.approx(0.6667, abs=1e-4)
        assert result["overall"]["categories"] == ["pass", "fail"]
        assert result["overall"]["confusion"] == [[1, 1], [0, 1]]
        by_metric = result["slices"]["by_metric"]
        assert [(s["key"], s["n"]) for s in by_metric] == [(str(graph["metric"].id), 3)]
        assert result["slices"]["by_source"][0]["key"] == "dataset"

    @pytest.mark.parametrize("human,accuracy", [("Good", 1.0), ("Bad", 0.0)])
    def test_choice_scores_compare_labels(
        self, auth_client, user, workspace, human, accuracy
    ):
        graph = _make_graph(
            user.organization,
            user,
            workspace,
            output="choices",
            choices=["Good", "Bad"],
            choice_scores={"Good": 0.7, "Bad": 0.0},
        )
        row, _ = _add_row(graph, '{"score": 0.7, "choice": "Good"}')
        _add_feedback(user, workspace, graph, row, human)

        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["overall"]["n"] == 1
        assert result["overall"]["categories"] == sorted({"Good", human})
        assert result["overall"]["accuracy"] == accuracy

    @pytest.mark.parametrize("deleted", ["dataset", "metric"])
    def test_deleted_metric_or_dataset_is_excluded(
        self, auth_client, user, workspace, graph, deleted
    ):
        row, _ = _add_row(graph, "Passed")
        _add_feedback(user, workspace, graph, row, "passed")
        graph[deleted].delete()

        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["n_feedback"] == 0
        assert result["n_pairs"] == 0

    @pytest.mark.parametrize("parent", ["row", "column"])
    def test_cell_with_deleted_parent_is_excluded(
        self, auth_client, user, workspace, graph, parent
    ):
        row, cell = _add_row(graph, "Passed")
        _add_feedback(user, workspace, graph, row, "passed")
        url = _url(graph["template"].id)
        assert _result(auth_client.get(url))["n_pairs"] == 1

        getattr(cell, parent).delete()
        assert Cell.objects.filter(pk=cell.pk).exists()

        result = _result(auth_client.get(url))
        assert result["n_feedback"] == 1
        assert result["n_skipped"]["no_cell"] == 1
        assert result["n_pairs"] == 0
        assert result["overall"]["n"] == 0

    def test_experiment_join_uses_live_snapshot_cell(
        self, auth_client, user, workspace, graph
    ):
        snapshot = Dataset.objects.create(
            name="Agreement snapshot",
            organization=user.organization,
            workspace=workspace,
            source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
        )
        column = Column.objects.create(
            name="Experiment eval",
            dataset=snapshot,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{uuid.uuid4()}-{uuid.uuid4()}-sourceid-{graph['metric'].id}",
        )
        experiment = {**graph, "dataset": snapshot, "column": column}
        row, _ = _add_row(experiment, "Passed")
        _add_feedback(
            user,
            workspace,
            experiment,
            row,
            "passed",
            source=FeedbackSourceChoices.EXPERIMENT.value,
            eval_template=None,
        )

        url = _url(graph["template"].id)
        result = _result(auth_client.get(url))
        assert result["n_pairs"] == 1
        assert result["overall"]["accuracy"] == 1.0
        assert result["slices"]["by_source"][0]["key"] == "experiment"

        snapshot.delete()
        result = _result(auth_client.get(url))
        assert result["n_skipped"]["no_cell"] == 1
        assert result["n_pairs"] == 0

    def test_pre_post_bucketing(self, auth_client, user, workspace, graph):
        row_pre, _ = _add_row(graph, "Passed", order=0)
        row_post, cell_post = _add_row(graph, "Failed", order=1)
        _add_feedback(user, workspace, graph, row_pre, "passed")
        _add_feedback(user, workspace, graph, row_post, "passed")
        # The judge re-ran into the cell after the human reviewed it.
        Cell.no_workspace_objects.filter(pk=cell_post.pk).update(
            updated_at=timezone.now() + timedelta(hours=1)
        )

        headline = _result(auth_client.get(_url(graph["template"].id)))
        assert headline["overall"]["n"] == 1
        assert headline["overall"]["accuracy"] == 1.0
        assert headline["n_pairs"] == 2
        assert headline["n_skipped"]["post"] == 1
        assert [s["key"] for s in headline["slices"]["by_timing"]] == ["pre"]

        with_post = _result(
            auth_client.get(_url(graph["template"].id), {"include_post": "true"})
        )
        assert with_post["overall"]["n"] == 1
        timing = {s["key"]: s for s in with_post["slices"]["by_timing"]}
        assert timing["post"]["n"] == 1
        assert timing["post"]["accuracy"] == 0.0

    def test_cross_org_template_is_404(self, auth_client, user):
        other_org = Organization.objects.create(name="Other Org")
        other_graph = _make_graph(other_org, user, None)
        response = auth_client.get(_url(other_graph["template"].id))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_other_workspace_feedback_is_excluded(
        self, auth_client, user, workspace, graph
    ):
        hidden = Workspace.objects.create(
            name="Hidden Agreement Workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        row_visible, _ = _add_row(graph, "Passed", order=0)
        row_hidden, _ = _add_row(graph, "Passed", order=1)
        _add_feedback(user, workspace, graph, row_visible, "passed")
        _add_feedback(user, hidden, graph, row_hidden, "failed")

        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["n_feedback"] == 1
        assert result["overall"]["n"] == 1
        assert result["overall"]["accuracy"] == 1.0

    def test_tracer_rows_are_excluded(self, auth_client, user, workspace, graph):
        row_dataset, _ = _add_row(graph, "Passed", order=0)
        row_tracer, _ = _add_row(graph, "Passed", order=1)
        _add_feedback(user, workspace, graph, row_dataset, "passed")
        _add_feedback(
            user,
            workspace,
            graph,
            row_tracer,
            "failed",
            source=FeedbackSourceChoices.EXPERIMENT.value,
            custom_eval_config_id=uuid.uuid4(),
        )
        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["n_feedback"] == 1
        assert result["overall"]["n"] == 1

    def test_skip_counts(self, auth_client, user, workspace, graph):
        row_ok, _ = _add_row(graph, "Passed", order=0)
        row_err, _ = _add_row(graph, "", cell_status=CellStatus.ERROR.value, order=1)
        row_nocell = Row.objects.create(dataset=graph["dataset"], order=2)
        row_junk, _ = _add_row(graph, "no idea", order=3)
        _add_feedback(user, workspace, graph, row_ok, "passed")
        _add_feedback(user, workspace, graph, row_err, "passed")
        _add_feedback(user, workspace, graph, row_nocell, "passed")
        _add_feedback(user, workspace, graph, row_junk, "passed")
        _add_feedback(user, workspace, graph, row_ok, "passed", row_id="not-a-uuid")

        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["n_skipped"] == {
            "no_cell": 1,
            "errored_cell": 1,
            "unparseable": 2,
            "post": 0,
        }
        assert result["overall"]["n"] == 1

    def test_other_org_cells_are_not_joined(self, auth_client, user, workspace, graph):
        other_org = Organization.objects.create(name="Other Cell Org")
        foreign = _make_graph(other_org, user, None)
        foreign_row, _ = _add_row(foreign, "Passed")
        _add_feedback(
            user,
            workspace,
            graph,
            foreign_row,
            "passed",
            source_id=str(foreign["column"].id),
        )
        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["n_skipped"]["no_cell"] == 1
        assert result["overall"]["n"] == 0

    def test_latest_feedback_per_user_wins(self, auth_client, user, workspace, graph):
        row, _ = _add_row(graph, "Passed")
        _add_feedback(user, workspace, graph, row, "failed")
        _add_feedback(user, workspace, graph, row, "passed")
        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["overall"]["n"] == 1
        assert result["overall"]["accuracy"] == 1.0

    def test_reason_template_is_not_comparable(self, auth_client, user, workspace):
        graph = _make_graph(user.organization, user, workspace, output="reason")
        result = _result(auth_client.get(_url(graph["template"].id)))
        assert result["comparable"] is False
        assert result["reason_if_not"]
        assert result["overall"] is None

    def test_gate_returns_403_when_not_entitled(self, auth_client, graph):
        pytest.importorskip("ee.usage.services.entitlements")
        with patch(
            ENTITLEMENT_TARGET, return_value=FeatCheck(False, "Plan does not include")
        ):
            response = auth_client.get(_url(graph["template"].id))
        assert response.status_code == status.HTTP_403_FORBIDDEN
