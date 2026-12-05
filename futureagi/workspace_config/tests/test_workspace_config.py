"""Comprehensive tests for workspace_config (Settings as code, v1 prompts)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_service import (
    create_prompt_template,
    create_prompt_version,
    delete_prompt_template,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
)
from workspace_config.adapters import ADAPTERS
from workspace_config.models import ConfigPlan, ManagedSetting
from workspace_config.types import ApplyItemError, PlanStatus, SettingKind

pytestmark = pytest.mark.django_db


def _prompt_spec(
    *,
    system: str = "You are a helpful support agent.",
    user: str = "{{question}}",
    model: str = "gpt-4o-mini",
    temperature: float = 0.2,
    max_tokens: int = 400,
    description: str = "First reply on a support chat",
) -> dict:
    return {
        "description": description,
        "model": model,
        "configuration": {"temperature": temperature, "max_tokens": max_tokens},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }


def _doc(prompts: dict) -> dict:
    return {"version": 1, "prompts": prompts}


def _make_user(
    org: Organization,
    *,
    email: str,
    org_level: int = Level.MEMBER,
    org_role: str = OrganizationRoles.MEMBER,
    name: str = "Alex Rivera",
) -> User:
    user: User = User.objects.create_user(
        email=email,
        name=name,
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    return user


def _add_ws_member(
    ws: Workspace,
    user: User,
    *,
    level: int,
    role: str,
) -> WorkspaceMembership:
    return WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=user,
        level=level,
        role=role,
        is_active=True,
    )


class _ResettingAPIClient(APIClient):
    """Mirror production's WorkspaceContextMiddleware around each test request.

    ``tfc.settings.test`` omits ``WorkspaceContextMiddleware``, so without
    clearing the ContextVar between calls an unbound ``OrgApiKey`` becomes
    invisible on the second request in the same test.
    """

    def generic(self, *args, **kwargs):
        clear_workspace_context()
        try:
            return super().generic(*args, **kwargs)
        finally:
            clear_workspace_context()


def _client_for(user: User, workspace: Workspace) -> APIClient:
    client = _ResettingAPIClient()
    client.force_authenticate(user=user)
    # Emulate authentication workspace binding headers
    client.credentials(
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
    )
    return client


def _api_key_client(
    api_key: OrgApiKey, workspace: Workspace | None = None
) -> APIClient:
    client = _ResettingAPIClient()
    headers = {
        "HTTP_X_API_KEY": api_key.api_key,
        "HTTP_X_SECRET_KEY": api_key.secret_key,
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


@pytest.fixture
def org_setup():
    clear_workspace_context()
    org = Organization.objects.create(name=f"Acme-{uuid.uuid4().hex[:6]}")
    owner = _make_user(
        org,
        email=f"owner-{uuid.uuid4().hex[:6]}@example.com",
        org_level=Level.OWNER,
        org_role=OrganizationRoles.OWNER,
        name="Priya Nair",
    )
    default_ws = Workspace.no_workspace_objects.create(
        name="default",
        display_name="Default",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    staging = Workspace.no_workspace_objects.create(
        name="staging",
        display_name="Staging",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    production = Workspace.no_workspace_objects.create(
        name="production",
        display_name="Production",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    for ws in (default_ws, staging, production):
        _add_ws_member(
            ws,
            owner,
            level=Level.WORKSPACE_ADMIN,
            role=OrganizationRoles.WORKSPACE_ADMIN,
        )

    ws_admin = _make_user(
        org,
        email=f"wsadmin-{uuid.uuid4().hex[:6]}@example.com",
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        name="Marcus Lee",
    )
    _add_ws_member(
        staging,
        ws_admin,
        level=Level.WORKSPACE_ADMIN,
        role=OrganizationRoles.WORKSPACE_ADMIN,
    )
    _add_ws_member(
        production,
        ws_admin,
        level=Level.WORKSPACE_MEMBER,
        role=OrganizationRoles.WORKSPACE_MEMBER,
    )

    member = _make_user(
        org,
        email=f"member-{uuid.uuid4().hex[:6]}@example.com",
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
    )
    _add_ws_member(
        staging,
        member,
        level=Level.WORKSPACE_MEMBER,
        role=OrganizationRoles.WORKSPACE_MEMBER,
    )

    viewer = _make_user(
        org,
        email=f"viewer-{uuid.uuid4().hex[:6]}@example.com",
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    _add_ws_member(
        staging,
        viewer,
        level=Level.WORKSPACE_VIEWER,
        role=OrganizationRoles.WORKSPACE_VIEWER,
    )

    yield {
        "org": org,
        "owner": owner,
        "ws_admin": ws_admin,
        "member": member,
        "viewer": viewer,
        "default_ws": default_ws,
        "staging": staging,
        "production": production,
    }
    clear_workspace_context()


def _with_request_ws(client: APIClient, ws: Workspace, user: User):
    """Attach workspace context via APIKeyAuthentication path using a real OrgApiKey."""
    clear_workspace_context()
    key = OrgApiKey.no_workspace_objects.create(
        organization=ws.organization,
        user=user,
        workspace=None,
        api_key=f"ak-{uuid.uuid4().hex}",
        secret_key=f"sk-{uuid.uuid4().hex}",
        enabled=True,
        type="user",
    )
    return _api_key_client(key, ws)


class TestNormalizeAndRoundTrip:
    def test_apply_then_plan_is_zero_changes_and_drops_model_detail(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        document = _doc({"support-greeting": _prompt_spec()})
        res = client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": document,
                "source_label": "futureagi.settings.yaml @ 3c9e1d2",
            },
            format="json",
        )
        assert res.status_code == 201, res.data
        plan_ref = res.data["ref"]
        assert len(res.data["changes"]) == 1
        assert res.data["changes"][0]["op"] == "add"
        assert res.data["summary"] == {"add": 1, "change": 0, "remove": 0, "adopt": 0}

        apply_res = client.post(
            f"/workspace-config/plans/{plan_ref}/apply/",
            {"acknowledge_irreversible": False},
            format="json",
        )
        assert apply_res.status_code == 200, apply_res.data
        assert apply_res.data["status"] == PlanStatus.APPLIED

        # Verify model_detail was added in stored snapshot but dropped on read/hash.
        version = PromptVersion.no_workspace_objects.get(
            original_template__name="support-greeting",
            original_template__workspace=staging,
            is_default=True,
        )
        assert isinstance(version.prompt_config_snapshot, dict)
        assert "model_detail" in version.prompt_config_snapshot["configuration"]

        # Re-plan with identical document -> zero changes (AC 2).
        replan = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": document},
            format="json",
        )
        assert replan.status_code == 201, replan.data
        assert replan.data["changes"] == []
        assert replan.data["summary"] == {
            "add": 0,
            "change": 0,
            "remove": 0,
            "adopt": 0,
        }

        # Also verify list-shaped prompt_config_snapshot hashes identically.
        version.prompt_config_snapshot = [version.prompt_config_snapshot]
        version.save(update_fields=["prompt_config_snapshot"])
        replan_list = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": document},
            format="json",
        )
        assert replan_list.status_code == 201
        assert replan_list.data["changes"] == []

        # Also verify configuration.model form (without top-level model) matches identically.
        spec_nested = _prompt_spec()
        model_val = spec_nested.pop("model")
        spec_nested["configuration"]["model"] = model_val
        replan_nested = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"support-greeting": spec_nested})},
            format="json",
        )
        assert replan_nested.status_code == 201
        assert replan_nested.data["changes"] == []

        # Verify tool_calls and tool_call_id survive apply -> GET /state/ -> re-plan with 0 changes.
        tool_spec = {
            "description": "Prompt with tool call messages",
            "model": "gpt-4o-mini",
            "configuration": {"temperature": 0.1},
            "messages": [
                {"role": "system", "content": "Use lookup_order when needed."},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "lookup_order",
                                "arguments": '{"order_id":"ord-1"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "content": '{"status":"shipped"}',
                    "tool_call_id": "call_1",
                },
            ],
        }
        tool_doc = _doc({"support-greeting": _prompt_spec(), "tool-prompt": tool_spec})
        tool_plan = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": tool_doc},
            format="json",
        )
        assert tool_plan.status_code == 201, tool_plan.data
        tool_apply = client.post(
            f"/workspace-config/plans/{tool_plan.data['ref']}/apply/",
            {},
            format="json",
        )
        assert tool_apply.status_code == 200, tool_apply.data

        state_res = client.get("/workspace-config/state/")
        assert state_res.status_code == 200, state_res.data
        pulled_doc = state_res.data["document"]
        pulled_msgs = pulled_doc["prompts"]["tool-prompt"]["messages"]
        assert pulled_msgs[1]["tool_calls"][0]["id"] == "call_1"
        assert pulled_msgs[2]["tool_call_id"] == "call_1"

        replan_pulled = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": pulled_doc},
            format="json",
        )
        assert replan_pulled.status_code == 201, replan_pulled.data
        assert replan_pulled.data["changes"] == []

    def test_document_validation_collects_errors_and_rejects_unsupported_kinds(
        self, org_setup
    ):
        client = _with_request_ws(APIClient(), org_setup["staging"], org_setup["owner"])

        # Future kind refused with kind_not_supported naming release.
        res_kind = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": {"version": 1, "evals": {"refund": {}}}},
            format="json",
        )
        assert res_kind.status_code == 400
        assert res_kind.data["code"] == "kind_not_supported"
        assert "v1.1" in res_kind.data["message"]

        # Multiple validation errors returned together.
        res_bad = client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": {
                    "version": 2,
                    "workspace": "staging",
                    "prompts": {
                        "-bad-name": {"messages": []},
                        "good-name": {
                            "model": "gpt-4o",
                            "messages": [{"role": "user", "content": "hi"}],
                            "extra": 1,
                        },
                    },
                },
            },
            format="json",
        )
        assert res_bad.status_code == 400
        assert res_bad.data["code"] == "invalid_document"
        paths = {err["path"] for err in res_bad.data["errors"]}
        assert "version" in paths
        assert "workspace" in paths
        assert "prompts.-bad-name" in paths
        assert "prompts.good-name" in paths

        # Unknown request body field rejected (reject_unknown_fields=True).
        res_unknown = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({}), "bogus_field": True},
            format="json",
        )
        assert res_unknown.status_code == 400


class TestDiffAdoptDriftAndAmbiguous:
    def test_diff_ops_adopt_drift_and_unmanaged_never_removed(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        # Create two console-only prompts before settings-as-code exists.
        create_prompt_template(
            name="console-untouched",
            organization=org_setup["org"],
            workspace=staging,
            user=owner,
            description="Console only",
            prompt_config=[
                {
                    "messages": [{"role": "user", "content": "stay untouched"}],
                    "configuration": {"model": "gpt-4o-mini"},
                    "placeholders": [],
                }
            ],
            is_draft=False,
            commit_message="manual",
        )
        create_prompt_template(
            name="console-to-adopt",
            organization=org_setup["org"],
            workspace=staging,
            user=owner,
            description="Adopt me",
            prompt_config=[
                {
                    "messages": [{"role": "system", "content": "old sys"}],
                    "configuration": {"model": "gpt-4o-mini"},
                    "placeholders": [],
                }
            ],
            is_draft=False,
            commit_message="manual",
        )

        # Plan adds one new prompt and adopts one existing prompt; console-untouched is NOT listed.
        doc1 = _doc(
            {
                "new-greeting": _prompt_spec(),
                "console-to-adopt": _prompt_spec(
                    description="Adopt me",
                    system="new sys",
                    user="hi",
                ),
            }
        )
        p1 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": doc1},
            format="json",
        )
        assert p1.status_code == 201
        ops = {c["key"]: c["op"] for c in p1.data["changes"]}
        assert ops == {"console-to-adopt": "adopt", "new-greeting": "add"}
        assert "console-untouched" not in ops

        apply1 = client.post(
            f"/workspace-config/plans/{p1.data['ref']}/apply/", {}, format="json"
        )
        assert apply1.status_code == 200
        assert apply1.data["status"] == PlanStatus.APPLIED

        # Check state: both managed prompts are in_sync; console-untouched is not listed.
        state = client.get("/workspace-config/state/")
        assert state.status_code == 200
        state_map = {item["key"]: item["state"] for item in state.data["items"]}
        assert state_map == {"console-to-adopt": "in_sync", "new-greeting": "in_sync"}

        # Edit new-greeting in the console -> state shows drift, next plan marks drift=True.
        tmpl = PromptTemplate.no_workspace_objects.get(
            name="new-greeting", workspace=staging
        )
        create_prompt_version(
            template_id=tmpl.id,
            organization=org_setup["org"],
            prompt_config=[
                {
                    "messages": [{"role": "system", "content": "console override"}],
                    "configuration": {"model": "gpt-4o-mini", "temperature": 0.9},
                    "placeholders": [],
                }
            ],
            commit_message="console edit",
            set_default=True,
        )
        state_drifted = client.get("/workspace-config/state/")
        assert {i["key"]: i["state"] for i in state_drifted.data["items"]}[
            "new-greeting"
        ] == "drift"

        # Plan drops console-to-adopt (remove), keeps new-greeting (change with drift=True).
        p2 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"new-greeting": _prompt_spec()})},
            format="json",
        )
        assert p2.status_code == 201
        changes = p2.data["changes"]
        assert [c["op"] for c in changes] == [
            "change",
            "remove",
        ]  # removes ordered last
        assert changes[0]["key"] == "new-greeting"
        assert changes[0]["drift"] is True
        assert "Edited in the console since" in changes[0]["summary"]
        assert changes[1]["key"] == "console-to-adopt"
        # console-untouched is still live and untouched
        assert PromptTemplate.no_workspace_objects.filter(
            name="console-untouched", workspace=staging, deleted=False
        ).exists()

    def test_ambiguous_name_refused_naming_both_ids(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        t1 = PromptTemplate.no_workspace_objects.create(
            name="dup-prompt",
            organization=org_setup["org"],
            workspace=staging,
            created_by=owner,
        )
        t2 = PromptTemplate.no_workspace_objects.create(
            name="dup-prompt",
            organization=org_setup["org"],
            workspace=staging,
            created_by=owner,
        )

        res = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"dup-prompt": _prompt_spec()})},
            format="json",
        )
        assert res.status_code == 409
        assert res.data["code"] == "ambiguous_name"
        assert str(t1.id) in res.data["message"]
        assert str(t2.id) in res.data["message"]
        assert set(res.data["object_ids"]) == {str(t1.id), str(t2.id)}

    def test_default_workspace_sees_null_workspace_prompts(self, org_setup):
        owner = org_setup["owner"]
        default_ws = org_setup["default_ws"]
        staging = org_setup["staging"]

        legacy = PromptTemplate.no_workspace_objects.create(
            name="legacy-prompt",
            description="Legacy",
            organization=org_setup["org"],
            workspace=None,
            created_by=owner,
        )
        PromptVersion.no_workspace_objects.create(
            original_template=legacy,
            template_version="v1",
            prompt_config_snapshot={
                "messages": [{"role": "system", "content": "legacy"}],
                "configuration": {"model": "gpt-4o-mini"},
            },
            is_default=True,
            is_draft=False,
        )

        default_client = _with_request_ws(APIClient(), default_ws, owner)
        p_def = default_client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"legacy-prompt": _prompt_spec()})},
            format="json",
        )
        assert p_def.status_code == 201
        assert p_def.data["changes"][0]["op"] == "adopt"
        assert p_def.data["changes"][0]["object_id"] == str(legacy.id)

        # Non-default workspace must NOT see the workspace=NULL row.
        staging_client = _with_request_ws(APIClient(), staging, owner)
        p_stg = staging_client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"legacy-prompt": _prompt_spec()})},
            format="json",
        )
        assert p_stg.status_code == 201
        assert p_stg.data["changes"][0]["op"] == "add"


class TestStaleLockPartialAndRecovery:
    def test_stale_on_content_change_add_name_taken_and_untouched_managed_edit(
        self, org_setup
    ):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        # Seed two managed prompts: alpha and beta.
        seed_doc = _doc(
            {"alpha": _prompt_spec(system="a1"), "beta": _prompt_spec(system="b1")}
        )
        p0 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": seed_doc},
            format="json",
        )
        client.post(
            f"/workspace-config/plans/{p0.data['ref']}/apply/", {}, format="json"
        )

        # 1) Plan editing alpha only (beta untouched) + adding gamma.
        plan_doc = _doc(
            {
                "alpha": _prompt_spec(system="a2"),
                "beta": _prompt_spec(system="b1"),
                "gamma": _prompt_spec(system="g1"),
            }
        )
        p1 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": plan_doc},
            format="json",
        )
        ref = p1.data["ref"]
        assert {c["key"] for c in p1.data["changes"]} == {"alpha", "gamma"}

        # Edit untouched managed prompt beta in console -> re-diff catches it as stale!
        beta_tmpl = PromptTemplate.no_workspace_objects.get(
            name="beta", workspace=staging
        )
        create_prompt_version(
            template_id=beta_tmpl.id,
            organization=org_setup["org"],
            prompt_config=[
                {
                    "messages": [{"role": "system", "content": "b-console-edit"}],
                    "configuration": {
                        "model": "gpt-4o-mini",
                        "temperature": 0.2,
                        "max_tokens": 400,
                    },
                }
            ],
            commit_message="manual edit",
            set_default=True,
        )
        detail = client.get(f"/workspace-config/plans/{ref}/")
        assert detail.status_code == 200
        assert detail.data["is_stale"] is True
        assert any(item["key"] == "beta" for item in detail.data["stale_items"])

        apply_stale = client.post(
            f"/workspace-config/plans/{ref}/apply/", {}, format="json"
        )
        assert apply_stale.status_code == 409
        assert apply_stale.data["code"] == "plan_stale"
        # Nothing written: gamma still absent, plan still pending.
        assert not PromptTemplate.no_workspace_objects.filter(
            name="gamma", workspace=staging
        ).exists()
        assert (
            ConfigPlan.no_workspace_objects.get(id=p1.data["id"]).status
            == PlanStatus.PENDING
        )

        # 2) Add-then-name-taken stale check.
        p2 = client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": _doc(
                    {
                        "alpha": _prompt_spec(system="a1"),
                        "beta": _prompt_spec(system="b-console-edit"),
                        "delta": _prompt_spec(),
                    }
                ),
            },
            format="json",
        )
        create_prompt_template(
            name="delta",
            organization=org_setup["org"],
            workspace=staging,
            user=owner,
            prompt_config=[
                {
                    "messages": [{"role": "user", "content": "race"}],
                    "configuration": {"model": "gpt-4o-mini"},
                }
            ],
            is_draft=False,
            commit_message="race",
        )
        apply_taken = client.post(
            f"/workspace-config/plans/{p2.data['ref']}/apply/", {}, format="json"
        )
        assert apply_taken.status_code == 409
        assert apply_taken.data["code"] == "plan_stale"
        assert any(i["key"] == "delta" for i in apply_taken.data["stale_items"])

    def test_apply_twice_returns_plan_already_applied_with_stored_results(
        self, org_setup
    ):
        client = _with_request_ws(APIClient(), org_setup["staging"], org_setup["owner"])
        p1 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"once": _prompt_spec()})},
            format="json",
        )
        first = client.post(
            f"/workspace-config/plans/{p1.data['ref']}/apply/", {}, format="json"
        )
        assert first.status_code == 200

        second = client.post(
            f"/workspace-config/plans/{p1.data['ref']}/apply/", {}, format="json"
        )
        assert second.status_code == 409
        assert second.data["code"] == "plan_already_applied"
        assert len(second.data["results"]) == 1
        assert second.data["results"][0]["status"] == "applied"

    def test_concurrent_applying_lock_and_15min_stuck_recovery(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        p1 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"p-one": _prompt_spec()})},
            format="json",
        )
        p2 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"p-two": _prompt_spec()})},
            format="json",
        )

        # Simulate p1 actively applying right now.
        ConfigPlan.no_workspace_objects.filter(id=p1.data["id"]).update(
            status=PlanStatus.APPLYING,
            apply_started_at=timezone.now(),
        )

        conflict = client.post(
            f"/workspace-config/plans/{p2.data['ref']}/apply/", {}, format="json"
        )
        assert conflict.status_code == 409
        assert conflict.data["code"] == "apply_in_progress"

        # Age p1 past 15 minutes -> GET reports failed without writing DB, and p2 apply recovers DB & succeeds.
        ConfigPlan.no_workspace_objects.filter(id=p1.data["id"]).update(
            apply_started_at=timezone.now() - timedelta(minutes=16),
        )
        p1_after = client.get(f"/workspace-config/plans/{p1.data['ref']}/")
        assert p1_after.status_code == 200
        assert p1_after.data["status"] == PlanStatus.FAILED
        # Reads must not mutate the database row.
        assert (
            ConfigPlan.no_workspace_objects.get(id=p1.data["id"]).status
            == PlanStatus.APPLYING
        )

        ok = client.post(
            f"/workspace-config/plans/{p2.data['ref']}/apply/", {}, format="json"
        )
        assert ok.status_code == 200
        assert ok.data["status"] == PlanStatus.APPLIED
        assert (
            ConfigPlan.no_workspace_objects.get(id=p1.data["id"]).status
            == PlanStatus.FAILED
        )

    def test_stop_at_first_failure_partial_apply(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        doc = _doc(
            {
                "item-1": _prompt_spec(system="s1"),
                "item-2": _prompt_spec(system="s2"),
                "item-3": _prompt_spec(system="s3"),
            }
        )
        plan_res = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": doc},
            format="json",
        )
        assert plan_res.status_code == 201

        adapter = ADAPTERS[SettingKind.PROMPTS]
        real_create = adapter.create

        def flaky_create(ctx, key, spec):
            if key == "item-2":
                raise ApplyItemError(
                    "name_taken",
                    "A prompt with this name was created while the plan applied.",
                )
            return real_create(ctx, key, spec)

        with patch.object(adapter, "create", side_effect=flaky_create):
            res = client.post(
                f"/workspace-config/plans/{plan_res.data['ref']}/apply/",
                {},
                format="json",
            )

        assert res.status_code == 200
        assert res.data["status"] == PlanStatus.PARTIALLY_APPLIED
        results = res.data["results"]
        assert [(r["key"], r["status"]) for r in results] == [
            ("item-1", "applied"),
            ("item-2", "failed"),
            ("item-3", "not_started"),
        ]
        assert results[1]["error_code"] == "name_taken"
        # ManagedSetting reflects ONLY item-1.
        managed_keys = set(
            ManagedSetting.no_workspace_objects.filter(
                workspace=staging, deleted=False
            ).values_list("key", flat=True)
        )
        assert managed_keys == {"item-1"}

        # Re-planning the same document shows ONLY item-2 and item-3.
        replan = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": doc},
            format="json",
        )
        assert [c["key"] for c in replan.data["changes"]] == ["item-2", "item-3"]

    def test_workspace_mismatch_on_apply(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        production = org_setup["production"]

        prod_client = _with_request_ws(APIClient(), production, owner)
        prod_plan = prod_client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"prod-only": _prompt_spec()})},
            format="json",
        )
        assert prod_plan.status_code == 201

        # Staging-bound API key attempts to apply production plan while passing production header.
        bound_key = OrgApiKey.no_workspace_objects.create(
            organization=org_setup["org"],
            user=owner,
            workspace=staging,
            api_key=f"ak-bound-{uuid.uuid4().hex}",
            secret_key=f"sk-bound-{uuid.uuid4().hex}",
            enabled=True,
            type="user",
        )
        bound_client = _api_key_client(bound_key, production)
        res = bound_client.post(
            f"/workspace-config/plans/{prod_plan.data['ref']}/apply/",
            {},
            format="json",
        )
        assert res.status_code == 409
        assert res.data["code"] == "workspace_mismatch"


class TestPromote:
    def test_promote_success_and_guards(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        production = org_setup["production"]

        stg_client = _with_request_ws(APIClient(), staging, owner)
        prod_client = _with_request_ws(APIClient(), production, owner)

        # Empty source refused (409 source_has_no_managed_settings).
        empty_res = prod_client.post(
            "/workspace-config/plans/",
            {"origin": "promote", "source_workspace_id": str(staging.id)},
            format="json",
        )
        assert empty_res.status_code == 409
        assert empty_res.data["code"] == "source_has_no_managed_settings"

        # Apply one prompt in staging.
        p_stg = stg_client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": _doc(
                    {"support-greeting": _prompt_spec(system="v1 staging")}
                ),
            },
            format="json",
        )
        stg_apply = stg_client.post(
            f"/workspace-config/plans/{p_stg.data['ref']}/apply/", {}, format="json"
        )
        assert stg_apply.status_code == 200

        # Workspace-bound key refused on promote (403 key_bound_to_workspace).
        bound_key = OrgApiKey.no_workspace_objects.create(
            organization=org_setup["org"],
            user=owner,
            workspace=production,
            api_key=f"ak-pb-{uuid.uuid4().hex}",
            secret_key=f"sk-pb-{uuid.uuid4().hex}",
            enabled=True,
            type="user",
        )
        bound_res = _api_key_client(bound_key, production).post(
            "/workspace-config/plans/",
            {"origin": "promote", "source_workspace_id": str(staging.id)},
            format="json",
        )
        assert bound_res.status_code == 403
        assert bound_res.data["code"] == "key_bound_to_workspace"

        # User without read access to source workspace refused (403).
        prod_only_user = _make_user(
            org_setup["org"],
            email=f"prodonly-{uuid.uuid4().hex[:6]}@example.com",
            org_level=Level.MEMBER,
            org_role=OrganizationRoles.MEMBER,
        )
        _add_ws_member(
            production,
            prod_only_user,
            level=Level.WORKSPACE_ADMIN,
            role=OrganizationRoles.WORKSPACE_ADMIN,
        )
        no_src_res = _with_request_ws(APIClient(), production, prod_only_user).post(
            "/workspace-config/plans/",
            {"origin": "promote", "source_workspace_id": str(staging.id)},
            format="json",
        )
        assert no_src_res.status_code == 403

        # Cross-org workspace refused (404).
        other_org = Organization.objects.create(name=f"Other-{uuid.uuid4().hex[:6]}")
        other_owner = _make_user(
            other_org,
            email=f"other-{uuid.uuid4().hex[:6]}@example.com",
            org_level=Level.OWNER,
            org_role=OrganizationRoles.OWNER,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name="other-stg",
            organization=other_org,
            created_by=other_owner,
        )
        cross_res = prod_client.post(
            "/workspace-config/plans/",
            {"origin": "promote", "source_workspace_id": str(other_ws.id)},
            format="json",
        )
        assert cross_res.status_code == 404

        # Happy promote staging -> production.
        prom = prod_client.post(
            "/workspace-config/plans/",
            {"origin": "promote", "source_workspace_id": str(staging.id)},
            format="json",
        )
        assert prom.status_code == 201, prom.data
        assert prom.data["origin"] == "promote"
        assert prom.data["source_workspace"]["name"] == "staging"
        assert prom.data["source_plan_ref"] == p_stg.data["ref"]
        assert prom.data["changes"][0]["op"] == "add"

        prom_apply = prod_client.post(
            f"/workspace-config/plans/{prom.data['ref']}/apply/", {}, format="json"
        )
        assert prom_apply.status_code == 200
        assert prom_apply.data["status"] == PlanStatus.APPLIED
        assert PromptTemplate.no_workspace_objects.filter(
            name="support-greeting", workspace=production, deleted=False
        ).exists()

        # Drift in staging refuses promote (409 source_drifted naming key).
        stg_tmpl = PromptTemplate.no_workspace_objects.get(
            name="support-greeting", workspace=staging
        )
        create_prompt_version(
            template_id=stg_tmpl.id,
            organization=org_setup["org"],
            prompt_config=[
                {
                    "messages": [
                        {"role": "system", "content": "unplanned console edit"}
                    ],
                    "configuration": {"model": "gpt-4o-mini"},
                }
            ],
            commit_message="manual",
            set_default=True,
        )
        drifted_res = prod_client.post(
            "/workspace-config/plans/",
            {"origin": "promote", "source_workspace_id": str(staging.id)},
            format="json",
        )
        assert drifted_res.status_code == 409
        assert drifted_res.data["code"] == "source_drifted"
        assert "prompts/support-greeting" in drifted_res.data["drifted_keys"]


class TestRollback:
    def test_rollback_change_remove_add_adopt_superseded_and_stale(self, org_setup):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        # Create an existing console prompt for adopt rollback test (no content change).
        adopt_spec = _prompt_spec(system="already matches")
        create_prompt_template(
            name="preexisting",
            organization=org_setup["org"],
            workspace=staging,
            user=owner,
            description=adopt_spec["description"],
            prompt_config=[
                {
                    "messages": adopt_spec["messages"],
                    "configuration": {
                        **adopt_spec["configuration"],
                        "model": adopt_spec["model"],
                    },
                    "placeholders": [],
                }
            ],
            is_draft=False,
            commit_message="pre",
        )

        # Plan 1: add `greet`, adopt `preexisting`.
        p1 = client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": _doc(
                    {"greet": _prompt_spec(system="v1"), "preexisting": adopt_spec}
                ),
            },
            format="json",
        )
        assert p1.status_code == 201
        client.post(
            f"/workspace-config/plans/{p1.data['ref']}/apply/", {}, format="json"
        )

        greet_tmpl = PromptTemplate.no_workspace_objects.get(
            name="greet", workspace=staging
        )
        v1 = PromptVersion.no_workspace_objects.get(
            original_template=greet_tmpl, is_default=True
        )

        # Plan 2: change `greet` to v2, keep `preexisting`.
        p2 = client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": _doc(
                    {"greet": _prompt_spec(system="v2"), "preexisting": adopt_spec}
                ),
            },
            format="json",
        )
        client.post(
            f"/workspace-config/plans/{p2.data['ref']}/apply/", {}, format="json"
        )
        assert (
            PromptVersion.no_workspace_objects.filter(
                original_template=greet_tmpl, deleted=False
            ).count()
            == 2
        )

        # Rolling back p1 is refused because p2 superseded `greet` (409 superseded).
        sup = client.post(
            f"/workspace-config/plans/{p1.data['ref']}/rollback/", {}, format="json"
        )
        assert sup.status_code == 409
        assert sup.data["code"] == "superseded"
        assert p2.data["ref"] in sup.data["message"]

        # Roll back p2 -> reverts default to v1 WITHOUT creating v3!
        rb2 = client.post(
            f"/workspace-config/plans/{p2.data['ref']}/rollback/", {}, format="json"
        )
        assert rb2.status_code == 201, rb2.data
        assert rb2.data["changes"][0]["op"] == "revert"
        rb2_apply = client.post(
            f"/workspace-config/plans/{rb2.data['ref']}/apply/", {}, format="json"
        )
        assert rb2_apply.status_code == 200
        assert rb2_apply.data["can_rollback"] is False
        assert rb2_apply.data["created_by"]["name"] == "Priya Nair"
        rb_of_rb = client.post(
            f"/workspace-config/plans/{rb2.data['ref']}/rollback/", {}, format="json"
        )
        assert rb_of_rb.status_code == 409
        assert rb_of_rb.data["code"] == "nothing_to_roll_back"
        assert (
            PromptVersion.no_workspace_objects.filter(
                original_template=greet_tmpl, deleted=False
            ).count()
            == 2
        )
        default_now = PromptVersion.no_workspace_objects.get(
            original_template=greet_tmpl, is_default=True
        )
        assert default_now.id == v1.id

        # Add an older soft-deleted version on greet before removing greet.
        old_deleted = PromptVersion.no_workspace_objects.create(
            original_template=greet_tmpl,
            template_version="v0-old",
            prompt_config_snapshot=v1.prompt_config_snapshot,
            is_default=False,
            is_draft=False,
            deleted=True,
            deleted_at=timezone.now() - timedelta(days=5),
        )

        # Plan 3: remove `greet` (drop from file).
        p3 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"preexisting": adopt_spec})},
            format="json",
        )
        assert p3.data["changes"][0]["op"] == "remove"
        client.post(
            f"/workspace-config/plans/{p3.data['ref']}/apply/", {}, format="json"
        )
        assert not PromptTemplate.no_workspace_objects.filter(
            id=greet_tmpl.id, deleted=False
        ).exists()

        # Roll back p3 -> restores `greet` and ONLY same-deleted_at versions (v0-old stays deleted!).
        rb3 = client.post(
            f"/workspace-config/plans/{p3.data['ref']}/rollback/", {}, format="json"
        )
        assert rb3.status_code == 201
        assert rb3.data["changes"][0]["op"] == "restore"
        rb3_apply = client.post(
            f"/workspace-config/plans/{rb3.data['ref']}/apply/", {}, format="json"
        )
        assert rb3_apply.status_code == 200
        assert PromptTemplate.no_workspace_objects.filter(
            id=greet_tmpl.id, deleted=False
        ).exists()
        old_deleted.refresh_from_db()
        assert old_deleted.deleted is True
        assert (
            PromptVersion.no_workspace_objects.filter(
                original_template=greet_tmpl, deleted=False
            ).count()
            == 2
        )

        # Roll back adopt + add on a clean plan: adopt releases ManagedSetting only (prompt stays), add removes prompt.
        p4 = client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": _doc(
                    {
                        "greet": _prompt_spec(system="v1"),
                        "preexisting": adopt_spec,
                        "ephemeral": _prompt_spec(),
                    }
                ),
            },
            format="json",
        )
        client.post(
            f"/workspace-config/plans/{p4.data['ref']}/apply/", {}, format="json"
        )
        rb4 = client.post(
            f"/workspace-config/plans/{p4.data['ref']}/rollback/", {}, format="json"
        )
        assert rb4.status_code == 201

        # Console edit to ephemeral before applying rb4 makes rollback stale!
        eph = PromptTemplate.no_workspace_objects.get(
            name="ephemeral", workspace=staging
        )
        create_prompt_version(
            template_id=eph.id,
            organization=org_setup["org"],
            prompt_config=[
                {
                    "messages": [{"role": "system", "content": "console drift"}],
                    "configuration": {"model": "gpt-4o-mini"},
                }
            ],
            commit_message="drift",
            set_default=True,
        )
        stale_rb = client.post(
            f"/workspace-config/plans/{rb4.data['ref']}/apply/", {}, format="json"
        )
        assert stale_rb.status_code == 409
        assert stale_rb.data["code"] == "plan_stale"

    def test_rollback_adopt_releases_managed_setting_without_deleting_prompt(
        self, org_setup
    ):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        spec = _prompt_spec(system="keep me")
        create_prompt_template(
            name="keep-prompt",
            organization=org_setup["org"],
            workspace=staging,
            user=owner,
            description=spec["description"],
            prompt_config=[
                {
                    "messages": spec["messages"],
                    "configuration": {**spec["configuration"], "model": spec["model"]},
                    "placeholders": [],
                }
            ],
            is_draft=False,
            commit_message="init",
        )

        p = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"keep-prompt": spec})},
            format="json",
        )
        assert p.data["changes"][0]["op"] == "adopt"
        client.post(
            f"/workspace-config/plans/{p.data['ref']}/apply/", {}, format="json"
        )
        assert ManagedSetting.no_workspace_objects.filter(
            workspace=staging, key="keep-prompt", deleted=False
        ).exists()

        rb = client.post(
            f"/workspace-config/plans/{p.data['ref']}/rollback/", {}, format="json"
        )
        assert rb.status_code == 201
        assert rb.data["changes"][0]["op"] == "release"
        apply_rb = client.post(
            f"/workspace-config/plans/{rb.data['ref']}/apply/", {}, format="json"
        )
        assert apply_rb.status_code == 200
        assert not ManagedSetting.no_workspace_objects.filter(
            workspace=staging, key="keep-prompt", deleted=False
        ).exists()
        assert PromptTemplate.no_workspace_objects.filter(
            workspace=staging, name="keep-prompt", deleted=False
        ).exists()


class TestPermissionMatrixAndSystemKey:
    def test_viewer_member_ws_admin_org_admin_and_system_key(self, org_setup):
        staging = org_setup["staging"]
        production = org_setup["production"]

        viewer_client = _with_request_ws(APIClient(), staging, org_setup["viewer"])
        member_client = _with_request_ws(APIClient(), staging, org_setup["member"])
        ws_admin_stg = _with_request_ws(APIClient(), staging, org_setup["ws_admin"])
        ws_admin_prod = _with_request_ws(APIClient(), production, org_setup["ws_admin"])
        owner_prod = _with_request_ws(APIClient(), production, org_setup["owner"])

        # Viewer can read state and plans, cannot create plan.
        assert viewer_client.get("/workspace-config/state/").status_code == 200
        assert viewer_client.get("/workspace-config/plans/").status_code == 200
        assert (
            viewer_client.post(
                "/workspace-config/plans/",
                {"origin": "file", "document": _doc({"perm-test": _prompt_spec()})},
                format="json",
            ).status_code
            == 403
        )

        # Member can create plan, cannot apply.
        m_plan = member_client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"perm-test": _prompt_spec()})},
            format="json",
        )
        assert m_plan.status_code == 201
        assert (
            viewer_client.get(
                f"/workspace-config/plans/{m_plan.data['ref']}/"
            ).status_code
            == 200
        )
        assert (
            member_client.post(
                f"/workspace-config/plans/{m_plan.data['ref']}/apply/",
                {},
                format="json",
            ).status_code
            == 403
        )

        # Workspace Admin in staging CAN apply in staging.
        assert (
            ws_admin_stg.post(
                f"/workspace-config/plans/{m_plan.data['ref']}/apply/",
                {},
                format="json",
            ).status_code
            == 200
        )

        # Same user is only Workspace Member in production -> can plan, cannot apply in production.
        p_plan = ws_admin_prod.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"prod-perm": _prompt_spec()})},
            format="json",
        )
        assert p_plan.status_code == 201
        assert (
            ws_admin_prod.post(
                f"/workspace-config/plans/{p_plan.data['ref']}/apply/",
                {},
                format="json",
            ).status_code
            == 403
        )

        # Org Owner/Admin CAN apply in production.
        assert (
            owner_prod.post(
                f"/workspace-config/plans/{p_plan.data['ref']}/apply/",
                {},
                format="json",
            ).status_code
            == 200
        )

        # System key (user=None, workspace=None) acts as earliest org user (owner) -> can plan & apply.
        sys_key = OrgApiKey.no_workspace_objects.create(
            organization=org_setup["org"],
            user=None,
            workspace=None,
            api_key=f"ak-sys-{uuid.uuid4().hex}",
            secret_key=f"sk-sys-{uuid.uuid4().hex}",
            enabled=True,
            type="system",
        )
        sys_client = _api_key_client(sys_key, staging)
        sys_plan = sys_client.post(
            "/workspace-config/plans/",
            {
                "origin": "file",
                "document": _doc(
                    {"perm-test": _prompt_spec(), "sys-added": _prompt_spec()}
                ),
            },
            format="json",
        )
        assert sys_plan.status_code == 201
        assert (
            sys_client.post(
                f"/workspace-config/plans/{sys_plan.data['ref']}/apply/",
                {},
                format="json",
            ).status_code
            == 200
        )

    def test_irreversible_ack_required_when_plan_has_irreversible_change(
        self, org_setup
    ):
        owner = org_setup["owner"]
        staging = org_setup["staging"]
        client = _with_request_ws(APIClient(), staging, owner)

        # Create a managed setting and manually delete its prompt in console, then remove it from file ->
        # yields an irreversible change row (already deleted outside settings as code).
        p1 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({"gone": _prompt_spec()})},
            format="json",
        )
        client.post(
            f"/workspace-config/plans/{p1.data['ref']}/apply/", {}, format="json"
        )
        tmpl = PromptTemplate.no_workspace_objects.get(name="gone", workspace=staging)
        delete_prompt_template(tmpl)

        p2 = client.post(
            "/workspace-config/plans/",
            {"origin": "file", "document": _doc({})},
            format="json",
        )
        assert p2.status_code == 201
        assert p2.data["has_irreversible"] is True

        refused = client.post(
            f"/workspace-config/plans/{p2.data['ref']}/apply/",
            {"acknowledge_irreversible": False},
            format="json",
        )
        assert refused.status_code == 400
        assert refused.data["code"] == "irreversible_not_acknowledged"

        acked = client.post(
            f"/workspace-config/plans/{p2.data['ref']}/apply/",
            {"acknowledge_irreversible": True},
            format="json",
        )
        assert acked.status_code == 200
        assert acked.data["status"] == PlanStatus.APPLIED
