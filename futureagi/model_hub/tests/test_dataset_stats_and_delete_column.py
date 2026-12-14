"""Regression tests for dataset analytics error codes, timing units, score 403, and delete-column 404."""

import uuid

import pytest
from django.contrib.auth import get_user_model

from accounts.models.organization_membership import OrganizationMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import DataTypeChoices, QueueItemSourceType, SourceChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.run_prompt import RunPrompter
from model_hub.models.score import Score
from tfc.constants.roles import OrganizationRoles
from tfc.utils.functions import get_prompt_stats

pytestmark = pytest.mark.django_db
User = get_user_model()


def _make_dataset(organization, workspace, user, name="ds"):
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
    )


def test_run_prompt_stats_returns_500_on_unexpected_error_and_null_when_untimed(
    auth_client, organization, workspace, user, monkeypatch
):
    dataset = _make_dataset(organization, workspace, user, name="stats-ds")
    url = f"/model-hub/dataset/{dataset.id}/run-prompt-stats/"

    resp = auth_client.get(f"{url}?prompt_ids={uuid.uuid4()}")
    assert resp.status_code == 200, resp.content
    assert resp.json()["result"]["avg_time"] is None

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected stats db failure")

    monkeypatch.setattr("model_hub.views.run_prompt.get_prompt_stats", boom)
    err_resp = auth_client.get(url)
    assert err_resp.status_code == 500, err_resp.content


def test_get_prompt_stats_reconciles_legacy_seconds_and_excludes_untimed_cells(
    organization, workspace, user, monkeypatch
):
    monkeypatch.setattr(
        "tfc.utils.functions.calculate_total_cost",
        lambda *_a, **_kw: {"total_cost": 0.01},
    )
    dataset = _make_dataset(organization, workspace, user, name="timing-ds")
    rp = RunPrompter.objects.create(
        name="Prompt A",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        model="gpt-5-mini",
    )
    col = Column.objects.create(
        name="Prompt A",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(rp.id),
    )
    r1 = Row.objects.create(dataset=dataset, order=1)
    r2 = Row.objects.create(dataset=dataset, order=2)
    r3 = Row.objects.create(dataset=dataset, order=3)

    c1 = Cell.objects.create(dataset=dataset, row=r1, column=col, response_time=None)
    stats_none = get_prompt_stats([rp], dataset.id)
    assert stats_none["avg_time"] is None

    c1.response_time = 1.5
    c1.save(update_fields=["response_time"])
    Cell.objects.create(dataset=dataset, row=r2, column=col, response_time=2500.0)
    Cell.objects.create(dataset=dataset, row=r3, column=col, response_time=None)

    stats = get_prompt_stats([rp], dataset.id)
    assert stats["avg_time"] == 2000.0


def test_eval_stats_and_annotation_summary_return_500_on_unexpected_error(
    auth_client, organization, workspace, user, monkeypatch
):
    dataset = _make_dataset(organization, workspace, user, name="err-ds")

    # The stats view reads the dataset's metrics through no_workspace_objects.
    monkeypatch.setattr(
        "model_hub.views.eval_runner.UserEvalMetric.no_workspace_objects.filter",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("eval stats boom")),
    )
    eval_resp = auth_client.get(f"/model-hub/dataset/{dataset.id}/eval-stats/")
    assert eval_resp.status_code == 500, eval_resp.content

    monkeypatch.setattr(
        "model_hub.views.develop_annotations.AnnotationSummaryView.nan_to_none",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("annot db boom")),
    )
    annot_resp = auth_client.get(f"/model-hub/dataset/{dataset.id}/annotation-summary/")
    assert annot_resp.status_code == 500, annot_resp.content


def test_delete_column_returns_404_for_unknown_or_cross_dataset_column(
    auth_client, organization, workspace, user
):
    ds_a = _make_dataset(organization, workspace, user, name="ds-a")
    ds_b = _make_dataset(organization, workspace, user, name="ds-b")
    col_b = Column.objects.create(
        name="Other Col",
        dataset=ds_b,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )

    unknown_resp = auth_client.delete(
        f"/model-hub/develops/{ds_a.id}/delete_column/{uuid.uuid4()}/"
    )
    assert unknown_resp.status_code == 404, unknown_resp.content

    cross_resp = auth_client.delete(
        f"/model-hub/develops/{ds_a.id}/delete_column/{col_b.id}/"
    )
    assert cross_resp.status_code == 404, cross_resp.content
    assert Column.objects.filter(id=col_b.id, deleted=False).exists()


def test_non_owner_score_delete_returns_403(organization, workspace, user):
    other_member = User.objects.create_user(
        email=f"nonowner-{uuid.uuid4().hex[:8]}@example.com",
        password="TestPassword123!",
        organization=organization,
    )
    OrganizationMembership.objects.get_or_create(
        user=other_member,
        organization=organization,
        defaults={"role": OrganizationRoles.MEMBER},
    )
    ds = _make_dataset(organization, workspace, user, name="score-ds")
    row = Row.objects.create(dataset=ds, order=1)
    label = AnnotationsLabels.objects.create(
        name="quality",
        organization=organization,
        workspace=workspace,
        type="numeric",
    )
    score = Score.objects.create(
        organization=organization,
        workspace=workspace,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        label=label,
        value={"score": 0.9},
        annotator=user,
    )

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other_member)
    client.set_workspace(workspace)
    try:
        resp = client.delete(f"/model-hub/scores/{score.id}/")
    finally:
        client.stop_workspace_injection()
    assert resp.status_code == 403, resp.content
    score.refresh_from_db()
    assert score.deleted is False
