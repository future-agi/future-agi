import uuid

import structlog
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    AnnotationExportFormat,
    AnnotationExportJobStatus,
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    AssignmentStrategy,
    AutomationRuleTriggerFrequency,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.utils.base_model import BaseModel

logger = structlog.get_logger(__name__)

VALID_STATUS_TRANSITIONS = {
    AnnotationQueueStatusChoices.DRAFT.value: {
        AnnotationQueueStatusChoices.ACTIVE.value,
    },
    AnnotationQueueStatusChoices.ACTIVE.value: {
        AnnotationQueueStatusChoices.PAUSED.value,
        AnnotationQueueStatusChoices.COMPLETED.value,
    },
    AnnotationQueueStatusChoices.PAUSED.value: {
        AnnotationQueueStatusChoices.ACTIVE.value,
        AnnotationQueueStatusChoices.COMPLETED.value,
    },
    AnnotationQueueStatusChoices.COMPLETED.value: {
        AnnotationQueueStatusChoices.ACTIVE.value,
        AnnotationQueueStatusChoices.PAUSED.value,
    },
}

ANNOTATOR_ROLE_PRIORITY = [
    AnnotatorRole.MANAGER.value,
    AnnotatorRole.REVIEWER.value,
    AnnotatorRole.ANNOTATOR.value,
]
FULL_ACCESS_QUEUE_ROLES = list(ANNOTATOR_ROLE_PRIORITY)


def normalize_annotator_roles(value, default=AnnotatorRole.ANNOTATOR.value):
    """Return a stable, valid role list from legacy strings or new arrays."""
    if value is None or value == "":
        raw_roles = []
    elif isinstance(value, str):
        raw_roles = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_roles = list(value)
    else:
        raw_roles = []

    valid_roles = {role.value for role in AnnotatorRole}
    roles = []
    for role in raw_roles:
        if role in valid_roles and role not in roles:
            roles.append(role)

    if not roles and default:
        roles = [default]

    return [role for role in ANNOTATOR_ROLE_PRIORITY if role in roles] + [
        role for role in roles if role not in ANNOTATOR_ROLE_PRIORITY
    ]


def primary_annotator_role(roles):
    normalized = normalize_annotator_roles(roles)
    return normalized[0] if normalized else AnnotatorRole.ANNOTATOR.value


def annotation_queue_role_q(*roles):
    """Match memberships where a role is stored in legacy `role` or new `roles`."""
    normalized = normalize_annotator_roles(
        list(roles),
        default=None,
    )
    query = Q(role__in=normalized)
    for role in normalized:
        query |= Q(roles__contains=[role])
    return query


def is_current_queue_scope_member(queue, user) -> bool:
    """Return whether *user* is a current member of *queue*'s org and workspace."""
    if queue is None or user is None or getattr(user, "is_active", True) is False:
        return False

    organization = getattr(queue, "organization", None)
    if organization is None:
        return False

    can_access_org = getattr(user, "can_access_organization", None)
    if not callable(can_access_org) or not can_access_org(organization):
        return False

    workspace = getattr(queue, "workspace", None)
    if workspace is not None:
        can_access_ws = getattr(user, "can_access_workspace", None)
        if not callable(can_access_ws) or not can_access_ws(workspace):
            return False

    return True


class AnnotationQueue(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    instructions = models.TextField(null=True, blank=True)
    # Written only by the scoped result-review endpoint, never generic queue CRUD.
    metadata = models.JSONField(default=dict, db_default={}, blank=True)
    mode = models.CharField(
        max_length=20,
        choices=[("standard", "Standard"), ("pairwise", "Pairwise")],
        default="standard",
        db_default="standard",
    )
    status = models.CharField(
        max_length=20,
        choices=AnnotationQueueStatusChoices.get_choices(),
        default=AnnotationQueueStatusChoices.DRAFT.value,
    )
    assignment_strategy = models.CharField(
        max_length=20,
        choices=AssignmentStrategy.get_choices(),
        default=AssignmentStrategy.MANUAL.value,
    )
    annotations_required = models.IntegerField(default=1)
    reservation_timeout_minutes = models.IntegerField(default=60)
    requires_review = models.BooleanField(default=False)
    auto_assign = models.BooleanField(
        default=False,
        help_text="When enabled, all queue members can annotate any item without explicit assignment.",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="annotation_queues",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="annotation_queues",
        null=True,
        blank=True,
    )
    project = models.ForeignKey(
        "tracer.Project",
        on_delete=models.CASCADE,
        related_name="annotation_queues",
        null=True,
        blank=True,
    )
    dataset = models.ForeignKey(
        "model_hub.Dataset",
        on_delete=models.CASCADE,
        related_name="annotation_queues",
        null=True,
        blank=True,
    )
    agent_definition = models.ForeignKey(
        "simulate.AgentDefinition",
        on_delete=models.CASCADE,
        related_name="annotation_queues",
        null=True,
        blank=True,
    )
    is_default = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_annotation_queues",
    )
    labels = models.ManyToManyField(
        AnnotationsLabels,
        through="AnnotationQueueLabel",
        related_name="queues",
        blank=True,
    )
    annotators = models.ManyToManyField(
        User,
        through="AnnotationQueueAnnotator",
        related_name="assigned_annotation_queues",
        blank=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"],
                condition=Q(
                    deleted=False,
                    project__isnull=True,
                    dataset__isnull=True,
                    agent_definition__isnull=True,
                ),
                name="unique_active_queue_name_org",
            ),
            models.UniqueConstraint(
                fields=["organization", "name", "project"],
                condition=Q(deleted=False, project__isnull=False),
                name="unique_active_queue_name_org_project",
            ),
            models.UniqueConstraint(
                fields=["organization", "name", "dataset"],
                condition=Q(deleted=False, dataset__isnull=False),
                name="unique_active_queue_name_org_dataset",
            ),
            models.UniqueConstraint(
                fields=["organization", "name", "agent_definition"],
                condition=Q(deleted=False, agent_definition__isnull=False),
                name="unique_active_queue_name_org_agent",
            ),
            models.UniqueConstraint(
                fields=["project"],
                condition=Q(deleted=False, is_default=True, project__isnull=False),
                name="unique_default_queue_per_project",
            ),
            models.UniqueConstraint(
                fields=["dataset"],
                condition=Q(deleted=False, is_default=True, dataset__isnull=False),
                name="unique_default_queue_per_dataset",
            ),
            models.UniqueConstraint(
                fields=["agent_definition"],
                condition=Q(
                    deleted=False, is_default=True, agent_definition__isnull=False
                ),
                name="unique_default_queue_per_agent",
            ),
        ]

    def __str__(self):
        return f"AnnotationQueue: {self.name}"

    def save(self, *args, **kwargs):
        is_new = self._state.adding
        super().save(*args, **kwargs)

        if not is_new or not self.created_by_id:
            return

        creator = self.created_by if self.is_default else None
        if creator is not None and not is_current_queue_scope_member(self, creator):
            logger.debug(
                "default_queue_creator_membership_skipped_non_member",
                queue_id=str(self.id),
                user_id=str(self.created_by_id),
            )
            return

        AnnotationQueueAnnotator.objects.get_or_create(
            queue=self,
            user_id=self.created_by_id,
            defaults={
                "role": AnnotatorRole.MANAGER.value,
                "roles": FULL_ACCESS_QUEUE_ROLES,
            },
        )


class ReviewInvite(models.Model):
    """A bounded capability; the bearer is returned once and never persisted."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue = models.ForeignKey(
        AnnotationQueue, on_delete=models.CASCADE, related_name="review_invites"
    )
    email = models.EmailField()
    token_hash = models.CharField(max_length=64, unique=True)
    item_ids = models.JSONField(default=list)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)


class ReviewResultItem(models.Model):
    """Server-owned snapshot: generic item metadata is not an authority."""

    item = models.OneToOneField(
        "QueueItem",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="review_result",
    )
    run = models.ForeignKey(
        "ExperimentRun", on_delete=models.CASCADE, related_name="review_items"
    )
    # Pairwise reviews compare ``run`` (side A) with ``pair_run`` (side B).
    pair_run = models.ForeignKey(
        "ExperimentRun",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="review_pair_items",
    )
    example_id = models.UUIDField()
    content = models.JSONField(default=dict)


class ReviewAnswer(models.Model):
    invite = models.ForeignKey(
        ReviewInvite, on_delete=models.CASCADE, related_name="answers"
    )
    item = models.ForeignKey(
        "QueueItem", on_delete=models.CASCADE, related_name="outside_answers"
    )
    values = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invite", "item"], name="unique_review_invite_item"
            )
        ]


class AnnotationQueueLabel(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue = models.ForeignKey(
        AnnotationQueue,
        on_delete=models.CASCADE,
        related_name="queue_labels",
    )
    label = models.ForeignKey(
        AnnotationsLabels,
        on_delete=models.CASCADE,
        related_name="queue_memberships",
    )
    # Labels are optional to fill unless a queue owner explicitly marks them
    # required. Marking a label required is a gated feature, so the default
    # must stay off — otherwise every plainly-added label trips the gate.
    required = models.BooleanField(default=False)
    order = models.IntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue", "label"],
                condition=Q(deleted=False),
                name="unique_active_queue_label",
            )
        ]

    def __str__(self):
        return f"QueueLabel: {self.queue_id} - {self.label_id}"


class AnnotationQueueAnnotator(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue = models.ForeignKey(
        AnnotationQueue,
        on_delete=models.CASCADE,
        related_name="queue_annotators",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="annotation_queue_assignments",
    )
    role = models.CharField(
        max_length=20,
        choices=AnnotatorRole.get_choices(),
        default=AnnotatorRole.ANNOTATOR.value,
    )
    roles = models.JSONField(default=list, blank=True)

    @property
    def normalized_roles(self):
        return normalize_annotator_roles(self.roles or self.role)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue", "user"],
                condition=Q(deleted=False),
                name="unique_active_queue_annotator",
            )
        ]

    def __str__(self):
        return f"QueueAnnotator: {self.queue_id} - {self.user_id} ({self.role})"


def user_has_annotation_queue_admin_access(queue, user):
    """Org admins/owners and workspace admins manage queues in their scope."""
    if not queue or not user or not getattr(user, "is_active", False):
        return False

    organization = getattr(queue, "organization", None)
    if organization and user.has_global_workspace_access(organization):
        return True

    workspace = getattr(queue, "workspace", None)
    if not workspace:
        return False

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import (
        WorkspaceMembership,
        seat_admits_workspace_admin,
    )

    # A workspace row counts only alongside an active membership of the
    # workspace's organization, as in the central RBAC helpers.
    org_member_ids = OrganizationMembership.no_workspace_objects.filter(
        user=user,
        organization_id=workspace.organization_id,
        is_active=True,
    ).values("user_id")
    membership = (
        WorkspaceMembership.no_workspace_objects.filter(
            Q(user_id__in=org_member_ids),
            workspace=workspace,
            user=user,
            is_active=True,
        )
        .order_by("-updated_at")
        .first()
    )
    return bool(membership and seat_admits_workspace_admin(membership))


def annotation_queue_scope_users(queue):
    """Active users who may hold a role on ``queue`` right now.

    A user counts when they have an active membership of the queue's
    organization and, for a workspace queue, either an active row in that
    workspace or an organization Admin/Owner membership (global workspace
    access). This is the set the annotator picker offers
    (``develop_annotations`` user list). ``User.organization`` alone never
    counts, and neither does a workspace row without the organization row.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    org_memberships = OrganizationMembership.no_workspace_objects.filter(
        organization_id=queue.organization_id,
        is_active=True,
    )
    users = User.objects.filter(
        is_active=True,
        id__in=org_memberships.values("user_id"),
    )
    if not queue.workspace_id:
        return users

    workspace_member_ids = WorkspaceMembership.no_workspace_objects.filter(
        workspace_id=queue.workspace_id,
        is_active=True,
    ).values("user_id")
    org_admin_ids = org_memberships.filter(_org_admin_membership_q()).values("user_id")
    return users.filter(Q(id__in=workspace_member_ids) | Q(id__in=org_admin_ids))


def _org_admin_membership_q():
    """Organization memberships with global workspace access: Admin and above,
    or a legacy Admin/Owner role on a row without a numeric level."""
    from tfc.constants.levels import Level

    legacy_admin = Q(level__isnull=True, role__in=["Admin", "Owner"])
    return Q(level__gte=Level.ADMIN) | legacy_admin


def annotation_queues_in_user_scope_q(user, queue_path=""):
    """``Q`` matching the annotation queues ``user`` is still in scope for.

    The per-user side of ``annotation_queue_scope_users``: an active
    membership of the queue's organization and, for a workspace queue, an
    active row in that workspace or an organization Admin/Owner membership.
    ``queue_path`` is the lookup from the filtered model to the queue, e.g.
    ``"queue"`` on ``QueueItem`` or ``AnnotationQueueAnnotator``.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    prefix = f"{queue_path}__" if queue_path else ""
    org_memberships = OrganizationMembership.no_workspace_objects.filter(
        user=user,
        is_active=True,
    )
    org_ids = org_memberships.values("organization_id")
    admin_org_ids = org_memberships.filter(_org_admin_membership_q()).values(
        "organization_id"
    )
    workspace_ids = WorkspaceMembership.no_workspace_objects.filter(
        user=user,
        is_active=True,
    ).values("workspace_id")

    in_org = Q(**{f"{prefix}organization__in": org_ids})
    no_workspace = Q(**{f"{prefix}workspace__isnull": True})
    in_workspace = Q(**{f"{prefix}workspace__in": workspace_ids})
    org_admin = Q(**{f"{prefix}organization__in": admin_org_ids})
    return in_org & (no_workspace | in_workspace | org_admin)


def active_queue_annotators(queue, queryset=None):
    """Live ``AnnotationQueueAnnotator`` rows of ``queue`` whose user is still
    in the queue's scope (see ``annotation_queue_scope_users``).

    Removing someone from the organization or workspace leaves their queue row
    in place, so every path that assigns, mentions or notifies queue members
    reads them through this filter.
    """
    if queryset is None:
        queryset = AnnotationQueueAnnotator.objects.filter(queue=queue)
    return queryset.filter(
        deleted=False,
        user_id__in=annotation_queue_scope_users(queue).values("id"),
    )


def annotation_queue_effective_roles(queue, user, membership=None):
    """Return explicit queue roles, or manager-equivalent admin roles."""
    if not queue or not user or not getattr(user, "is_active", False):
        return []

    if user_has_annotation_queue_admin_access(queue, user):
        return list(FULL_ACCESS_QUEUE_ROLES)

    if membership is None:
        membership = (
            AnnotationQueueAnnotator.objects.filter(
                queue=queue,
                user=user,
                deleted=False,
            )
            .order_by("-updated_at")
            .first()
        )
    if membership:
        return membership.normalized_roles

    return []


# Source FK field name mapping for QueueItem
SOURCE_TYPE_FK_MAP = {
    QueueItemSourceType.DATASET_ROW.value: "dataset_row",
    QueueItemSourceType.TRACE.value: "trace",
    QueueItemSourceType.OBSERVATION_SPAN.value: "observation_span",
    QueueItemSourceType.PROTOTYPE_RUN.value: "prototype_run",
    QueueItemSourceType.CALL_EXECUTION.value: "call_execution",
    QueueItemSourceType.TRACE_SESSION.value: "trace_session",
}


# Unlike PostgreSQL source PKs, collector IDs are unique only within a project.
PROJECT_SCOPED_QUEUE_FKS = ("trace", "observation_span", "trace_session")


class QueueItem(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue = models.ForeignKey(
        AnnotationQueue,
        on_delete=models.CASCADE,
        related_name="items",
    )
    source_type = models.CharField(
        max_length=50,
        choices=QueueItemSourceType.get_choices() + [("pairwise", "Pairwise")],
    )
    # Validated source references, not snapshots. Each holds source_type/source_id
    # and, for collector sources, the resolved project_id to disambiguate IDs.
    source_a = models.JSONField(null=True, blank=True)
    source_b = models.JSONField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=QueueItemStatus.get_choices(),
        default=QueueItemStatus.PENDING.value,
    )
    priority = models.IntegerField(default=0)
    order = models.IntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    # Deprecated: single-assignee FK. Use assigned_users M2M instead.
    assigned_to = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_queue_items",
    )
    assigned_users = models.ManyToManyField(
        User,
        through="QueueItemAssignment",
        related_name="multi_assigned_queue_items",
        blank=True,
    )

    # Reservation fields
    reserved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reserved_queue_items",
    )
    reserved_at = models.DateTimeField(null=True, blank=True)
    reservation_expires_at = models.DateTimeField(null=True, blank=True)

    # Review fields
    review_status = models.CharField(max_length=20, null=True, blank=True)
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_queue_items",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(null=True, blank=True)

    # Source references — only one populated per item
    dataset_row = models.ForeignKey(
        "model_hub.Row",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
    )
    trace = models.ForeignKey(
        "tracer.Trace",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
        db_constraint=False,  # CH scale: SCALE_ARCHITECTURE.md §9a
    )
    observation_span = models.ForeignKey(
        "tracer.ObservationSpan",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
        db_constraint=False,  # CH scale: SCALE_ARCHITECTURE.md §9a
    )
    prototype_run = models.ForeignKey(
        "model_hub.RunPrompter",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
    )
    call_execution = models.ForeignKey(
        "simulate.CallExecution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
    )
    trace_session = models.ForeignKey(
        "tracer.TraceSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
        db_constraint=False,  # CH scale: SCALE_ARCHITECTURE.md §9a
    )

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="queue_items",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="queue_items",
        null=True,
        blank=True,
    )
    # Part of a collector source's identity; also scopes its render/list reads.
    # Retain the soft ID if a project is erased: clearing it would conflate
    # different projects' IDs with each other and with unresolved legacy rows.
    project = models.ForeignKey(
        "tracer.Project",
        on_delete=models.DO_NOTHING,
        related_name="+",
        null=True,
        blank=True,
        db_constraint=False,  # CH scale: SCALE_ARCHITECTURE.md §9a
    )
    # Denormalized render payload for the items grid, captured at add time from
    # the source object the add path has already resolved (so it costs no extra
    # read). Rendering a page used to mean one ``spans FINAL`` merge per page —
    # ~1.5-2.3s on a large voice project — to show a name and two 200-char
    # previews (TH-7211). Project-scoping alone does not fix it: the ``spans``
    # PK is (project_id, observation_type, service_name, start_time) and only
    # the first column is constrained, so every partition still merges.
    #
    # A queue item is a snapshot of a TERMINAL source (``add_items`` refuses a
    # trace whose root span is still running), so this never goes stale in
    # normal operation. It is a cache, not a source of truth: NULL means "not
    # captured" and the serializer falls back to the live read, and the
    # annotate/detail path always reads live so an opened item shows the truth
    # even if its source was deleted after capture.
    source_preview = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["queue", "status"]),
            models.Index(fields=["queue", "source_type"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["queue", "dataset_row"],
                condition=Q(deleted=False, dataset_row__isnull=False),
                name="unique_queue_dataset_row",
            ),
            models.UniqueConstraint(
                fields=["queue", "prototype_run"],
                condition=Q(deleted=False, prototype_run__isnull=False),
                name="unique_queue_prototype_run",
            ),
            models.UniqueConstraint(
                fields=["queue", "call_execution"],
                condition=Q(deleted=False, call_execution__isnull=False),
                name="unique_queue_call_execution",
            ),
            models.UniqueConstraint(
                fields=["queue", "project", "trace"],
                condition=Q(deleted=False, project__isnull=False, trace__isnull=False),
                name="unique_queue_project_trace",
            ),
            models.UniqueConstraint(
                fields=["queue", "trace"],
                condition=Q(deleted=False, project__isnull=True, trace__isnull=False),
                name="unique_queue_legacy_trace",
            ),
            models.UniqueConstraint(
                fields=["queue", "project", "observation_span"],
                condition=Q(
                    deleted=False,
                    project__isnull=False,
                    observation_span__isnull=False,
                ),
                name="unique_queue_project_observation_span",
            ),
            models.UniqueConstraint(
                fields=["queue", "observation_span"],
                condition=Q(
                    deleted=False,
                    project__isnull=True,
                    observation_span__isnull=False,
                ),
                name="unique_queue_legacy_observation_span",
            ),
            models.UniqueConstraint(
                fields=["queue", "project", "trace_session"],
                condition=Q(
                    deleted=False,
                    project__isnull=False,
                    trace_session__isnull=False,
                ),
                name="unique_queue_project_trace_session",
            ),
            models.UniqueConstraint(
                fields=["queue", "trace_session"],
                condition=Q(
                    deleted=False,
                    project__isnull=True,
                    trace_session__isnull=False,
                ),
                name="unique_queue_legacy_trace_session",
            ),
        ]

    def clean(self):
        super().clean()
        if self.source_type == "pairwise":
            if (
                not self.queue_id
                or self.queue.mode != "pairwise"
                or not self.source_a
                or not self.source_b
            ):
                raise ValidationError(
                    "Pairwise items require a pairwise queue and two sources."
                )
            if self.source_a == self.source_b:
                raise ValidationError("A pair must contain two different sources.")
            if any(
                getattr(self, f"{field}_id") for field in SOURCE_TYPE_FK_MAP.values()
            ):
                raise ValidationError(
                    "Pairwise items cannot have single-source references."
                )
            return
        if (
            (self.queue_id and self.queue.mode == "pairwise")
            or self.source_a
            or self.source_b
        ):
            raise ValidationError("Standard items cannot contain pairwise sources.")
        fk_field = SOURCE_TYPE_FK_MAP.get(self.source_type)
        if not fk_field:
            raise ValidationError(f"Invalid source_type: {self.source_type}")
        if getattr(self, f"{fk_field}_id") is None:
            raise ValidationError(
                f"source_type '{self.source_type}' requires '{fk_field}' to be set."
            )
        # Ensure no other source FK is set
        for _st, field in SOURCE_TYPE_FK_MAP.items():
            if field != fk_field and getattr(self, f"{field}_id") is not None:
                raise ValidationError(
                    f"Only '{fk_field}' should be set for source_type '{self.source_type}', "
                    f"but '{field}' is also set."
                )

    def __str__(self):
        return f"QueueItem: {self.id} ({self.source_type})"


class QueueItemAssignment(BaseModel):
    """Through model for multi-annotator assignment on queue items."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue_item = models.ForeignKey(
        QueueItem,
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="queue_item_assignments",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue_item", "user"],
                condition=Q(deleted=False),
                name="unique_active_queue_item_assignment",
            )
        ]

    def __str__(self):
        return f"QueueItemAssignment: {self.queue_item_id} - {self.user_id}"


class PairwiseAnnotation(BaseModel):
    """One editable A/B/tie vote per pair and reviewer, separate from label scores."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue_item = models.ForeignKey(
        QueueItem, on_delete=models.CASCADE, related_name="pairwise_annotations"
    )
    annotator = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="pairwise_annotations"
    )
    choice = models.CharField(
        max_length=3, choices=[("A", "A"), ("B", "B"), ("tie", "Tie")]
    )
    comment = models.TextField(blank=True, default="")
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="pairwise_annotations"
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="pairwise_annotations",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue_item", "annotator"],
                condition=Q(deleted=False),
                name="unique_active_pairwise_vote",
            ),
            models.CheckConstraint(
                condition=Q(choice__in=["A", "B", "tie"]),
                name="valid_pairwise_vote_choice",
            ),
        ]


class ItemAnnotation(BaseModel):
    """Stores one annotation value per label per item per annotator."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue_item = models.ForeignKey(
        QueueItem,
        on_delete=models.CASCADE,
        related_name="annotations",
    )
    annotator = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="item_annotations",
    )
    label = models.ForeignKey(
        AnnotationsLabels,
        on_delete=models.CASCADE,
        related_name="item_annotations",
    )
    value = models.JSONField(default=dict)
    score_source = models.CharField(max_length=20, default="human")
    notes = models.TextField(null=True, blank=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="item_annotations",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="item_annotations",
        null=True,
        blank=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue_item", "annotator", "label"],
                condition=Q(deleted=False),
                name="unique_item_annotation_per_label_per_annotator",
            )
        ]
        indexes = [
            models.Index(fields=["queue_item", "annotator"]),
        ]

    def __str__(self):
        return f"ItemAnnotation: {self.id} (item={self.queue_item_id}, label={self.label_id})"


class QueueItemNote(BaseModel):
    """Stores one whole-item annotation note per item per annotator."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue_item = models.ForeignKey(
        QueueItem,
        on_delete=models.CASCADE,
        related_name="item_notes",
    )
    annotator = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="annotation_queue_item_notes",
    )
    notes = models.TextField(blank=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="annotation_queue_item_notes",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="annotation_queue_item_notes",
        null=True,
        blank=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue_item", "annotator"],
                condition=Q(deleted=False),
                name="unique_active_queue_item_note_per_annotator",
            )
        ]
        indexes = [
            models.Index(fields=["queue_item", "annotator"]),
            models.Index(fields=["queue_item", "updated_at"]),
        ]

    def __str__(self):
        return f"QueueItemNote: {self.id} (item={self.queue_item_id})"


class QueueItemReviewThread(BaseModel):
    """A review issue scoped to an item, label, or one annotator's score."""

    ACTION_COMMENT = "comment"
    ACTION_APPROVE = "approve"
    ACTION_REQUEST_CHANGES = "request_changes"
    ACTION_CHOICES = [
        (ACTION_COMMENT, "Comment"),
        (ACTION_APPROVE, "Approve"),
        (ACTION_REQUEST_CHANGES, "Request Changes"),
    ]

    SCOPE_ITEM = "item"
    SCOPE_LABEL = "label"
    SCOPE_SCORE = "score"
    SCOPE_CHOICES = [
        (SCOPE_ITEM, "Item"),
        (SCOPE_LABEL, "Label"),
        (SCOPE_SCORE, "Score"),
    ]

    STATUS_OPEN = "open"
    STATUS_ADDRESSED = "addressed"
    STATUS_RESOLVED = "resolved"
    STATUS_REOPENED = "reopened"
    STATUS_CHOICES = [
        (STATUS_OPEN, "Open"),
        (STATUS_ADDRESSED, "Addressed"),
        (STATUS_RESOLVED, "Resolved"),
        (STATUS_REOPENED, "Reopened"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue_item = models.ForeignKey(
        QueueItem,
        on_delete=models.CASCADE,
        related_name="review_threads",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_annotation_review_threads",
    )
    label = models.ForeignKey(
        AnnotationsLabels,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="review_threads",
    )
    target_annotator = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="targeted_annotation_review_threads",
    )
    action = models.CharField(
        max_length=30,
        choices=ACTION_CHOICES,
        default=ACTION_COMMENT,
    )
    scope = models.CharField(
        max_length=20,
        choices=SCOPE_CHOICES,
        default=SCOPE_ITEM,
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_OPEN,
    )
    blocking = models.BooleanField(default=False)
    addressed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="addressed_annotation_review_threads",
    )
    addressed_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resolved_annotation_review_threads",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    reopened_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reopened_annotation_review_threads",
    )
    reopened_at = models.DateTimeField(null=True, blank=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="annotation_review_threads",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="annotation_review_threads",
        null=True,
        blank=True,
    )

    class Meta:
        indexes = [
            models.Index(fields=["queue_item", "status"]),
            models.Index(fields=["queue_item", "blocking", "status"]),
            models.Index(fields=["queue_item", "target_annotator"]),
            models.Index(fields=["queue_item", "label"]),
        ]

    def __str__(self):
        return f"QueueItemReviewThread: {self.id} (item={self.queue_item_id})"


class QueueItemReviewComment(BaseModel):
    """Auditable reviewer feedback for a queue item.

    ``QueueItem.review_notes`` is kept as the latest summary for list/export
    compatibility. This table stores the full review trail, including
    optional label-level feedback.
    """

    ACTION_COMMENT = "comment"
    ACTION_APPROVE = "approve"
    ACTION_REQUEST_CHANGES = "request_changes"
    ACTION_ADDRESSED = "addressed"
    ACTION_RESOLVE = "resolve"
    ACTION_REOPEN = "reopen"
    ACTION_CHOICES = [
        (ACTION_COMMENT, "Comment"),
        (ACTION_APPROVE, "Approve"),
        (ACTION_REQUEST_CHANGES, "Request Changes"),
        (ACTION_ADDRESSED, "Addressed"),
        (ACTION_RESOLVE, "Resolve"),
        (ACTION_REOPEN, "Reopen"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    thread = models.ForeignKey(
        QueueItemReviewThread,
        on_delete=models.CASCADE,
        related_name="comments",
        null=True,
        blank=True,
    )
    queue_item = models.ForeignKey(
        QueueItem,
        on_delete=models.CASCADE,
        related_name="review_comments",
    )
    reviewer = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="annotation_review_comments",
    )
    label = models.ForeignKey(
        AnnotationsLabels,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="review_comments",
    )
    target_annotator = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="targeted_annotation_review_comments",
    )
    mentioned_users = models.ManyToManyField(
        User,
        blank=True,
        related_name="mentioned_annotation_review_comments",
    )
    action = models.CharField(
        max_length=30,
        choices=ACTION_CHOICES,
        default=ACTION_COMMENT,
    )
    comment = models.TextField()
    reactions = models.JSONField(default=dict, blank=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="annotation_review_comments",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="annotation_review_comments",
        null=True,
        blank=True,
    )

    class Meta:
        indexes = [
            models.Index(fields=["queue_item", "created_at"]),
            models.Index(fields=["queue_item", "label"]),
            models.Index(fields=["queue_item", "target_annotator"]),
            models.Index(fields=["thread", "created_at"]),
        ]

    def __str__(self):
        return f"QueueItemReviewComment: {self.id} (item={self.queue_item_id})"


class AutomationRule(BaseModel):
    """Rule-based, sampled routing to a queue or dataset, a webhook, or trace tags."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    queue = models.ForeignKey(
        AnnotationQueue,
        on_delete=models.CASCADE,
        related_name="automation_rules",
        null=True,
        blank=True,
    )
    destination = models.CharField(
        max_length=20,
        choices=[
            ("queue", "Annotation queue"),
            ("dataset", "Dataset"),
            ("webhook", "Webhook"),
            ("add_tags", "Add tags"),
        ],
        default="queue",
        db_default="queue",
    )
    # Webhook action: public https URL and an HMAC signing secret stored
    # encrypted at rest. action_config holds per-action options (webhook
    # include_io/rate_limit_per_hour, add_tags tags).
    webhook_url = models.URLField(
        max_length=2048, blank=True, default="", db_default=""
    )
    webhook_secret = models.TextField(blank=True, default="", db_default="")
    action_config = models.JSONField(default=dict, db_default={}, blank=True)
    sampling_rate = models.FloatField(default=100, db_default=100)
    project = models.ForeignKey(
        "tracer.Project",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="automation_rules",
    )
    dataset = models.ForeignKey(
        "model_hub.Dataset",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="destination_automation_rules",
    )
    column_span_mapping = models.JSONField(default=list, db_default=[], blank=True)
    source_type = models.CharField(
        max_length=50,
        choices=QueueItemSourceType.get_choices(),
    )
    conditions = models.JSONField(default=dict)
    enabled = models.BooleanField(default=True)
    trigger_frequency = models.CharField(
        max_length=20,
        choices=AutomationRuleTriggerFrequency.get_choices(),
        default=AutomationRuleTriggerFrequency.MANUAL.value,
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="automation_rules",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_automation_rules",
    )
    last_triggered_at = models.DateTimeField(null=True, blank=True)
    trigger_count = models.IntegerField(default=0)
    # Historical execution counts cannot be converted into item counts. This
    # counter starts at zero and only counts confirmed inserts after migration.
    routed_count = models.PositiveBigIntegerField(default=0, db_default=0)

    class Meta(BaseModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=models.Q(sampling_rate__gte=0, sampling_rate__lte=100),
                name="automation_sampling_rate_range",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(destination="queue", queue__isnull=False)
                    | models.Q(destination="dataset", dataset__isnull=False)
                    | (
                        models.Q(destination="webhook", project__isnull=False)
                        & ~models.Q(webhook_url="")
                        & ~models.Q(webhook_secret="")
                    )
                    | models.Q(destination="add_tags", project__isnull=False)
                ),
                name="automation_destination_present",
            ),
        ]

    def __str__(self):
        return f"AutomationRule: {self.name} ({self.destination})"


class AutomationRuleReceipt(models.Model):
    """Durable routing identity, independent of a destination item's lifetime.

    Receipts are internal to the locked evaluator, not workspace-managed API
    objects. Every lookup is constrained by the already-authorized rule.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    rule = models.ForeignKey(
        AutomationRule, on_delete=models.CASCADE, related_name="routing_receipts"
    )
    source_type = models.CharField(max_length=50)
    source_scope = models.CharField(max_length=255, default="")
    source_id = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["rule", "source_type", "source_scope", "source_id"],
                name="automation_rule_source_receipt_unique",
            )
        ]


class AnnotationNotificationState(BaseModel):
    """Per-user state for the annotation digest emails.

    Tracks two cadences:
    - **Realtime (every 15min cron):** when ``last_realtime_digest_at`` is
      older than the 60-minute throttle, eligible to fire if there are new
      pending items since that timestamp.
    - **Daily (hourly cron):** when local-time-now matches
      ``daily_digest_hour_local`` and ``last_daily_digest_at`` is older
      than ~12h, eligible to fire with a current-state snapshot.

    ``digest_enabled = False`` opts the user out of both tracks
    (unsubscribe link in the email footer flips this). ``realtime_snoozed_until``
    pauses just the realtime track for N days when the user clicks Snooze.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="annotation_notification_state",
    )
    last_realtime_digest_at = models.DateTimeField(null=True, blank=True)
    last_daily_digest_at = models.DateTimeField(null=True, blank=True)
    digest_enabled = models.BooleanField(default=True)
    realtime_snoozed_until = models.DateTimeField(null=True, blank=True)
    daily_digest_hour_local = models.IntegerField(
        default=9,
        help_text="Hour of day (0-23) to send the daily digest in the user's local TZ.",
    )

    def __str__(self):
        return f"AnnotationNotificationState({self.user_id})"


class AnnotationExportJob(BaseModel):
    """A queue export that runs on a worker instead of inside the request.

    Small exports stay synchronous. Above ``EXPORT_SYNC_MAX_ITEMS`` the view
    creates one of these, hands the work to a Temporal activity and returns
    202; the client polls this row until it carries a ``file_url``.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    queue = models.ForeignKey(
        AnnotationQueue,
        on_delete=models.SET_NULL,
        related_name="export_jobs",
        null=True,
        blank=True,
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        related_name="annotation_export_jobs",
        null=True,
        blank=True,
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.SET_NULL,
        related_name="annotation_export_jobs",
        null=True,
        blank=True,
    )
    # Kept after parent deletion so retention can still remove the artifact.
    storage_key = models.CharField(max_length=255, default="")
    # One workflow activity owns a job; retries have increasing attempt numbers.
    activity_execution = models.CharField(max_length=255, default="")
    activity_attempt = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name="annotation_export_jobs",
        null=True,
        blank=True,
    )
    export_format = models.CharField(
        max_length=10,
        choices=AnnotationExportFormat.get_choices(),
        default=AnnotationExportFormat.JSON.value,
    )
    # The queue-item status the export was filtered to, as sent by the client.
    # Kept so a finished file can be traced back to what was asked for.
    status_filter = models.CharField(max_length=50, null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=AnnotationExportJobStatus.get_choices(),
        default=AnnotationExportJobStatus.PENDING.value,
        db_index=True,
    )
    item_count = models.PositiveIntegerField(null=True, blank=True)
    file_url = models.TextField(null=True, blank=True)
    file_name = models.CharField(max_length=255, null=True, blank=True)
    # Populated only on failure. Surfaced to the client so a failed export
    # shows the real reason instead of a generic download error.
    error = models.TextField(null=True, blank=True)
    workflow_id = models.CharField(max_length=255, null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["queue", "status"]),
        ]

    def __str__(self):
        return f"Export {self.id} ({self.status}) for queue {self.queue_id}"
