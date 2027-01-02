"""PG16 tests for POST /model-hub/experiments/v2/carry-over-preview/."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connections, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services import experiment_carry_over
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.dataset_version_save import save_version
from model_hub.services.native_run_binding import _digest, native_config_hash
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context


def _make_tenant(prefix: str):
    org = Organization.objects.create(name=f"{prefix} Org")
    user = User.objects.create_user(
        email=f"{prefix.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Admin",
        organization=org,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix} Workspace",
        organization=org,
        is_default=True,
        created_by=user,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={"level": Level.OWNER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={"level": Level.WORKSPACE_ADMIN, "is_active": True},
    )
    return org, workspace, user


def _auth_client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    set_workspace_context(workspace=workspace, organization=user.organization)
    return client


def _setup_carry_over_fixture(org, workspace, user):
    set_workspace_context(workspace=workspace, organization=org)
    dataset = Dataset.objects.create(
        name="Carry Preview Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])
    rows = Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(3)])
    Cell.objects.bulk_create(
        [
            Cell(dataset=dataset, column=col, row=row, value=f"q-{idx}")
            for idx, row in enumerate(rows)
        ]
    )

    class _Req:
        def __init__(self):
            self.user = user
            self.organization = org
            self.workspace = workspace

    req = _Req()
    v1, _ = save_version(
        req,
        dataset.id,
        {
            "base_version_id": None,
            "description": "v1",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(rows[0].id),
                    "column_id": str(col.id),
                    "value": "q-0-v1",
                }
            ],
        },
    )
    v2, _ = save_version(
        req,
        dataset.id,
        {
            "base_version_id": v1.id,
            "description": "v2",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(rows[2].id),
                    "column_id": str(col.id),
                    "value": "q-2-changed",
                }
            ],
        },
    )

    template = PromptTemplate.objects.create(
        name="Carry Prompt",
        organization=org,
        workspace=workspace,
        created_by=user,
    )
    prompt_version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        is_draft=False,
    )

    source_exp = ExperimentsTable.objects.create(
        name="Source Experiment",
        dataset=dataset,
        experiment_type="llm",
        prompt_config=[],
        user=user,
        run_policy={},
    )
    source_snap_ds, _, _ = create_dataset_snapshot(
        dataset, source_exp, native_identity=True, rows_from_version=v1
    )
    source_native_snap = NativeExperimentSnapshot.objects.get(experiment=source_exp)
    edt = ExperimentDatasetTable.objects.create(
        name="Prompt A-gpt-4o-mini",
        experiment=source_exp,
        status=StatusType.COMPLETED.value,
    )
    epc = ExperimentPromptConfig.objects.create(
        experiment_dataset=edt,
        prompt_template=template,
        prompt_version=prompt_version,
        name="Prompt A-gpt-4o-mini",
        model="gpt-4o-mini",
        model_display_name="gpt-4o-mini",
        model_config={},
        model_params={},
        configuration={},
        output_format="string",
        order=0,
    )
    out_col = Column.objects.create(
        name="Prompt A-gpt-4o-mini",
        dataset=source_snap_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(edt.id),
    )
    edt.columns.add(out_col)

    cfg_hash = native_config_hash(epc, prompt=True)
    run = ExperimentRun.objects.create(
        experiment=source_exp,
        dataset_version=v1,
        prompt_version_id=prompt_version.id,
        task_kind="prompt",
        status="completed",
        completed_at=timezone.now(),
        evaluator_versions=[],
        metadata={
            "native_identity": {
                "execution_mode": "prompt",
                "prompt_version_id": str(prompt_version.id),
                "native_config_hash": cfg_hash,
                "policy_hash": _digest({}),
            }
        },
    )
    NativeRunBinding.objects.create(
        run=run,
        snapshot=source_native_snap,
        variant=edt,
        execution_id=uuid.uuid4(),
        native_config_id=epc.id,
        output_column=out_col,
        effective_settings={"trials": 1},
        request_hash=uuid.uuid4().hex,
    )
    links = list(
        NativeExampleBinding.objects.select_related("version_item").filter(
            snapshot=source_native_snap
        )
    )
    for link in links:
        ExperimentRunItem.objects.create(
            run=run,
            example_id=link.version_item.example_id,
            trial_number=1,
            status="completed",
            output={"text": "answer"},
            error=None,
            score_refs=[],
        )

    return dataset, v1, v2, template, prompt_version, source_exp


@pytest.mark.django_db
def test_carry_over_preview_counts_unchanged_rows_without_writing():
    org, workspace, user = _make_tenant("CarryPreview")
    client = _auth_client(user, workspace)
    dataset, v1, v2, template, prompt_version, source_exp = _setup_carry_over_fixture(
        org, workspace, user
    )

    before_experiments = ExperimentsTable.no_workspace_objects.count()
    before_datasets = Dataset.no_workspace_objects.count()
    before_edts = ExperimentDatasetTable.no_workspace_objects.count()

    url = reverse("experiments-v2-carry-over-preview")
    payload = {
        "dataset_id": str(dataset.id),
        "dataset_version_id": str(v2.id),
        "carry_over_from_experiment_id": str(source_exp.id),
        "prompt_config": [
            {
                "name": "Prompt A",
                "prompt_id": str(template.id),
                "prompt_version": str(prompt_version.id),
                "model": "gpt-4o-mini",
            }
        ],
        "user_eval_metrics": [],
    }
    resp = client.post(url, payload, format="json")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    body = resp.json()
    assert body["status"] is True
    carry = body["result"]["carry_over"]
    assert carry["carried"] == 2
    assert carry["to_run"] == 1
    assert len(carry["variants"]) == 1
    assert carry["variants"][0]["carried"] == 2
    assert carry["variants"][0]["to_run"] == 1
    assert carry["variants"][0]["reason"] is None

    # Preview must write nothing to the database.
    assert ExperimentsTable.no_workspace_objects.count() == before_experiments
    assert Dataset.no_workspace_objects.count() == before_datasets
    assert ExperimentDatasetTable.no_workspace_objects.count() == before_edts

    # The current rows hold what v2 holds: two rows are as the source ran them.
    current = {k: v for k, v in payload.items() if k != "dataset_version_id"}
    current_resp = client.post(url, current, format="json")
    assert current_resp.status_code == status.HTTP_200_OK, current_resp.content
    carry = current_resp.json()["result"]["carry_over"]
    assert (carry["carried"], carry["to_run"]) == (2, 1)

    # Previewing against the same version as source refuses with 400 and writes nothing.
    same_version_resp = client.post(
        url, {**payload, "dataset_version_id": str(v1.id)}, format="json"
    )
    assert same_version_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert ExperimentsTable.no_workspace_objects.count() == before_experiments


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scope", ["current rows", "saved version", "picked rows"])
def test_carry_over_preview_holds_nobody_else_up(scope):
    """The count takes seconds on a large dataset. Until it is rolled back,
    everyone else can still lock and change what it reads."""
    org, workspace, user = _make_tenant("CarryLocks")
    client = _auth_client(user, workspace)
    dataset, _, v2, template, prompt_version, source_exp = _setup_carry_over_fixture(
        org, workspace, user
    )
    row_ids = list(Row.objects.filter(dataset=dataset).values_list("id", flat=True))
    payload = {
        "dataset_id": str(dataset.id),
        "carry_over_from_experiment_id": str(source_exp.id),
        "prompt_config": [
            {
                "name": "Prompt A",
                "prompt_id": str(template.id),
                "prompt_version": str(prompt_version.id),
                "model": "gpt-4o-mini",
            }
        ],
        "user_eval_metrics": [],
        **{
            "current rows": {},
            "saved version": {"dataset_version_id": str(v2.id)},
            "picked rows": {"row_ids": [str(row_id) for row_id in row_ids]},
        }[scope],
    }

    def lock_as_another_request():
        try:
            with transaction.atomic():
                return [
                    len(list(found.select_for_update(nowait=True)))
                    for found in (
                        Dataset.no_workspace_objects.filter(id=dataset.id),
                        Row.no_workspace_objects.filter(dataset=dataset),
                        Column.no_workspace_objects.filter(dataset=dataset),
                        ExperimentRun.no_workspace_objects.filter(
                            experiment=source_exp
                        ),
                    )
                ]
        finally:
            connections.close_all()

    locked = []
    plan = experiment_carry_over.plan

    def plan_then_lock(*args, **kwargs):
        counted = plan(*args, **kwargs)
        # Everything is copied and counted, and nothing is rolled back yet.
        with ThreadPoolExecutor(max_workers=1) as worker:
            locked.append(worker.submit(lock_as_another_request).result(timeout=20))
        return counted

    with patch.object(experiment_carry_over, "plan", plan_then_lock):
        response = client.post(
            reverse("experiments-v2-carry-over-preview"), payload, format="json"
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    carry = response.json()["result"]["carry_over"]
    assert (carry["carried"], carry["to_run"]) == (2, 1)
    assert locked == [[1, len(row_ids), 1, 1]]


@pytest.mark.django_db
def test_carry_over_preview_enforces_auth_tenancy_and_strict_schema():
    from rest_framework.test import APIClient

    org_a, ws_a, user_a = _make_tenant("CarryTenantA")
    org_b, ws_b, user_b = _make_tenant("CarryTenantB")
    dataset_a, _, v2_a, template_a, pv_a, source_a = _setup_carry_over_fixture(
        org_a, ws_a, user_a
    )
    url = reverse("experiments-v2-carry-over-preview")
    payload = {
        "dataset_id": str(dataset_a.id),
        "dataset_version_id": str(v2_a.id),
        "carry_over_from_experiment_id": str(source_a.id),
        "prompt_config": [
            {
                "name": "Prompt A",
                "prompt_id": str(template_a.id),
                "prompt_version": str(pv_a.id),
                "model": "gpt-4o-mini",
            }
        ],
        "user_eval_metrics": [],
    }

    # Unauthenticated -> 401
    unauth = APIClient().post(url, payload, format="json")
    assert unauth.status_code == status.HTTP_401_UNAUTHORIZED

    # Cross-org user -> 404 (no leak of dataset or experiment)
    client_b = _auth_client(user_b, ws_b)
    cross_org = client_b.post(url, payload, format="json")
    assert cross_org.status_code == status.HTTP_404_NOT_FOUND

    # Unknown field rejected -> 400
    client_a = _auth_client(user_a, ws_a)
    bad = client_a.post(url, {**payload, "unexpected_field": True}, format="json")
    assert bad.status_code == status.HTTP_400_BAD_REQUEST
