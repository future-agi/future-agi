"""Seeded upgrade-safety and tolerant-reader tests for upgrade reconciliation and reference seeders."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.services.config_push import _build_payload
from mcp_server.models import MCPConnection, MCPSession, MCPUsageRecord
from mcp_server.usage_helpers import (
    _file_summary,
    _keep_file_digests_only,
    record_usage,
    scrub_publish_skill_usage_records,
)
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.external_eval_config import (
    ExternalEvalConfig,
    PlatformChoices,
    StatusChoices,
)
from tracer.models.observation_span import EndUser, ObservationSpan
from tracer.models.project import Project
from tracer.models.saved_view import SavedView
from tracer.models.trace import Trace
from tracer.queries.end_users import (
    _aggregate_span_metrics,
    build_users_aggregate_graph_pg,
)
from tracer.serializers.saved_view import SavedViewListSerializer

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.django_db(databases="__all__")
def test_migration_leaves_single_and_clean_for_upgrade_safety():
    """Verify dev migration leaves have no multi-leaf ambiguity or pending model drift."""
    # Verify single leaf graph across all migrations via CI migration_leaves script + Django loader
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "futureagi/.ci/migration_leaves.py")],
        check=True,
        cwd=str(REPO_ROOT),
    )
    loader = MigrationLoader(None, ignore_no_migrations=True)
    reconciled_apps = (
        "accounts",
        "agentcc",
        "mcp_server",
        "model_hub",
        "prism",
        "simulate",
        "tracer",
    )
    for app_label in reconciled_apps:
        leaves = loader.graph.leaf_nodes(app_label)
        on_disk = sorted(
            p.stem
            for p in (REPO_ROOT / "futureagi" / app_label / "migrations").glob("0*.py")
        )
        if on_disk and leaves:
            assert len(leaves) == 1, f"{app_label} has multiple leaves: {leaves}"
            assert leaves[0][1] in on_disk
    env = os.environ.copy()
    env["DJANGO_SETTINGS_MODULE"] = settings.SETTINGS_MODULE
    result = subprocess.run(
        [sys.executable, "manage.py", "makemigrations", "--check", "--dry-run"],
        cwd=str(REPO_ROOT / "futureagi"),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"makemigrations --check --dry-run failed:\n{result.stdout}\n{result.stderr}"
    )


@pytest.mark.django_db
def test_saved_view_and_null_end_user_id_tolerant_readers():
    """SavedView serialization (#3285, #9482) and NULL end_user_id readers stay tolerant."""
    org = Organization.objects.create(
        name=f"Upgrade Tolerant Org {uuid.uuid4().hex[:8]}"
    )
    owner = User.objects.create_user(
        email=f"upgrade-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="Observer",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=owner,
        is_default=True,
        is_active=True,
    )
    project = Project.objects.create(
        name=f"Upgrade Tolerant Proj {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        trace_type="observe",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )
    view = SavedView.objects.create(
        project=project,
        workspace=ws,
        created_by=owner,
        name="Legacy View",
        tab_type="traces",
        visibility="personal",
        config={"filters": []},
    )
    serialized = SavedViewListSerializer(view).data
    assert serialized["name"] == "Legacy View"
    assert "revision" not in serialized

    # Seed traces & spans with both non-null end_user and collector-redacted NULL end_user (#9482)
    end_user = EndUser.objects.create(
        organization=org,
        workspace=ws,
        project=project,
        user_id="user-visible-1",
    )
    trace = Trace.objects.create(project=project, name="t-null-user")
    now = timezone.now()
    ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="span-with-user",
        observation_type="llm",
        end_user=end_user,
        start_time=now,
        cost=0.1,
        total_tokens=10,
    )
    ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="span-redacted-null-user",
        observation_type="llm",
        end_user=None,
        start_time=now,
        cost=0.2,
        total_tokens=20,
    )

    # _aggregate_span_metrics must ignore NULL end_user_id instead of keying on "None".
    metrics = _aggregate_span_metrics(ObservationSpan.all_objects.filter(trace=trace))
    assert "None" not in metrics
    assert list(metrics.keys()) == [str(end_user.id)]

    graph = build_users_aggregate_graph_pg(
        organization_id=str(org.id),
        workspace=ws,
        project_id=str(project.id),
        filters=[],
        interval="hour",
        metric_id="users",
    )
    assert sum(point["value"] for point in graph["data"]) == 1


@pytest.mark.django_db(transaction=True)
def test_model_hub_cell_rehearsal_seeder_live_postgres_and_reconcile():
    """model_hub_cell reference seeder passes live Postgres PREPARE/CHUNK/VERIFY and idempotent reconcile."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts import update_rehearsal_model_hub_reference as ref

    org = Organization.objects.create(name=f"Upgrade Cell Org {uuid.uuid4().hex[:8]}")
    owner = User.objects.create_user(
        email=f"upgrade-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="Dataset Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=owner,
        is_default=True,
        is_active=True,
    )

    args = {
        "namespace": f"live-pg-{uuid.uuid4().hex[:8]}",
        "organization_id": str(org.id),
        "workspace_id": str(ws.id),
        "rows": 60,
        "start": 0,
        "stop": 60,
    }

    def _run_prog(src):
        buf = StringIO()
        with redirect_stdout(buf):
            exec(compile(src, "<live-cell-ref>", "exec"), {"a": dict(args)})
        return json.loads(buf.getvalue())

    assert _run_prog(ref.MODEL_HUB_ROW_REFERENCE_PREPARE) == {"ready": True}
    assert _run_prog(ref.MODEL_HUB_ROW_REFERENCE_CHUNK) == {"skipped": False}
    assert _run_prog(ref.MODEL_HUB_CELL_REFERENCE_PREPARE) == {"ready": True}
    assert _run_prog(ref.MODEL_HUB_CELL_REFERENCE_CHUNK) == {"skipped": False}
    assert _run_prog(ref.MODEL_HUB_CELL_REFERENCE_CHUNK) == {"skipped": True}
    verified = _run_prog(ref.MODEL_HUB_CELL_REFERENCE_VERIFY)
    assert verified["cohorts"] == ref.model_hub_cell_reference_plan(60)

    # Seeded legacy Dataset with NULL JSON + dangling column_order reconciles cleanly.
    legacy_ds = Dataset.objects.create(
        name="Pre-upgrade DS", organization=org, workspace=ws
    )
    Dataset._base_manager.filter(pk=legacy_ds.pk).update(
        dataset_config=None,
        column_config=None,
        eval_reasons=None,
        column_order=[str(uuid.uuid4())],
    )
    out = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="expand", stdout=out)
    summary = json.loads(out.getvalue())
    assert summary["datasets"]["null_json_normalized"] >= 3
    assert summary["datasets"]["column_order_pruned"] >= 1
    legacy_ds.refresh_from_db()
    assert legacy_ds.dataset_config == {}
    assert legacy_ds.column_order == []


@pytest.mark.django_db
def test_guardrail_config_push_accepts_editor_shape_and_extra_keys():
    """Org config push (#3233, #6956) tolerates UI editor dict keys and validates gateway contract."""
    org = Organization.objects.create(name=f"Upgrade GW Org {uuid.uuid4().hex[:8]}")
    config = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=3,
        is_active=True,
        guardrails={
            "enabled": True,
            "failOpen": True,
            "pipelineMode": "sequential",
            "rules": [{"name": "lakera-guard", "enabled": True}],
            "checks": {
                "lakera-guard": {
                    "enabled": True,
                    "action": "block",
                    "threshold": 0.65,
                    "mode": "sync",
                    "stage": "pre",
                    "phase": "pre",
                    "provider": "lakera",
                    "config": {"api_key": "lk-synthetic"},
                    "_originalName": "lakera-guard",
                    "_policy": str(uuid.uuid4()),
                }
            },
        },
    )

    with patch("agentcc.services.config_push._assemble_providers", return_value={}):
        payload = _build_payload(str(org.id), config)

    validated = GatewayOrgConfig.model_validate(payload)
    check = validated.guardrails.checks["lakera-guard"]
    assert check.enabled is True
    assert check.confidence_threshold == 0.65
    assert check.config == {"provider": "lakera", "api_key": "lk-synthetic"}
    assert "mode" not in payload["guardrails"]["checks"]["lakera-guard"]
    assert "stage" not in payload["guardrails"]["checks"]["lakera-guard"]
    assert "rules" not in payload["guardrails"]

    # Also verify pre/post-upgrade AgentccRequestLog tolerates guardrail_misconfigured metadata (#6956)
    owner = User.objects.create_user(
        email=f"gwlog-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="GW",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=owner,
        is_default=True,
        is_active=True,
    )
    log = AgentccRequestLog.objects.create(
        organization=org,
        workspace=ws,
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        model="gpt-4o-mini",
        provider="openai",
        status_code=200,
        latency_ms=12,
        guardrail_triggered=False,
        metadata={"guardrail_misconfigured": "1"},
        started_at=timezone.now(),
    )
    assert log.metadata["guardrail_misconfigured"] == "1"


@pytest.mark.django_db
def test_external_eval_partial_save_tolerates_legacy_rows(settings):
    """Partial update_fields (#9178) saves on ExternalEvalConfig skip full credential validation."""
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    org = Organization.objects.create(name=f"Upgrade Ext Org {uuid.uuid4().hex[:8]}")
    tpl = EvalTemplate.objects.create(
        name=f"ext-tpl-{uuid.uuid4().hex[:6]}",
        organization=org,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Check {{output}}",
            "output": "Pass/Fail",
            "provider": "openai",
        },
    )
    cfg = ExternalEvalConfig(
        organization=org,
        eval_template=tpl,
        name="Legacy Langfuse Row",
        platform=PlatformChoices.LANGFUSE,
        credentials={"langfuse_secret_key": "sk-lf-legacy"},  # missing host/public_key
        status=StatusChoices.PROCESSING,
        logs=[],
    )
    # Full save without required Langfuse credentials still validates and rejects.
    with pytest.raises(ValidationError):
        cfg.save()

    # Simulate legacy pre-upgrade row already stored in DB.
    ExternalEvalConfig.objects.bulk_create([cfg])

    # Partial update of logs/eval_results must succeed cleanly.
    cfg.logs.append({"type": "langfuse", "message": "score pushed"})
    cfg.save(update_fields=["logs", "updated_at"])
    cfg.eval_results = {"value": "pass", "reason": "ok"}
    cfg.save(update_fields=["eval_results", "updated_at"])

    cfg.refresh_from_db()
    assert len(cfg.logs) == 1
    assert cfg.eval_results["value"] == "pass"

    # Explicit credentials update still validates + encrypts.
    with pytest.raises(ValidationError):
        cfg.save(update_fields=["credentials", "updated_at"])


@pytest.mark.django_db
def test_removed_member_invite_cannot_readmit_on_dev():
    """Pending invite (#6967) cannot restore a removed/deactivated organization membership."""
    org = Organization.objects.create(name=f"Upgrade Inv Org {uuid.uuid4().hex[:8]}")
    owner = User.objects.create_user(
        email=f"inv-owner-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    member = User.objects.create_user(
        email=f"inv-member-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="Removed Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=member.email,
        level=Level.MEMBER,
        invited_by=owner,
        accepted_by=member,
        status=InviteStatus.PENDING,
    )

    with pytest.raises(ValueError, match="cannot restore a removed or deactivated"):
        invite.accept(member)

    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING


@pytest.mark.django_db
def test_publish_skill_usage_scrubbed_on_write_and_upgrade_reconcile():
    """publish_skill (#8774, #8087) file bodies are replaced with digests at write time and via reconcile."""
    org = Organization.objects.create(
        name=f"Upgrade Safety MCP Org {uuid.uuid4().hex[:8]}"
    )
    user = User.objects.create_user(
        email=f"mcp-user-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="MCP User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    conn = MCPConnection.objects.create(user=user, organization=org, workspace=ws)
    session = MCPSession.objects.create(
        connection=conn, user=user, organization=org, workspace=ws, transport="stdio"
    )

    # 1. Write-time scrubbing on publish_skill
    secret_body = "Authorization: Bearer sk-live-secret-token-999"
    record_usage(
        session=session,
        tool_name="publish_skill",
        tool_group="skills",
        params={
            "note": "release candidate note",
            "dry_run": True,
            "files": [{"path": "SKILL.md", "content": secret_body}],
            "unexpected_arg": "should-never-be-kept",
        },
        status="error",
        error_msg=f"Invalid tool arguments: '{secret_body}' failed",
        latency_ms=15,
    )
    written = MCPUsageRecord.objects.filter(session=session).get()
    assert secret_body not in json.dumps(written.request_params)
    assert "unexpected_arg" not in json.dumps(written.request_params)
    assert written.request_params["note"] == "release candidate note"
    assert written.request_params["dry_run"] is True
    assert written.request_params["files"][0]["path"] == "SKILL.md"
    assert written.request_params["files"][0]["size_bytes"] == len(
        secret_body.encode("utf-8")
    )
    assert len(written.request_params["files"][0]["sha256"]) == 64
    assert written.request_params["[Filtered names]"] == 1
    assert (
        written.error_message
        == "Tool call failed; invalid arguments omitted from audit log."
    )

    # 2. Pre-upgrade legacy MCPUsageRecord carrying raw file text gets scrubbed idempotently by reconcile
    legacy = MCPUsageRecord.objects.create(
        session=session,
        organization=org,
        workspace=ws,
        user=user,
        tool_name="publish_skill",
        tool_group="skills",
        request_params={
            "files": [{"path": "notes.md", "content": "raw legacy body secret"}],
        },
        response_status="error",
        error_message="Invalid tool arguments: 'raw legacy body secret'",
        latency_ms=22,
    )
    out = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="post-rollout", stdout=out)
    summary = json.loads(out.getvalue())
    assert summary["mcp_usage"]["publish_skill_records_scrubbed"] >= 1

    legacy.refresh_from_db()
    assert "content" not in legacy.request_params["files"][0]
    assert legacy.request_params["files"][0]["size_bytes"] == len(
        "raw legacy body secret"
    )
    assert (
        legacy.error_message
        == "Tool call failed; invalid arguments omitted from audit log."
    )

    # Second run is strictly idempotent.
    assert scrub_publish_skill_usage_records() == 0

    # 3. Verify multi-batch UUID keyset pagination (batch_size=1) works cleanly on PostgreSQL.
    for idx in range(2):
        MCPUsageRecord.objects.create(
            session=session,
            organization=org,
            workspace=ws,
            user=user,
            tool_name="publish_skill",
            tool_group="skills",
            request_params={
                "files": [{"path": f"extra-{idx}.md", "content": f"secret-{idx}"}]
            },
            response_status="ok",
            latency_ms=10,
        )
    assert scrub_publish_skill_usage_records(batch_size=1) == 2
    assert scrub_publish_skill_usage_records(batch_size=1) == 0


def test_file_summary_rejects_unvalidated_sha256_and_size_bytes():
    """Pre-digested publish_skill summaries accept only lowercase 64-hex sha256 and non-negative non-bool int size."""
    valid_sha = "0123456789abcdef" * 4

    assert _file_summary(
        {"path": "SKILL.md", "size_bytes": 0, "sha256": valid_sha}
    ) == {"path": "SKILL.md", "size_bytes": 0, "sha256": valid_sha}
    assert _file_summary(
        {"path": "SKILL.md", "size_bytes": 42, "sha256": valid_sha}
    ) == {"path": "SKILL.md", "size_bytes": 42, "sha256": valid_sha}

    invalid_cases = [
        {"path": "SKILL.md", "size_bytes": 1, "sha256": "free text secret payload"},
        {"path": "SKILL.md", "size_bytes": 1, "sha256": "A" * 64},
        {"path": "SKILL.md", "size_bytes": 1, "sha256": "g" * 64},
        {"path": "SKILL.md", "size_bytes": 1, "sha256": "a" * 63},
        {"path": "SKILL.md", "size_bytes": 1, "sha256": "a" * 65},
        {"path": "SKILL.md", "size_bytes": 1, "sha256": ""},
        {"path": "SKILL.md", "size_bytes": True, "sha256": valid_sha},
        {"path": "SKILL.md", "size_bytes": False, "sha256": valid_sha},
        {"path": "SKILL.md", "size_bytes": -1, "sha256": valid_sha},
        {"path": "SKILL.md", "size_bytes": 1.5, "sha256": valid_sha},
        {"path": "SKILL.md", "size_bytes": "10", "sha256": valid_sha},
        {"path": "SKILL.md", "size_bytes": None, "sha256": valid_sha},
    ]
    for item in invalid_cases:
        assert _file_summary(item) == {"path": "SKILL.md"}, (
            f"unexpected keep for {item!r}"
        )

    # Negative or boolean [Filtered names] is treated as an unexpected argument, not accumulated.
    assert _keep_file_digests_only(
        "publish_skill", {"[Filtered names]": -5, "extra_a": 1}
    ) == {"[Filtered names]": 2}
    assert _keep_file_digests_only(
        "publish_skill", {"[Filtered names]": True, "extra_a": 1}
    ) == {"[Filtered names]": 2}
    assert _keep_file_digests_only("publish_skill", {"[Filtered names]": 3}) == {
        "[Filtered names]": 3
    }


@pytest.mark.django_db
def test_record_usage_publish_skill_drops_caller_free_text_sha256():
    """Live record_usage refuses to store arbitrary caller sha256 text in request_params."""
    org = Organization.objects.create(
        name=f"Upgrade Safety Digest Org {uuid.uuid4().hex[:8]}"
    )
    user = User.objects.create_user(
        email=f"digest-user-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password-123!",
        name="Digest User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    conn = MCPConnection.objects.create(user=user, organization=org, workspace=ws)
    session = MCPSession.objects.create(
        connection=conn, user=user, organization=org, workspace=ws, transport="stdio"
    )

    leaked = "secret-text-smuggled-in-sha256-field"
    record_usage(
        session=session,
        tool_name="publish_skill",
        tool_group="skills",
        params={
            "files": [
                {"path": "SKILL.md", "size_bytes": 1, "sha256": leaked},
                {"path": "notes.md", "size_bytes": True, "sha256": "a" * 64},
            ]
        },
        status="ok",
        error_msg="",
        latency_ms=5,
    )
    written = MCPUsageRecord.objects.filter(session=session).get()
    assert leaked not in json.dumps(written.request_params)
    assert written.request_params["files"] == [
        {"path": "SKILL.md"},
        {"path": "notes.md"},
    ]
