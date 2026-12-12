import uuid

from django.db import models

from tfc.utils.base_model import BaseModel


class AuditAction:
    """Known audit actions. CharField is not DB-enforced, so new actions can be
    added without a migration — but always define them here first."""

    DATASET_SHARE_LINK_CREATED = "dataset.share_link_created"
    DATASET_SHARE_LINK_REVOKED = "dataset.share_link_revoked"
    DATASET_ACCESS_CHANGED = "dataset.access_changed"
    DATASET_ACCESS_REQUESTED = "dataset.access_requested"
    WORKSPACE_SHARING_POLICY_CHANGED = "workspace.sharing_policy_changed"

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
    GATEWAY_KEY_CREATED = "gateway_api_key.created"
    GATEWAY_KEY_UPDATED = "gateway_api_key.updated"
    GATEWAY_KEY_REVOKED = "gateway_api_key.revoked"
    USER_PRIVILEGED_CREATED = "user.privileged_created"
    TRACES_DELETED = "traces.deleted"
    TRACES_DELETE_FAILED = "traces.delete_failed"
    TRACES_TAGGED = "traces.tagged"
    EXPORT_SCHEDULE_CHANGED = "export_schedule.changed"
    EXPORT_REQUESTED = "export.requested"
    OBSERVE_COMMENT_CREATED = "observe_comment.created"
    OTLP_FORWARDING_CHANGED = "otlp_forwarding.changed"
    DATASET_ITEMS_ADDED_FROM_TRACES = "dataset.items_added_from_traces"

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

    # Omega product rollout changes (omega_rollout/audit.py, READINESS 3.13), written under the
    # operator's org and the target org. Not in CHOICES: adding them there changes the field's
    # choices and needs an accounts migration, which three lanes would otherwise number 0026 at once.
    # `action` is a CharField with no database constraint, so these values store as they are.
    # Scheduled export changes (tracer/views/export_schedule.py). Not in CHOICES, so no
    # migration: `action` is a CharField with no database constraint. The metadata never
    # holds a destination or credential value.
    EXPORT_SCHEDULE_CHANGED = "tracer.export_schedule_changed"
    # A bulk trace export started through the public API. Not in CHOICES, so no
    # migration. The metadata holds ids, the window and the format only.
    EXPORT_REQUESTED = "tracer.export_requested"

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

    # Like rollout actions, these do not change field choices or storage.
    GATEWAY_KEY_CREATED = "gateway_key.created"
    GATEWAY_KEY_REVOKED = "gateway_key.revoked"
    GATEWAY_KEY_ROTATED = "gateway_key.rotated"

    # Dataset events use the same append-only storage, without changing choices.
    DATASET_VERSION_SAVED = "dataset.version_saved"
    DATASET_LABEL_MOVED = "dataset.label_moved"
    DATASET_ROWS_DELETED = "dataset.rows_deleted"
    EXPERIMENT_RUN_STARTED = "experiment.run_started"
    # Public API rows added from a project's traces or spans; ids only, no content.
    DATASET_ITEMS_ADDED_FROM_TRACES = "dataset.items_added_from_traces"

    # Public API trace erasure; records trace ids only, never trace content.
    TRACES_DELETED = "tracer.traces_deleted"
    # A trace delete that could not be completed (the traces stay live); records
    # the failed trace ids and count only, so a retry can be traced.
    TRACES_DELETE_FAILED = "tracer.traces_delete_failed"
    # Public API trace tagging; records the changed trace ids, their count and
    # the tag strings added and removed, never trace content.
    TRACES_TAGGED = "tracer.traces_tagged"
    # A project's OTLP forwarding destination changed or was removed; records
    # the change kind and flags only, never the destination URL or header values.
    OTLP_FORWARDING_CHANGED = "tracer.otlp_forwarding_changed"
    # A comment added to a trace, span or session through the public API;
    # records ids only (comment, project, target, mentioned users), never the
    # comment text.
    OBSERVE_COMMENT_CREATED = "observe.comment_created"

    # A connector's host selector (the customer's own host, such as a Weaviate
    # cluster URL) was changed and its stored key detached
    # (agentcc/services/connector_catalog.py). Not in CHOICES, so no migration;
    # the metadata names the server and the part, never a value.
    MCP_HOST_SELECTOR_CHANGED = "agentcc.mcp_host_selector_changed"

    # A person re-proved their credential in a session (accounts/services/step_up.py). Stored as
    # given, like the actions above: `action` has no database constraint.
    STEP_UP_VERIFIED = "step_up.verified"

    # Permanent cascading deletion of an AnnotationQueue (model_hub/views/annotation_queues.py).
    # Not in CHOICES, so no migration: `action` has no database constraint.
    ANNOTATION_QUEUE_HARD_DELETE = "annotation_queue.hard_delete"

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
