import uuid

from django.db import models

from tfc.utils.base_model import BaseModel


class AuditAction:
    """Known audit actions. CharField is not DB-enforced, so new actions can be
    added without a migration — but always define them here first."""

    MEMBER_INVITED = "member.invited"
    MEMBER_REMOVED = "member.removed"
    MEMBER_ROLE_UPDATED = "member.role_updated"
    MEMBER_REACTIVATED = "member.reactivated"
    MEMBER_DEACTIVATED = "member.deactivated"
    INVITE_RESENT = "invite.resent"
    INVITE_CANCELLED = "invite.cancelled"
    INVITE_ACCEPTED = "invite.accepted"
    WS_MEMBER_ADDED = "workspace_member.added"
    WS_MEMBER_REMOVED = "workspace_member.removed"
    WS_MEMBER_ROLE_UPDATED = "workspace_member.role_updated"
    STEP_UP_VERIFIED = "step_up.verified"
    WS_MEMBER_REACTIVATED = "workspace_member.reactivated"
    WORKSPACE_CREATED = "workspace.created"
    WORKSPACE_UPDATED = "workspace.updated"
    WORKSPACE_DELETED = "workspace.deleted"
    PASSKEY_REGISTERED = "passkey.registered"
    PASSKEY_DELETED = "passkey.deleted"
    TOTP_ENABLED = "two_factor.totp_enabled"
    TOTP_DISABLED = "two_factor.totp_disabled"
    RECOVERY_CODES_REGENERATED = "two_factor.recovery_codes_regenerated"
    ORG_2FA_POLICY_UPDATED = "organization.two_factor_policy_updated"
    API_KEY_CREATED = "api_key.created"
    API_KEY_ENABLED = "api_key.enabled"
    API_KEY_DISABLED = "api_key.disabled"
    API_KEY_REVOKED = "api_key.revoked"
    SYSTEM_KEY_READ = "api_key.system_read"
    SYSTEM_KEY_ROTATED = "api_key.system_rotated"
    GATEWAY_KEY_CREATED = "gateway_api_key.created"
    GATEWAY_KEY_UPDATED = "gateway_api_key.updated"
    GATEWAY_KEY_REVOKED = "gateway_api_key.revoked"
    # Secret rotation (TH-14033). Not in CHOICES, like the rollout actions:
    # `action` has no DB constraint, so no accounts migration is needed.
    GATEWAY_KEY_SECRET_ROTATED = "gateway_api_key.secret_rotated"
    GATEWAY_KEY_SECRET_GRACE_ENDED = "gateway_api_key.secret_grace_ended"
    GATEWAY_KEY_SECRET_GRACE_EXPIRED = "gateway_api_key.secret_grace_expired"
    # A stored version of the gateway settings put back into use, and a guardrail
    # policy that changed the version in use. Read by the settings history
    # (agentcc/services/org_config_history.py). Not in CHOICES: `action` has no
    # DB constraint, so no accounts migration is needed.
    GATEWAY_SETTINGS_ACTIVATED = "gateway_settings.activated"
    GATEWAY_SETTINGS_GUARDRAILS_CHANGED = "gateway_settings.guardrails_changed"
    USER_PRIVILEGED_CREATED = "user.privileged_created"
    USER_PASSWORD_RESET = "user.password_reset"
    TRACES_DELETED = "traces.deleted"
    TRACES_DELETE_FAILED = "traces.delete_failed"
    TRACES_TAGGED = "traces.tagged"
    EXPORT_SCHEDULE_CHANGED = "export_schedule.changed"
    EXPORT_REQUESTED = "export.requested"
    OBSERVE_COMMENT_CREATED = "observe_comment.created"
    OTLP_FORWARDING_CHANGED = "otlp_forwarding.changed"
    # Try a tool (agentcc/services/mcp_admin.py). Not in CHOICES: `action` has
    # no DB constraint, so no migration is needed.
    MCP_TOOL_RUN_STARTED = "mcp_tool.run_started"
    DATASET_VERSION_SAVED = "dataset.version_saved"
    DATASET_LABEL_MOVED = "dataset.label_moved"
    # Read by the dataset audit history (model_hub/services/dataset_audit.py).
    # Not in CHOICES, so no migration: `action` has no database constraint.
    DATASET_ROWS_DELETED = "dataset.rows_deleted"
    EXPERIMENT_RUN_STARTED = "experiment.run_started"
    DATASET_ITEMS_ADDED_FROM_TRACES = "dataset.items_added_from_traces"
    WAITLIST_GRANTED = "waitlist.granted"
    WAITLIST_REJECTED = "waitlist.rejected"
    DATASET_ACCESS_CHANGED = "dataset.access_changed"
    DATASET_ACCESS_REQUESTED = "dataset.access_requested"
    DATASET_PUBLIC_LINK_CREATED = "dataset.public_link_created"
    DATASET_PUBLIC_LINK_REVOKED = "dataset.public_link_revoked"
    WORKSPACE_SHARING_POLICY_CHANGED = "workspace.sharing_policy_changed"
    # Public dataset links (model_hub/services/dataset_public_links.py).
    # Not in CHOICES: `action` has no DB constraint, so no migration is needed.
    DATASET_SHARE_LINK_CREATED = "dataset.share_link_created"
    DATASET_SHARE_LINK_REVOKED = "dataset.share_link_revoked"

    # User eval template changes (model_hub/services/eval_template_audit.py).
    EVAL_TEMPLATE_CREATED = "eval_template.created"
    EVAL_TEMPLATE_UPDATED = "eval_template.updated"
    EVAL_TEMPLATE_DELETED = "eval_template.deleted"

    # Eval task sampling config changes (tracer/views/eval_task.py, error_analysis.py).
    # Not in CHOICES: `action` has no DB constraint, so no accounts migration is needed.
    EVAL_TASK_SAMPLING_UPDATED = "eval_task.sampling_updated"

    # Omega product rollout changes (omega_rollout/audit.py). Not in CHOICES:
    # `action` is a CharField with no DB constraint, so no accounts migration is needed.
    ROLLOUT_STAGE_CHANGED = "omega_rollout.stage_changed"
    ROLLOUT_PERCENTAGE_CHANGED = "omega_rollout.percentage_changed"
    ROLLOUT_KILLED = "omega_rollout.killed"
    ROLLOUT_RESTORED = "omega_rollout.restored"
    ROLLOUT_ALLOW_SET = "omega_rollout.allow_set"
    ROLLOUT_DENY_SET = "omega_rollout.deny_set"
    ROLLOUT_ACCESS_REMOVED = "omega_rollout.access_removed"
    ROLLOUT_ACCESS_REQUESTED = "omega_rollout.access_requested"
    ROLLOUT_INVITED = "omega_rollout.invited"
    ROLLOUT_REQUEST_DECLINED = "omega_rollout.request_declined"
    ROLLOUT_ACTIONS = frozenset(
        {
            ROLLOUT_STAGE_CHANGED,
            ROLLOUT_PERCENTAGE_CHANGED,
            ROLLOUT_KILLED,
            ROLLOUT_RESTORED,
            ROLLOUT_ALLOW_SET,
            ROLLOUT_DENY_SET,
            ROLLOUT_ACCESS_REMOVED,
            ROLLOUT_ACCESS_REQUESTED,
            ROLLOUT_INVITED,
            ROLLOUT_REQUEST_DECLINED,
        }
    )

    CHOICES = [
        (MEMBER_INVITED, "Member Invited"),
        (MEMBER_REMOVED, "Member Removed"),
        (MEMBER_ROLE_UPDATED, "Member Role Updated"),
        (MEMBER_REACTIVATED, "Member Reactivated"),
        (MEMBER_DEACTIVATED, "Member Deactivated"),
        (INVITE_RESENT, "Invite Resent"),
        (INVITE_CANCELLED, "Invite Cancelled"),
        (WS_MEMBER_ADDED, "Workspace Member Added"),
        (WS_MEMBER_REMOVED, "Workspace Member Removed"),
        (WS_MEMBER_ROLE_UPDATED, "Workspace Member Role Updated"),
        (WAITLIST_GRANTED, "Waitlist Granted"),
        (WAITLIST_REJECTED, "Waitlist Rejected"),
        (STEP_UP_VERIFIED, "Step-up Verified"),
    ]


class AuditScope:
    ORGANIZATION = "organization"
    WORKSPACE = "workspace"

    CHOICES = [
        (ORGANIZATION, "Organization"),
        (WORKSPACE, "Workspace"),
    ]


class AuditLog(BaseModel):
    """Immutable audit trail for RBAC changes."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="audit_logs",
    )
    actor = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    # What happened
    action = models.CharField(max_length=64, choices=AuditAction.CHOICES)
    scope = models.CharField(max_length=32, choices=AuditScope.CHOICES)

    # Target entity ID — can reference User, OrganizationInvite, Workspace,
    # etc. depending on the action. Not a ForeignKey because it spans tables.
    target_id = models.UUIDField(db_index=True)

    # Before/after snapshot
    changes = models.JSONField(default=dict, blank=True)

    # Extra context (IP, user-agent, invite token, etc.)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "accounts_audit_log"
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=["organization", "scope", "-created_at"],
                name="audit_org_scope_ts",
            ),
        ]

    def __str__(self):
        return f"{self.action} by {self.actor_id} at {self.created_at}"
