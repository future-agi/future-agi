"""Tenant, workspace, split and version scoping of dataset eval and prompt stats."""

import uuid
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.run_prompt import RunPrompter
from model_hub.views.eval_runner import DatasetEvalStatsView
from tfc.constants.roles import OrganizationRoles
from tfc.utils.functions import get_eval_stats, get_score_stats

User = get_user_model()


def _create_org_user_dataset(suffix: str):
    org = Organization.objects.create(name=f"EvalStatsOrg-{suffix}")
    ws = Workspace.objects.create(
        name=f"EvalStatsWS-{suffix}",
        organization=org,
        is_default=True,
    )
    user = User.objects.create_user(
        email=f"evalstats-{suffix}@example.com",
        password="testpassword123",
        organization=org,
    )
    OrganizationMembership.objects.create(
        user=user, organization=org, role=OrganizationRoles.ADMIN
    )
    WorkspaceMembership.objects.create(
        user=user, workspace=ws, role=OrganizationRoles.WORKSPACE_ADMIN
    )
    dataset = Dataset.objects.create(
        name=f"EvalStatsDataset-{suffix}",
        organization=org,
        workspace=ws,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    template = EvalTemplate.objects.create(
        name=f"eval-stats-template-{suffix}",
        organization=org,
        workspace=ws,
        owner=OwnerChoices.USER.value,
        config={},
    )
    metric = UserEvalMetric.objects.create(
        name=f"EvalStatsMetric-{suffix}",
        organization=org,
        workspace=ws,
        dataset=dataset,
        template=template,
        config={"mapping": {}},
        user=user,
    )
    col = Column.objects.create(
        name="ScoreCol",
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=col,
        value="0.9",
        status=CellStatus.PASS.value,
    )
    return org, ws, user, dataset, template, metric


@pytest.mark.django_db
class TestDatasetEvalStatsScope:
    def test_cross_org_caller_gets_404_and_sql_never_runs(self):
        _, _, _, dataset_a, _, _ = _create_org_user_dataset("org-a")
        _, ws_b, user_b, _, _, _ = _create_org_user_dataset("org-b")

        client = APIClient()
        client.force_authenticate(user=user_b)

        with patch(
            "model_hub.views.eval_runner.get_eval_stats",
            return_value={"result": []},
        ) as mock_stats:
            response = client.get(
                f"/model-hub/dataset/{dataset_a.id}/eval-stats/",
                HTTP_X_WORKSPACE_ID=str(ws_b.id),
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_stats.assert_not_called()

    def test_cross_workspace_caller_gets_404(self):
        org_a, _, user_a, dataset_a, _, _ = _create_org_user_dataset("ws-a")
        ws_b = Workspace.objects.create(
            name="EvalStatsWS-other",
            organization=org_a,
            is_default=False,
        )
        WorkspaceMembership.objects.create(
            user=user_a,
            workspace=ws_b,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )

        factory = APIRequestFactory()
        request = factory.get(
            f"/model-hub/dataset/{dataset_a.id}/eval-stats/",
            HTTP_X_WORKSPACE_ID=str(ws_b.id),
        )
        force_authenticate(request, user=user_a)
        request.organization = org_a
        request.workspace = ws_b

        with patch(
            "model_hub.views.eval_runner.get_eval_stats",
            return_value={"result": []},
        ) as mock_stats:
            response = DatasetEvalStatsView.as_view()(
                request, dataset_id=str(dataset_a.id)
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_stats.assert_not_called()

    def test_no_workspace_non_admin_caller_gets_404(self):
        org_a, _, _, dataset_a, _, _ = _create_org_user_dataset("nows-a")
        member_user = User.objects.create_user(
            email="evalstats-nows-member@example.com",
            password="testpassword123",
            organization=org_a,
        )

        client = APIClient()
        client.force_authenticate(user=member_user)

        with patch(
            "model_hub.views.eval_runner.get_eval_stats", return_value={"result": []}
        ) as mock_stats:
            response = client.get(f"/model-hub/dataset/{dataset_a.id}/eval-stats/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_stats.assert_not_called()

    def test_sql_query_handler_filters_by_organization_id(self):
        org_a, _, _, dataset_a, template_a, metric_a = _create_org_user_dataset("sql-a")
        org_b = Organization.objects.create(name="EvalStatsOrg-sql-b")

        own_stats = get_score_stats(
            template_a,
            str(dataset_a.id),
            user_eval_metric_ids=[str(metric_a.id)],
            organization_id=str(org_a.id),
        )
        other_stats = get_score_stats(
            template_a,
            str(dataset_a.id),
            user_eval_metric_ids=[str(metric_a.id)],
            organization_id=str(org_b.id),
        )
        assert len(own_stats["result"]) == 1
        assert other_stats["result"] == []

    @pytest.mark.parametrize(
        ("config", "choices", "value"),
        [
            ({"output": "Pass/Fail"}, [], "Passed"),
            ({"output": "score"}, [], "0.9"),
            ({"output": "choices"}, ["good", "bad"], '["good"]'),
            ({"output": "choices"}, ["0", "1"], '["1"]'),
        ],
        ids=["pass-fail", "score", "choices", "numeric-choices"],
    )
    def test_an_empty_row_selection_is_not_the_whole_dataset(
        self, config, choices, value
    ):
        org, _, _, dataset, template, _ = _create_org_user_dataset("empty-rows")
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
            config=config, choices=choices
        )
        template.refresh_from_db()
        Cell.objects.filter(dataset=dataset).update(value=value)

        every_row = get_eval_stats(
            template, str(dataset.id), row_ids=None, organization_id=org.id
        )
        no_rows = get_eval_stats(
            template, str(dataset.id), row_ids=[], organization_id=org.id
        )

        assert len(every_row["result"]) == 1
        assert no_rows["result"] == []
        assert no_rows["output_type"] == every_row["output_type"]


EVAL_STATS = "eval-stats"
PROMPT_STATS = "run-prompt-stats"


def _stats(client, dataset, endpoint, **params):
    return client.get(f"/model-hub/dataset/{dataset.id}/{endpoint}/", params)


def _result(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _split(dataset, name, rows=()):
    split = DatasetSplit.objects.create(dataset=dataset, name=name)
    DatasetSplitMembership.objects.bulk_create(
        [DatasetSplitMembership(split=split, row=row) for row in rows]
    )
    return split


@pytest.fixture
def scored_dataset(organization, workspace, user, monkeypatch):
    """A dataset of four rows. Its eval passes the first two and fails the
    others; its prompt used 100 tokens on each of the first two and 300 on each
    of the others."""
    monkeypatch.setattr(
        "tfc.utils.functions.run_prompt_cells_cost", lambda *_a, **_kw: 0.0
    )
    dataset = Dataset.objects.create(
        name="Scoped stats", organization=organization, workspace=workspace, user=user
    )
    template = EvalTemplate.objects.create(
        name=f"scoped-stats-{uuid.uuid4().hex[:8]}",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    metric = UserEvalMetric.objects.create(
        name="Correct",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template,
        config={"mapping": {}},
        user=user,
    )
    prompter = RunPrompter.objects.create(
        name="Answer",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        model="gpt-5-mini",
    )
    eval_column, prompt_column = (
        Column.objects.create(
            name=source.name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=source_type.value,
            source_id=str(source.id),
        )
        for source, source_type in (
            (metric, SourceChoices.EVALUATION),
            (prompter, SourceChoices.RUN_PROMPT),
        )
    )
    rows = [Row.objects.create(dataset=dataset, order=order) for order in range(4)]
    for order, row in enumerate(rows):
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=eval_column,
            value="Passed" if order < 2 else "Failed",
            status=CellStatus.PASS.value,
        )
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=prompt_column,
            value="answer",
            status=CellStatus.PASS.value,
            prompt_tokens=60 if order < 2 else 200,
            completion_tokens=40 if order < 2 else 100,
        )
    return dataset, rows


class TestSummarySplits:
    """The Summary tab's split filter covers its eval and prompt numbers."""

    # The view reads each template's stats on its own thread and connection.
    @pytest.mark.django_db(transaction=True)
    def test_eval_stats_cover_the_selected_splits(self, auth_client, scored_dataset):
        dataset, rows = scored_dataset
        failing = _split(dataset, "failing", rows[2:])
        overlapping = _split(dataset, "overlapping", rows[1:3])

        def counts(**params):
            (template,) = _result(_stats(auth_client, dataset, EVAL_STATS, **params))
            (metric,) = template["result"]
            return metric["total_cells"], metric["output"]["pass_count"]

        assert counts() == (4, 2)
        assert counts(split_ids=str(failing.id)) == (2, 0)
        # Rows 1, 2 and 3: a row in both splits counts once.
        assert counts(split_ids=f"{failing.id},{overlapping.id}") == (3, 1)

    @pytest.mark.django_db(transaction=True)
    def test_eval_stats_of_an_empty_split_have_no_results(
        self, auth_client, scored_dataset
    ):
        dataset, _ = scored_dataset
        empty = _split(dataset, "empty")

        (template,) = _result(
            _stats(auth_client, dataset, EVAL_STATS, split_ids=str(empty.id))
        )

        assert template["result"] == []
        assert template["total_pass_rate"] is None

    @pytest.mark.django_db
    def test_prompt_stats_cover_the_selected_splits(self, auth_client, scored_dataset):
        dataset, rows = scored_dataset
        long_answers = _split(dataset, "long", rows[2:])
        empty = _split(dataset, "empty")

        def tokens(**params):
            stats = _result(_stats(auth_client, dataset, PROMPT_STATS, **params))
            (prompt,) = stats["prompts"]
            return stats["avg_tokens"], prompt["total_token"]

        assert tokens() == (200, 200)
        assert tokens(split_ids=str(long_answers.id)) == (300, 300)
        assert tokens(split_ids=str(empty.id)) == (0, 0)


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", [EVAL_STATS, PROMPT_STATS])
class TestSummaryScopeRefusals:
    @pytest.mark.parametrize("selector", ["id", "number"])
    def test_a_saved_version_has_no_stats_of_its_own(
        self, auth_client, scored_dataset, endpoint, selector
    ):
        dataset, _ = scored_dataset
        version = DatasetVersion.no_workspace_objects.create(dataset=dataset)

        response = _stats(
            auth_client,
            dataset,
            endpoint,
            version=str(version.id) if selector == "id" else "1",
        )

        assert response.status_code == status.HTTP_409_CONFLICT, response.content

    def test_an_unknown_version_is_not_found(
        self, auth_client, scored_dataset, endpoint
    ):
        dataset, _ = scored_dataset

        response = _stats(auth_client, dataset, endpoint, version=str(uuid.uuid4()))

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content

    def test_a_split_of_another_dataset_is_not_found(
        self, auth_client, scored_dataset, endpoint
    ):
        dataset, _ = scored_dataset
        other = Dataset.objects.create(
            name="Other", organization=dataset.organization, workspace=dataset.workspace
        )

        response = _stats(
            auth_client, dataset, endpoint, split_ids=str(_split(other, "outside").id)
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content

    @pytest.mark.parametrize(
        "params", [{"split_ids": ""}, {"split_ids": "x"}, {"version": "0"}]
    )
    def test_a_malformed_scope_is_rejected(
        self, auth_client, scored_dataset, endpoint, params
    ):
        dataset, _ = scored_dataset

        response = _stats(auth_client, dataset, endpoint, **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
