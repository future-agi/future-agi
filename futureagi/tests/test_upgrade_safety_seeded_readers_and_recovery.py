"""Seeded upgrade-safety tests for tolerant readers, legacy scopes, OAuth cache states, and source-build recovery."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_revocation import MCPOAuthAccessRevocation
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAccessToken,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    _access_hash_key,
    _access_token_hash,
    _workspace_and_connection_is_active,
)
from mcp_server.oauth_revocation import (
    connection_is_usable,
    ensure_connection_generation,
)
from mcp_server.oauth_utils import generate_oauth_token
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_template_visibility import (
    visible_eval_template_ids,
    visible_eval_template_q,
)
from model_hub.views.datasets.create import synthetic
from simulate.services.eval_config_edit import visible_eval_template_query
from tests.test_oss_install_hardening import (
    PINNED_TAGS,
    SANDBOX_ENV_EXAMPLE,
    _env_values,
    _installer_sandbox,
    _run_installer,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_org_user_workspaces(suffix: str):
    org = Organization.objects.create(name=f"UpgradeSeed Org {suffix}")
    user = User.objects.create_user(
        email=f"upgradeseed-{suffix}-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name=f"User {suffix}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    default_ws = Workspace.no_workspace_objects.create(
        name=f"Default WS {suffix}",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    secondary_ws = Workspace.no_workspace_objects.create(
        name=f"Secondary WS {suffix}",
        organization=org,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    for ws in (default_ws, secondary_ws):
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            role="Workspace Admin",
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
            organization_membership=org_membership,
        )
    return org, user, default_ws, secondary_ws


def _make_eval_template(
    name: str, *, owner: str, organization, workspace
) -> EvalTemplate:
    tpl = EvalTemplate.no_workspace_objects.create(
        name=f"upg-tpl-{name}-{uuid.uuid4().hex[:8]}",
        description=f"Seeded {name}",
        owner=owner,
        organization=organization,
        workspace=workspace,
        eval_type="code",
        config={
            "required_keys": ["text"],
            "eval_type_id": "Contains",
            "output": "Pass/Fail",
            "config": {},
        },
        eval_tags=["FUNCTION"],
        deleted=False,
    )
    EvalTemplate._base_manager.filter(pk=tpl.pk).update(
        owner=owner,
        organization=organization,
        workspace=workspace,
        deleted=False,
    )
    tpl.refresh_from_db()
    return tpl


# ---------------------------------------------------------------------------
# 1. Synthetic dataset num_rows tolerant reader & version marker
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_synthetic_config_tolerant_reader_handles_legacy_and_batch_shapes():
    """Legacy unversioned, string/missing num_rows, and batch-marked configs normalize safely."""
    org, user, default_ws, _ = _make_org_user_workspaces("syn-reader")
    legacy_config = {
        "dataset": {
            "name": "Legacy Synthetic",
            "description": "Legacy description",
            "objective": "Support",
            "patterns": "Concise",
        },
        "num_rows": "15",
        "columns": [
            {
                "name": "question",
                "data_type": "text",
                "description": "Prompt",
                "property": "short",
            }
        ],
    }
    dataset = Dataset.no_workspace_objects.create(
        name="Legacy Synthetic",
        organization=org,
        workspace=default_ws,
        user=user,
        synthetic_dataset_config=legacy_config,
    )
    for i in range(12):
        Row.no_workspace_objects.create(dataset=dataset, order=i, deleted=False)
    # Soft-deleted rows must never inflate fallback counts.
    Row.no_workspace_objects.create(
        dataset=dataset, order=99, deleted=True, deleted_at=timezone.now()
    )

    factory = APIRequestFactory()
    get_view = synthetic.GetSyntheticDatasetConfigView.as_view()

    # Case A: legacy unversioned string num_rows -> normalized to int + stamped markers
    req: Any = factory.get(f"/model-hub/develops/{dataset.id}/synthetic-config/")
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = default_ws
    resp = get_view(req, dataset_id=dataset.id)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.data["result"]["data"]
    assert data["num_rows"] == 15
    assert data["config_version"] == synthetic.SYNTHETIC_CONFIG_VERSION
    assert data["num_rows_semantics"] == synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    # Stored legacy row is not mutated by GET.
    dataset.refresh_from_db()
    assert isinstance(dataset.synthetic_dataset_config, dict)
    assert "config_version" not in dataset.synthetic_dataset_config

    # Case B: legacy row with missing/None num_rows -> falls back to active Row count (12)
    Dataset._base_manager.filter(pk=dataset.pk).update(
        synthetic_dataset_config={
            "dataset": legacy_config["dataset"],
            "num_rows": None,
            "columns": legacy_config["columns"],
        }
    )
    dataset.refresh_from_db()
    req = factory.get(f"/model-hub/develops/{dataset.id}/synthetic-config/")
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = default_ws
    resp = get_view(req, dataset_id=dataset.id)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.data["result"]["data"]
    assert data["num_rows"] == 12
    assert data["config_version"] == synthetic.SYNTHETIC_CONFIG_VERSION

    # Case C: batch-marked config (num_rows=5 appended to 12 live rows) -> returns total 12
    # and preserves batch_num_rows=5 so round-trip edits do not truncate existing rows.
    Dataset._base_manager.filter(pk=dataset.pk).update(
        synthetic_dataset_config={
            "dataset": legacy_config["dataset"],
            "num_rows": 5,
            "config_version": 2,
            "num_rows_semantics": synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH,
            "columns": legacy_config["columns"],
        }
    )
    dataset.refresh_from_db()
    req = factory.get(f"/model-hub/develops/{dataset.id}/synthetic-config/")
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = default_ws
    resp = get_view(req, dataset_id=dataset.id)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.data["result"]["data"]
    assert data["num_rows"] == 12
    assert data["batch_num_rows"] == 5
    assert data["config_version"] == 2
    assert data["num_rows_semantics"] == synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL

    # Case D: batch-marked config with stale total_num_rows=0 on 12 active rows
    # must never report fewer than the live active row count (12).
    Dataset._base_manager.filter(pk=dataset.pk).update(
        synthetic_dataset_config={
            "dataset": legacy_config["dataset"],
            "num_rows": 5,
            "config_version": 2,
            "num_rows_semantics": synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH,
            "total_num_rows": 0,
            "columns": legacy_config["columns"],
        }
    )
    dataset.refresh_from_db()
    req = factory.get(f"/model-hub/develops/{dataset.id}/synthetic-config/")
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = default_ws
    resp = get_view(req, dataset_id=dataset.id)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.data["result"]["data"]
    assert data["num_rows"] == 12
    assert data["total_num_rows"] == 12
    assert data["batch_num_rows"] == 5
    assert data["config_version"] == 2
    assert data["num_rows_semantics"] == synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    # Stored row remains untouched by read.
    dataset.refresh_from_db()
    assert isinstance(dataset.synthetic_dataset_config, dict)
    assert dataset.synthetic_dataset_config["total_num_rows"] == 0

    # Larger stored total_num_rows (>= active rows) is preserved intact.
    Dataset._base_manager.filter(pk=dataset.pk).update(
        synthetic_dataset_config={
            "dataset": legacy_config["dataset"],
            "num_rows": 5,
            "config_version": 2,
            "num_rows_semantics": synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH,
            "total_num_rows": 20,
            "columns": legacy_config["columns"],
        }
    )
    dataset.refresh_from_db()
    req = factory.get(f"/model-hub/develops/{dataset.id}/synthetic-config/")
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = default_ws
    resp = get_view(req, dataset_id=dataset.id)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.data["result"]["data"]
    assert data["num_rows"] == 20
    assert data["total_num_rows"] == 20
    assert data["batch_num_rows"] == 5


@pytest.mark.django_db
def test_synthetic_get_to_regenerate_put_round_trip_recovers_failed_generation(
    monkeypatch,
):
    """Spreading marker-bearing GET synthetic-config/ into regenerate PUT succeeds while unknown fields still 400."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-upgrade-key")
    org, user, default_ws, _ = _make_org_user_workspaces("syn-regen-rt")
    stored_config = {
        "dataset": {
            "name": "Failed Synthetic Dataset",
            "description": "Retry after failed generation",
            "objective": "Support",
            "patterns": "Concise",
        },
        "num_rows": 5,
        "config_version": 2,
        "num_rows_semantics": synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH,
        "total_num_rows": 0,
        "columns": [
            {
                "name": "question",
                "data_type": "text",
                "description": "Question text",
                "property": "short",
            }
        ],
    }
    dataset = Dataset.no_workspace_objects.create(
        name="Failed Synthetic Dataset",
        organization=org,
        workspace=default_ws,
        user=user,
        synthetic_dataset_config=stored_config,
        dataset_config={
            "synthetic_generation_status": "failed",
            "synthetic_generation_error": "Provider quota exceeded",
        },
    )
    col = Column.no_workspace_objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.column_config = {str(col.id): {"is_visible": True, "is_frozen": None}}
    dataset.save(update_fields=["column_order", "column_config"])
    for i in range(12):
        row = Row.no_workspace_objects.create(dataset=dataset, order=i)
        Cell.no_workspace_objects.create(
            dataset=dataset,
            column=col,
            row=row,
            value=f"prior-{i}",
            status=CellStatus.PASS.value,
        )

    queued_creates = []
    cleared_errors = []
    monkeypatch.setattr(
        synthetic.SyntheticTaskManager,
        "operation_regenerate_key",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        synthetic.SyntheticTaskManager,
        "start_task",
        lambda self, *args, **kwargs: "regen-req-uuid-1",
    )
    monkeypatch.setattr(
        synthetic,
        "clear_synthetic_generation_error",
        lambda ds_id, req_uuid: cleared_errors.append((str(ds_id), req_uuid)),
    )
    monkeypatch.setattr(
        synthetic.create_synthetic_dataset,
        "apply_async",
        lambda *, kwargs, **_options: queued_creates.append(kwargs),
    )

    factory = APIRequestFactory()
    get_view = synthetic.GetSyntheticDatasetConfigView.as_view()
    put_view = synthetic.UpdateSyntheticDatasetConfigView.as_view()

    # Step 1: GET returns normalized config with version/semantics markers.
    get_req: Any = factory.get(f"/model-hub/develops/{dataset.id}/synthetic-config/")
    force_authenticate(get_req, user=user)
    get_req.organization = org
    get_req.workspace = default_ws
    get_resp = get_view(get_req, dataset_id=dataset.id)
    assert get_resp.status_code == status.HTTP_200_OK
    get_payload = get_resp.data["result"]["data"]
    assert get_payload["num_rows"] == 12
    assert get_payload["config_version"] == 2
    assert (
        get_payload["num_rows_semantics"]
        == synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    )

    # Step 2: Unknown fields are still rejected with 400.
    bad_req: Any = factory.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        {**get_payload, "regenerate": True, "unexpected_extra_field": "boom"},
        format="json",
    )
    force_authenticate(bad_req, user=user)
    bad_req.organization = org
    bad_req.workspace = default_ws
    bad_resp = put_view(bad_req, dataset_id=dataset.id)
    assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "unexpected_extra_field" in str(bad_resp.data)
    assert len(queued_creates) == 0

    # Step 3: Exact GET payload spread with regenerate=True succeeds (200 OK).
    regen_req: Any = factory.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        {**get_payload, "regenerate": True},
        format="json",
    )
    force_authenticate(regen_req, user=user)
    regen_req.organization = org
    regen_req.workspace = default_ws
    regen_resp = put_view(regen_req, dataset_id=dataset.id)
    assert regen_resp.status_code == status.HTTP_200_OK
    assert len(queued_creates) == 1
    assert cleared_errors == [(str(dataset.id), "regen-req-uuid-1")]
    queued_validated = queued_creates[0]["validated_data"]
    assert queued_validated["num_rows"] == 12
    assert queued_validated["regenerate"] is True
    for meta_key in (
        "config_version",
        "num_rows_semantics",
        "batch_num_rows",
        "total_num_rows",
    ):
        assert meta_key not in queued_validated

    dataset.refresh_from_db()
    assert isinstance(dataset.synthetic_dataset_config, dict)
    assert dataset.synthetic_dataset_config["num_rows"] == 12
    assert (
        dataset.synthetic_dataset_config["config_version"]
        == synthetic.SYNTHETIC_CONFIG_VERSION
    )
    assert (
        dataset.synthetic_dataset_config["num_rows_semantics"]
        == synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    )
    assert "batch_num_rows" not in dataset.synthetic_dataset_config
    assert "total_num_rows" not in dataset.synthetic_dataset_config
    assert isinstance(dataset.dataset_config, dict)
    assert "synthetic_generation_error" not in dataset.dataset_config
    assert "synthetic_generation_status" not in dataset.dataset_config
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 12
    assert Row._base_manager.filter(dataset=dataset, deleted=True).count() == 12


@pytest.mark.django_db
def test_synthetic_update_stamps_version_marker_on_seeded_legacy_dataset(monkeypatch):
    """Updating a seeded pre-versioned synthetic dataset preserves saved rows and stamps markers."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-upgrade-key")
    org, user, default_ws, _ = _make_org_user_workspaces("syn-update")
    legacy_config = {
        "dataset": {
            "name": "Legacy Update Target",
            "description": "Pre-upgrade dataset",
            "objective": "Support",
            "patterns": "Short",
        },
        "num_rows": 10,
        "columns": [
            {
                "name": "question",
                "data_type": "text",
                "description": "Question text",
                "property": "short",
            }
        ],
    }
    dataset = Dataset.no_workspace_objects.create(
        name="Legacy Update Target",
        organization=org,
        workspace=default_ws,
        user=user,
        synthetic_dataset_config=legacy_config,
    )
    col = Column.no_workspace_objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.column_config = {str(col.id): {"is_visible": True, "is_frozen": None}}
    dataset.save(update_fields=["column_order", "column_config"])
    for i in range(10):
        row = Row.no_workspace_objects.create(dataset=dataset, order=i)
        Cell.no_workspace_objects.create(
            dataset=dataset,
            column=col,
            row=row,
            value=f"saved-{i}",
            status=CellStatus.PASS.value,
        )

    queued_rows = []
    monkeypatch.setattr(
        synthetic.SyntheticTaskManager,
        "operation_regenerate_key",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        synthetic.generate_new_rows,
        "delay",
        lambda *args, **kwargs: queued_rows.append(kwargs),
    )
    monkeypatch.setattr(
        synthetic,
        "log_and_deduct_cost_for_resource_request",
        None,
    )

    payload = {
        "dataset": legacy_config["dataset"],
        "num_rows": 12,
        "columns": legacy_config["columns"],
        "regenerate": False,
    }
    req: Any = APIRequestFactory().put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        payload,
        format="json",
    )
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = default_ws

    resp = synthetic.UpdateSyntheticDatasetConfigView.as_view()(
        req, dataset_id=dataset.id
    )
    assert resp.status_code == status.HTTP_200_OK
    assert len(queued_rows) == 1
    assert len(queued_rows[0]["new_rows_id"]) == 2
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 12

    dataset.refresh_from_db()
    saved_cfg = dataset.synthetic_dataset_config
    assert isinstance(saved_cfg, dict)
    assert saved_cfg["num_rows"] == 12
    assert saved_cfg["config_version"] == synthetic.SYNTHETIC_CONFIG_VERSION
    assert (
        saved_cfg["num_rows_semantics"] == synthetic.SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    )


# ---------------------------------------------------------------------------
# 2. Legacy EvalTemplate visibility shapes (org-NULL w/ ws set + org row w/ NULL ws)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_visible_eval_template_query_preserves_legacy_org_and_null_org_shapes():
    """Seeded legacy EvalTemplate shapes remain intact without cross-tenant leaks."""
    org_a, _, ws_a_default, ws_a_secondary = _make_org_user_workspaces("evalvis-a")
    org_b, _, ws_b_default, _ = _make_org_user_workspaces("evalvis-b")

    t_builtin = _make_eval_template(
        "builtin", owner=OwnerChoices.SYSTEM.value, organization=None, workspace=None
    )
    t_org_null_sys_with_ws = _make_eval_template(
        "org-null-sys-ws",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=ws_a_secondary,
    )
    t_org_null_user_with_ws = _make_eval_template(
        "org-null-user-ws",
        owner=OwnerChoices.USER.value,
        organization=None,
        workspace=ws_a_default,
    )
    t_org_a_null_ws = _make_eval_template(
        "org-a-null-ws",
        owner=OwnerChoices.USER.value,
        organization=org_a,
        workspace=None,
    )
    t_org_a_default_ws = _make_eval_template(
        "org-a-default-ws",
        owner=OwnerChoices.USER.value,
        organization=org_a,
        workspace=ws_a_default,
    )
    t_org_a_secondary_ws = _make_eval_template(
        "org-a-secondary-ws",
        owner=OwnerChoices.USER.value,
        organization=org_a,
        workspace=ws_a_secondary,
    )
    t_org_b_null_ws = _make_eval_template(
        "org-b-null-ws",
        owner=OwnerChoices.USER.value,
        organization=org_b,
        workspace=None,
    )

    seeded_ids = [
        t_builtin.id,
        t_org_null_sys_with_ws.id,
        t_org_null_user_with_ws.id,
        t_org_a_null_ws.id,
        t_org_a_default_ws.id,
        t_org_a_secondary_ws.id,
        t_org_b_null_ws.id,
    ]
    base = EvalTemplate.no_workspace_objects.filter(id__in=seeded_ids, deleted=False)

    # Default workspace sees built-in + own workspace + legacy org row w/ NULL workspace,
    # and NEVER leaks org-NULL rows carrying a workspace or other org's NULL-workspace rows.
    visible_default = set(
        base.filter(visible_eval_template_query(org_a, ws_a_default)).values_list(
            "id", flat=True
        )
    )
    assert visible_default == {
        t_builtin.id,
        t_org_a_default_ws.id,
        t_org_a_null_ws.id,
    }

    # Non-default workspace sees built-in + its own workspace only.
    visible_secondary = set(
        base.filter(visible_eval_template_query(org_a, ws_a_secondary)).values_list(
            "id", flat=True
        )
    )
    assert visible_secondary == {t_builtin.id, t_org_a_secondary_ws.id}

    # Global-workspace caller (workspace=None, has_global_workspace_access=True) keeps
    # access to org rows with NULL workspace and all org workspaces, still excluding org-NULL w/ ws.
    visible_global = visible_eval_template_ids(
        seeded_ids,
        org_a.id,
        None,
        has_global_workspace_access=True,
    )
    assert visible_global == {
        str(t_builtin.id),
        str(t_org_a_null_ws.id),
        str(t_org_a_default_ws.id),
        str(t_org_a_secondary_ws.id),
    }

    # Cross-tenant / mismatched workspace caller sees strictly clean built-ins only.
    visible_cross_tenant = set(
        base.filter(visible_eval_template_query(org_a, ws_b_default)).values_list(
            "id", flat=True
        )
    )
    assert visible_cross_tenant == {t_builtin.id}

    # Direct visible_eval_template_q without organization sees only clean built-ins.
    visible_no_org = set(
        base.filter(visible_eval_template_q(None, None)).values_list("id", flat=True)
    )
    assert visible_no_org == {t_builtin.id}


# ---------------------------------------------------------------------------
# 3. Seeded MCP OAuth upgrade: Redis kept vs Redis flushed
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_mcp_oauth_upgrade_redis_kept_and_redis_flushed():
    """Seeded MCP OAuth tokens behave fail-closed across both kept-Redis and flushed-Redis upgrades."""
    cache.clear()
    org, user, default_ws, _ = _make_org_user_workspaces("mcp-upg")
    api_key = OrgApiKey.objects.create(
        organization=org,
        workspace=default_ws,
        user=user,
        name=f"MCP Upgrade Key {uuid.uuid4().hex[:6]}",
    )
    connection = MCPConnection.objects.create(
        user=user,
        organization=org,
        workspace=default_ws,
        api_key=api_key,
        is_active=True,
    )
    generation = ensure_connection_generation(connection.id, connection=connection)
    provider = FutureAGIOAuthProvider()
    client_id = f"client-{uuid.uuid4().hex[:8]}"
    client = OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl("https://client.example.com/callback")],
    )

    # --- Phase 1: Redis KEPT across upgrade ---
    # 1a. Legacy pre-upgrade access token (missing connection_id & connection_generation)
    #     stored in Redis fails closed on connection check.
    legacy_access, _ = generate_oauth_token(
        user_id=str(user.id),
        org_id=str(org.id),
        workspace_id=str(default_ws.id),
        client_id=client_id,
        scope=["mcp"],
        cache_backed=False,
    )
    legacy_access_record = FutureAGIAccessToken(
        token=legacy_access,
        client_id=client_id,
        scopes=["mcp"],
        expires_at=int(time.time()) + 3600,
        user_id=str(user.id),
        organization_id=str(org.id),
        workspace_id=str(default_ws.id),
        connection_id=None,
        connection_generation=None,
        cache_backed=False,
    )
    cache.set(
        f"{ACCESS_PREFIX}{legacy_access}", legacy_access_record.model_dump(), 3600
    )
    loaded_legacy = asyncio.run(provider.load_access_token(legacy_access))
    assert loaded_legacy is not None
    assert (
        _workspace_and_connection_is_active(
            loaded_legacy.user_id,
            loaded_legacy.organization_id,
            loaded_legacy.workspace_id,
            loaded_legacy.connection_id,
            loaded_legacy.connection_generation,
            loaded_legacy.api_key_id,
        )
        is False
    )

    # 1b. Legacy pre-upgrade refresh token in kept Redis (no connection_id/generation) fails closed.
    legacy_refresh_str = f"legacy-rt-{uuid.uuid4().hex}"
    legacy_refresh = FutureAGIRefreshToken(
        token=legacy_refresh_str,
        client_id=client_id,
        scopes=["mcp"],
        expires_at=int(time.time()) + 3600,
        user_id=str(user.id),
        organization_id=str(org.id),
        workspace_id=str(default_ws.id),
        session_hash=user.get_session_auth_hash(),
        connection_id=None,
        connection_generation=None,
    )
    cache.set(
        f"{REFRESH_PREFIX}{legacy_refresh_str}", legacy_refresh.model_dump(), 3600
    )
    with pytest.raises(TokenError):
        asyncio.run(provider.exchange_refresh_token(client, legacy_refresh, ["mcp"]))

    # 1c. Current cache-backed access token works while Redis is kept and connection is active.
    active_access, _ = generate_oauth_token(
        user_id=str(user.id),
        org_id=str(org.id),
        workspace_id=str(default_ws.id),
        client_id=client_id,
        scope=["mcp"],
        connection_id=str(connection.id),
        connection_generation=generation,
        api_key_id=str(api_key.id),
        cache_backed=True,
    )
    active_record = FutureAGIAccessToken(
        token=active_access,
        client_id=client_id,
        scopes=["mcp"],
        expires_at=int(time.time()) + 3600,
        user_id=str(user.id),
        organization_id=str(org.id),
        workspace_id=str(default_ws.id),
        connection_id=str(connection.id),
        connection_generation=generation,
        api_key_id=str(api_key.id),
        cache_backed=True,
    )
    cache.set(f"{ACCESS_PREFIX}{active_access}", active_record.model_dump(), 3600)
    cache.set(_access_hash_key(_access_token_hash(active_access)), "1", 3600)

    loaded_active = asyncio.run(provider.load_access_token(active_access))
    assert loaded_active is not None
    assert (
        _workspace_and_connection_is_active(
            loaded_active.user_id,
            loaded_active.organization_id,
            loaded_active.workspace_id,
            loaded_active.connection_id,
            loaded_active.connection_generation,
            loaded_active.api_key_id,
        )
        is True
    )

    # --- Phase 2: Redis FLUSHED across upgrade ---
    cache.clear()

    # 2a. Flushing Redis fails closed on cache-backed access tokens (cannot resurrect via decrypt).
    assert asyncio.run(provider.load_access_token(active_access)) is None

    # 2b. Authoritative Postgres revocation record also survives Redis flush.
    MCPOAuthAccessRevocation.revoke(legacy_access)
    cache.clear()
    assert asyncio.run(provider.load_access_token(legacy_access)) is None

    # 2c. Authoritative Postgres MCPConnection stays usable while active after Redis flush,
    #     and immediately becomes unusable when disabled in Postgres even with empty Redis.
    assert (
        connection_is_usable(
            user,
            org,
            default_ws,
            connection_id=str(connection.id),
            require_row=True,
            expected_generation=generation,
            require_generation=True,
            expected_api_key_id=str(api_key.id),
        )
        is True
    )
    connection.is_active = False
    connection.save(update_fields=["is_active"])
    cache.clear()
    assert (
        connection_is_usable(
            user,
            org,
            default_ws,
            connection_id=str(connection.id),
            require_row=True,
            expected_generation=generation,
            require_generation=True,
            expected_api_key_id=str(api_key.id),
        )
        is False
    )


# ---------------------------------------------------------------------------
# 4. Seeded OSS installer forced --from-source build failure & recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "distributed", [False, True], ids=["standalone", "distributed"]
)
def test_seeded_install_forced_source_build_failure_recovers_cleanly(
    tmp_path: Path, distributed: bool
) -> None:
    """Seeded pre-upgrade .env survives forced --from-source build failure and recovers on re-run."""
    script, environment, state = _installer_sandbox(
        tmp_path, CI="1", FAGI_STUB_BUILD="fail"
    )
    repo = script.parents[1]
    env = repo / ".env"

    seeded_secrets = {
        "SECRET_KEY": "seeded-preupgrade-secret-key-keep-me",
        "POSTGRES_PASSWORD": "seeded-preupgrade-pg-password",
        "CLICKHOUSE_PASSWORD": "seeded-preupgrade-ch-password",
    }
    env_lines = [
        SANDBOX_ENV_EXAMPLE.rstrip("\n"),
        "FUTURE_AGI_ANALYTICS=true",
        *(f"{k}={v}" for k, v in seeded_secrets.items()),
        *(f"{k}={v}" for k, v in PINNED_TAGS.items()),
    ]
    env.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    env.chmod(0o644)

    args = ["--from-source", "--skip-user-creation"]
    if distributed:
        args.insert(0, "--distributed")

    # Step 1: Forced build failure leaves pinned tags intact, preserves secrets, hardens mode 0600.
    code, stdout, stderr = _run_installer(script, environment, *args)
    assert code == 1, stdout + stderr
    assert "Building futureagi/future-agi:local failed" in stderr
    assert (env.stat().st_mode & 0o777) == 0o600
    failed_values = _env_values(repo)
    for key, expected in PINNED_TAGS.items():
        assert failed_values[key] == expected, key
    for key, expected in seeded_secrets.items():
        assert failed_values[key] == expected, key
    assert not (state / "pull.argv").exists()

    # Step 2: Recovery re-run with build succeeding writes :local tags while keeping every secret
    #         and keeping .env private (0600).
    recovery_env = dict(environment)
    recovery_env.pop("FAGI_STUB_BUILD", None)
    code_ok, stdout_ok, stderr_ok = _run_installer(script, recovery_env, *args)
    assert code_ok == 0, stdout_ok + stderr_ok
    assert (env.stat().st_mode & 0o777) == 0o600
    recovered_values = _env_values(repo)
    for key, expected in seeded_secrets.items():
        assert recovered_values[key] == expected, key
    assert recovered_values["FUTURE_AGI_VERSION"] == "local"
    if distributed:
        assert recovered_values["FRONTEND_VERSION"] == "local"
