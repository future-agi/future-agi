"""PG16 route, tenancy isolation, and standard error-envelope tests for dataset/eval run APIs."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.key_scopes import SCOPE_EVALUATIONS_RUN
from accounts.models import Organization, OrgApiKey, Workspace
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.version_evaluations import VersionEvaluation
from model_hub.services.experiment_submit import ExecutionKeyConflict
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailReadUnavailable


def _assert_error_envelope(
    data: dict,
    *,
    expected_code: str | None = None,
    expected_type: str | None = None,
) -> None:
    assert data.get("status") is False, data
    for key in ("type", "code", "detail", "message", "error", "result"):
        assert key in data, (key, data)
    assert isinstance(data["detail"], str) and data["detail"], data
    assert data["message"] == data["detail"], data
    assert data["error"] == data["detail"], data
    if expected_code is not None:
        assert data["code"] == expected_code, data
    if expected_type is not None:
        assert data["type"] == expected_type, data


def _make_tenancy_fixture() -> SimpleNamespace:
    org_a = Organization.objects.create(name=f"runs-org-a-{uuid.uuid4().hex[:8]}")
    ws_a1 = Workspace.objects.create(
        name=f"runs-ws-a1-{uuid.uuid4().hex[:8]}",
        organization=org_a,
        is_active=True,
    )
    ws_a2 = Workspace.objects.create(
        name=f"runs-ws-a2-{uuid.uuid4().hex[:8]}",
        organization=org_a,
        is_active=True,
    )
    owner_a1 = _make_workspace_user(
        org_a,
        ws_a1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.ADMIN,
        prefix="runs-owner-a1",
    )
    viewer_a1 = _make_workspace_user(
        org_a,
        ws_a1,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.VIEWER,
        prefix="runs-viewer-a1",
    )
    member_a2 = _make_workspace_user(
        org_a,
        ws_a2,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.ADMIN,
        prefix="runs-member-a2",
    )

    org_b = Organization.objects.create(name=f"runs-org-b-{uuid.uuid4().hex[:8]}")
    ws_b1 = Workspace.objects.create(
        name=f"runs-ws-b1-{uuid.uuid4().hex[:8]}",
        organization=org_b,
        is_active=True,
    )
    outsider_b = _make_workspace_user(
        org_b,
        ws_b1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.ADMIN,
        prefix="runs-outsider-b",
    )

    dataset = Dataset.no_workspace_objects.create(
        name="runs-ds-a1",
        organization=org_a,
        workspace=ws_a1,
    )
    col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source="OTHERS",
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="runs-exp-a1",
        dataset=dataset,
    )
    run = ExperimentRun.no_workspace_objects.create(
        experiment=experiment,
        dataset_version=version,
    )
    project_a1 = Project.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a1,
        name=f"proj-a1-{uuid.uuid4().hex[:6]}",
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    project_a2 = Project.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a2,
        name=f"proj-a2-{uuid.uuid4().hex[:6]}",
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    return SimpleNamespace(
        org_a=org_a,
        ws_a1=ws_a1,
        ws_a2=ws_a2,
        org_b=org_b,
        ws_b1=ws_b1,
        owner_a1=owner_a1,
        viewer_a1=viewer_a1,
        member_a2=member_a2,
        outsider_b=outsider_b,
        dataset=dataset,
        row=row,
        version=version,
        experiment=experiment,
        run=run,
        project_a1=project_a1,
        project_a2=project_a2,
    )


def _quick_test_body(row_id: uuid.UUID) -> dict:
    return {
        "row_id": str(row_id),
        "trials": 1,
        "config": {
            "kind": "http",
            "http": {
                "url": "https://api.example.com/run",
                "method": "POST",
            },
            "variable_mapping": {},
        },
    }


def _iterate_body(parent_run_id: uuid.UUID) -> dict:
    return {
        "parent_run_id": str(parent_run_id),
        "kind": "iteration",
        "scope": {"type": "all"},
        "trials": 1,
        "carry_over": False,
        "changes": [{"axis": "model", "field": "id", "value": "gpt-4o-mini"}],
    }


def _scoped_api_key_client(
    *,
    user,
    organization: Organization,
    workspace: Workspace,
) -> tuple[APIClient, OrgApiKey]:
    raw_api_key = f"fi_test_{uuid.uuid4().hex}"
    raw_secret_key = f"fi_sec_{uuid.uuid4().hex}"
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
        name=f"ve-key-{uuid.uuid4().hex[:6]}",
        api_key=raw_api_key,
        secret_key=raw_secret_key,
        enabled=True,
        scope=SCOPE_EVALUATIONS_RUN,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=raw_api_key,
        HTTP_X_SECRET_KEY=raw_secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client, key


@pytest.mark.django_db
def test_quick_tests_route_tenancy_and_error_envelopes() -> None:
    fx = _make_tenancy_fixture()
    url = f"/model-hub/datasets/{fx.dataset.id}/quick-tests/"
    body = _quick_test_body(fx.row.id)

    # Cross-workspace (same org) and cross-org must 404.
    ws2_client = _jwt_client(fx.member_a2, fx.org_a, fx.ws_a2)
    assert ws2_client.post(url, data=body, format="json").status_code == 404

    outsider_client = _jwt_client(fx.outsider_b, fx.org_b, fx.ws_b1)
    assert outsider_client.post(url, data=body, format="json").status_code == 404

    # Workspace viewer must be refused with 403.
    viewer_client = _jwt_client(fx.viewer_a1, fx.org_a, fx.ws_a1)
    assert viewer_client.post(url, data=body, format="json").status_code == 403

    owner_client = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)

    # 1. ATOMIC_REQUESTS refusal uses common error envelope.
    conn = transaction.get_connection()
    with patch.dict(conn.settings_dict, {"ATOMIC_REQUESTS": True}):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 503
    _assert_error_envelope(
        resp.json(),
        expected_type="service_unavailable",
        expected_code="service_unavailable",
    )

    # 2. ExecutionKeyConflict during stage_quick_test uses common error envelope.
    with (
        patch(
            "model_hub.views.dataset_quick_tests._resolve_target",
            return_value={"kind": "http", "entry": {}},
        ),
        patch(
            "model_hub.views.dataset_quick_tests.live_row",
            return_value=fx.row,
        ),
        patch(
            "model_hub.views.dataset_quick_tests.stage_quick_test",
            side_effect=ExecutionKeyConflict("Execution key already in use."),
        ),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 409
    _assert_error_envelope(
        resp.json(), expected_type="conflict", expected_code="conflict"
    )

    # 3. ExecutionKeyConflict during admit_submission uses common error envelope.
    staged = (fx.experiment, {"admission_id": "adm-1"}, str(fx.run.id))
    with (
        patch(
            "model_hub.views.dataset_quick_tests._resolve_target",
            return_value={"kind": "http", "entry": {}},
        ),
        patch(
            "model_hub.views.dataset_quick_tests.live_row",
            return_value=fx.row,
        ),
        patch(
            "model_hub.views.dataset_quick_tests.stage_quick_test",
            return_value=staged,
        ),
        patch(
            "model_hub.views.dataset_quick_tests.admit_submission",
            side_effect=ExecutionKeyConflict("Duplicate execution key."),
        ),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 409
    _assert_error_envelope(
        resp.json(), expected_type="conflict", expected_code="conflict"
    )

    # 4. Unconfirmed admission uses common error envelope and preserves run_id + code.
    with (
        patch(
            "model_hub.views.dataset_quick_tests._resolve_target",
            return_value={"kind": "http", "entry": {}},
        ),
        patch(
            "model_hub.views.dataset_quick_tests.live_row",
            return_value=fx.row,
        ),
        patch(
            "model_hub.views.dataset_quick_tests.stage_quick_test",
            return_value=staged,
        ),
        patch(
            "model_hub.views.dataset_quick_tests.admit_submission",
            side_effect=RuntimeError("temporal unavailable"),
        ),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 503
    payload = resp.json()
    _assert_error_envelope(
        payload,
        expected_type="service_unavailable",
        expected_code="experiment_admission_unconfirmed",
    )
    assert payload["run_id"] == str(fx.run.id)

    # 5. Happy path returns 202.
    with (
        patch(
            "model_hub.views.dataset_quick_tests._resolve_target",
            return_value={"kind": "http", "entry": {}},
        ),
        patch(
            "model_hub.views.dataset_quick_tests.live_row",
            return_value=fx.row,
        ),
        patch(
            "model_hub.views.dataset_quick_tests.stage_quick_test",
            return_value=staged,
        ),
        patch("model_hub.views.dataset_quick_tests.admit_submission"),
        patch("model_hub.views.dataset_quick_tests.retire_old_quick_tests"),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 202
    assert resp.json() == {
        "status": True,
        "result": {"run_id": str(fx.run.id), "experiment_id": str(fx.experiment.id)},
    }


@pytest.mark.django_db
def test_trace_runs_and_run_traces_routes_tenancy() -> None:
    fx = _make_tenancy_fixture()
    trace_runs_url = f"/model-hub/datasets/{fx.dataset.id}/trace-runs/"
    body = {
        "dataset_version_id": str(fx.version.id),
        "project_id": str(fx.project_a1.id),
        "preview": True,
    }

    # Cross-workspace & cross-org dataset access must 404.
    ws2_client = _jwt_client(fx.member_a2, fx.org_a, fx.ws_a2)
    assert ws2_client.post(trace_runs_url, data=body, format="json").status_code == 404

    outsider_client = _jwt_client(fx.outsider_b, fx.org_b, fx.ws_b1)
    assert (
        outsider_client.post(trace_runs_url, data=body, format="json").status_code
        == 404
    )

    # Viewer must be refused with 403.
    viewer_client = _jwt_client(fx.viewer_a1, fx.org_a, fx.ws_a1)
    assert (
        viewer_client.post(trace_runs_url, data=body, format="json").status_code == 403
    )

    # Own workspace with a project belonging to another workspace in the same org must 404.
    owner_client = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)
    cross_ws_project_body = {
        "dataset_version_id": str(fx.version.id),
        "project_id": str(fx.project_a2.id),
        "preview": True,
    }
    assert (
        owner_client.post(
            trace_runs_url, data=cross_ws_project_body, format="json"
        ).status_code
        == 404
    )

    # Experiment run traces route enforces cross-workspace & cross-org 404 and returns 200 for own workspace.
    run_traces_url = f"/model-hub/experiment-runs/{fx.run.id}/traces/"
    assert ws2_client.get(run_traces_url).status_code == 404
    assert outsider_client.get(run_traces_url).status_code == 404

    fake_page = SimpleNamespace(
        traces=[],
        not_joined=[],
        items_with_trace=0,
        limit=50,
        offset=0,
        has_more=False,
    )
    with patch(
        "model_hub.views.experiment_run_traces.list_run_traces",
        return_value=fake_page,
    ):
        resp = owner_client.get(run_traces_url)
    assert resp.status_code == 200
    assert resp.json()["result"]["run_id"] == str(fx.run.id)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("code", "advice"),
    [
        # The same read meets the same limit again: only a smaller one helps.
        ("read_budget_exceeded", "Choose a shorter time window or add a filter"),
        ("clickhouse_query_failed", "Please retry"),
    ],
)
def test_trace_runs_unfinished_read_says_what_would_help(
    code: str, advice: str
) -> None:
    fx = _make_tenancy_fixture()
    owner_client = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)

    with patch(
        "model_hub.services.trace_run_source.read_and_match",
        side_effect=TraceDetailReadUnavailable(code),
    ):
        resp = owner_client.post(
            f"/model-hub/datasets/{fx.dataset.id}/trace-runs/",
            data={
                "dataset_version_id": str(fx.version.id),
                "project_id": str(fx.project_a1.id),
                "preview": True,
            },
            format="json",
        )

    assert resp.status_code == 503
    _assert_error_envelope(resp.json(), expected_code="service_unavailable")
    assert advice in resp.json()["detail"]


@pytest.mark.django_db
def test_result_reviews_route_tenancy_and_viewer_guard() -> None:
    fx = _make_tenancy_fixture()
    url = f"/model-hub/datasets/{fx.dataset.id}/result-reviews/"

    owner_client = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)
    resp = owner_client.get(url)
    assert resp.status_code == 200
    assert resp.json()["status"] is True
    assert resp.json()["result"]["modes"] == ["rubric", "pairwise"]

    # Cross-workspace (same org) and cross-org must 404 on both GET and POST.
    ws2_client = _jwt_client(fx.member_a2, fx.org_a, fx.ws_a2)
    assert ws2_client.get(url).status_code == 404
    assert ws2_client.post(url, data={}, format="json").status_code == 404

    outsider_client = _jwt_client(fx.outsider_b, fx.org_b, fx.ws_b1)
    assert outsider_client.get(url).status_code == 404
    assert outsider_client.post(url, data={}, format="json").status_code == 404

    # Viewer can read capabilities but cannot create a review (403).
    viewer_client = _jwt_client(fx.viewer_a1, fx.org_a, fx.ws_a1)
    assert viewer_client.get(url).status_code == 200
    post_body = {
        "mode": "rubric",
        "run_id": str(fx.run.id),
        "example_ids": [str(uuid.uuid4())],
        "label_ids": [str(uuid.uuid4())],
        "name": "viewer-attempt",
    }
    assert viewer_client.post(url, data=post_body, format="json").status_code == 403


@pytest.mark.django_db
def test_version_evaluations_routes_tenancy_and_error_envelopes() -> None:
    fx = _make_tenancy_fixture()
    eval_id = f"ev-{uuid.uuid4().hex[:10]}"
    VersionEvaluation.objects.create(
        organization=fx.org_a,
        workspace=fx.ws_a1,
        evaluation_id=eval_id,
        status="queued",
        request_digest="a" * 64,
        target={"agentId": "agent-1", "version": "1", "definitionDigest": "d" * 64},
        dataset_ref={
            "source": "dsx",
            "datasetId": str(fx.dataset.id),
            "datasetVersion": str(fx.version.id),
        },
        evaluators=[{"templateId": str(uuid.uuid4()), "version": 1}],
        dataset_version=fx.version,
        dataset_content_hash=fx.version.content_hash,
        evaluator_digest="c" * 64,
        endpoint_url="https://agent.example.com/invoke",
        credential_expires_at=timezone.now() + timedelta(minutes=30),
    )

    detail_url = f"/model-hub/version-evaluations/{eval_id}/"
    verdicts_url = f"/model-hub/version-evaluations/{eval_id}/verdicts/"
    cancel_url = f"/model-hub/version-evaluations/{eval_id}/cancel/"
    origin_url = "/model-hub/version-evaluations/endpoint-origin/"

    # Plain JWT without opt-in evaluations:run API key scope is refused with 403.
    jwt_owner = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)
    assert jwt_owner.get(detail_url).status_code == 403

    owner_client, _ = _scoped_api_key_client(
        user=fx.owner_a1, organization=fx.org_a, workspace=fx.ws_a1
    )
    ws2_client, _ = _scoped_api_key_client(
        user=fx.member_a2, organization=fx.org_a, workspace=fx.ws_a2
    )
    outsider_client, _ = _scoped_api_key_client(
        user=fx.outsider_b, organization=fx.org_b, workspace=fx.ws_b1
    )

    # Own-workspace detail read succeeds.
    resp = owner_client.get(detail_url)
    assert resp.status_code == 200
    assert resp.json()["evaluationId"] == eval_id

    # Non-terminal verdicts returns 409 with standard error envelope.
    resp = owner_client.get(verdicts_url)
    assert resp.status_code == 409
    _assert_error_envelope(
        resp.json(), expected_type="conflict", expected_code="not_terminal"
    )

    # Cross-workspace (same org) and cross-org return 404 with standard error envelope.
    for isolated_client in (ws2_client, outsider_client):
        for method, target_url in (
            ("get", detail_url),
            ("get", verdicts_url),
            ("post", cancel_url),
        ):
            resp = getattr(isolated_client, method)(target_url, data={}, format="json")
            assert resp.status_code == 404, (method, target_url, resp.status_code)
            _assert_error_envelope(
                resp.json(),
                expected_type="not_found",
                expected_code="not_found",
            )

    # Non-admin member cannot read/write endpoint-origin (403 standard envelope).
    resp = ws2_client.get(origin_url)
    assert resp.status_code == 403
    _assert_error_envelope(
        resp.json(), expected_type="permission_error", expected_code="scope"
    )

    # Admin refused loopback origin returns 400 with standard error envelope.
    resp = owner_client.put(
        origin_url, data={"origin": "http://127.0.0.1:8080"}, format="json"
    )
    assert resp.status_code == 400
    _assert_error_envelope(
        resp.json(),
        expected_type="validation_error",
        expected_code="endpoint_origin",
    )

    # Admin valid HTTPS origin succeeds and reads back.
    with patch(
        "tfc.utils.outbound_destination._resolve",
        return_value=["93.184.216.34"],
    ):
        resp = owner_client.put(
            origin_url,
            data={"origin": "https://agent.example.com"},
            format="json",
        )
    assert resp.status_code == 200
    assert resp.json()["origin"] == "https://agent.example.com"
    read_back = owner_client.get(origin_url)
    assert read_back.status_code == 200
    assert read_back.json()["origin"] == "https://agent.example.com"


@pytest.mark.django_db
def test_experiment_iterate_tenancy_and_error_envelopes() -> None:
    fx = _make_tenancy_fixture()
    url = f"/model-hub/experiments/v2/{fx.experiment.id}/runs/"
    body = _iterate_body(fx.run.id)

    # Cross-workspace & cross-org must 404.
    ws2_client = _jwt_client(fx.member_a2, fx.org_a, fx.ws_a2)
    assert ws2_client.post(url, data=body, format="json").status_code == 404

    outsider_client = _jwt_client(fx.outsider_b, fx.org_b, fx.ws_b1)
    assert outsider_client.post(url, data=body, format="json").status_code == 404

    owner_client = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)

    # 1. ATOMIC_REQUESTS refusal uses common error envelope.
    conn = transaction.get_connection()
    with patch.dict(conn.settings_dict, {"ATOMIC_REQUESTS": True}):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 503
    _assert_error_envelope(
        resp.json(),
        expected_type="service_unavailable",
        expected_code="service_unavailable",
    )

    # 2. ExecutionKeyConflict during stage_iteration uses common error envelope.
    with patch(
        "model_hub.views.experiment_iterate.stage_iteration",
        side_effect=ExecutionKeyConflict("Conflict staging iteration."),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 409
    _assert_error_envelope(
        resp.json(), expected_type="conflict", expected_code="conflict"
    )

    # 3. ExecutionKeyConflict during admit_submission uses common error envelope.
    with (
        patch(
            "model_hub.views.experiment_iterate.stage_iteration",
            return_value=({"admission_id": "adm-iter-1"}, fx.run),
        ) as staged,
        patch(
            "model_hub.views.experiment_iterate.admit_submission",
            side_effect=ExecutionKeyConflict("Conflict admitting iteration."),
        ),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 409
    # The run is created by the person who asks, not the experiment's creator.
    assert staged.call_args.kwargs["actor"] == fx.owner_a1
    _assert_error_envelope(
        resp.json(), expected_type="conflict", expected_code="conflict"
    )

    # 4. Unconfirmed admission uses common error envelope and preserves run_id + code.
    with (
        patch(
            "model_hub.views.experiment_iterate.stage_iteration",
            return_value=({"admission_id": "adm-iter-2"}, fx.run),
        ),
        patch(
            "model_hub.views.experiment_iterate.admit_submission",
            side_effect=RuntimeError("admission timeout"),
        ),
    ):
        resp = owner_client.post(url, data=body, format="json")
    assert resp.status_code == 503
    payload = resp.json()
    _assert_error_envelope(
        payload,
        expected_type="service_unavailable",
        expected_code="experiment_admission_unconfirmed",
    )
    assert payload["run_id"] == str(fx.run.id)


@pytest.mark.django_db
def test_experiment_run_control_tenancy_and_error_envelope() -> None:
    fx = _make_tenancy_fixture()
    url = f"/model-hub/experiments/v2/{fx.experiment.id}/run-control/"

    ws2_client = _jwt_client(fx.member_a2, fx.org_a, fx.ws_a2)
    assert ws2_client.get(url).status_code == 404

    outsider_client = _jwt_client(fx.outsider_b, fx.org_b, fx.ws_b1)
    assert outsider_client.get(url).status_code == 404

    owner_client = _jwt_client(fx.owner_a1, fx.org_a, fx.ws_a1)
    with patch(
        "model_hub.views.experiment_run_control.run_control",
        side_effect=RuntimeError("temporal offline"),
    ):
        resp = owner_client.get(url)
    assert resp.status_code == 503
    payload = resp.json()
    _assert_error_envelope(
        payload,
        expected_type="service_unavailable",
        expected_code="service_unavailable",
    )
    assert payload["message"] == "Run control is temporarily unavailable."
