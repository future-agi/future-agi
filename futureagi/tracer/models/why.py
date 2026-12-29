import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import Q
from django.utils import timezone

from tfc.utils.base_model import (
    AllObjectsManager,
    BaseModel,
    BaseModelManager,
    NoWorkspaceFilterManager,
)
from tracer.models.project import Project

PENDING = "pending"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
OPEN = (PENDING, RUNNING)

STILL_TRUE = "still_true"
RECOVERED = "recovered"
UNKNOWN = "unknown"

# What a completed explanation said and when; never rewritten. The truth
# fields may still be recomputed, and the row soft-deleted. Retiring a row
# whose source was deleted or expired also empties its example pair's quoted
# turns, through the plain base manager.
FROZEN_FIELDS = frozenset({"status", "request", "result", "snapshot_at"})


class FrozenSnapshot(TypeError):
    """A write that would change a completed explanation's snapshot."""


class WhyExplanationQuerySet(models.QuerySet):
    def update(self, **kwargs: Any) -> int:
        """Refuses to change the snapshot of a completed explanation; other
        fields of every row, and the snapshot of a running one, update as
        usual. The update also leaves out completed rows in SQL, so a row
        that completes during the check is not rewritten either."""
        if FROZEN_FIELDS.isdisjoint(kwargs):
            return super().update(**kwargs)
        if self.filter(status=COMPLETED).exists():
            raise FrozenSnapshot("A completed explanation's snapshot is final.")
        unfinished = self.exclude(status=COMPLETED)
        return super(WhyExplanationQuerySet, unfinished).update(**kwargs)


class _SnapshotGuard:
    # The managers keep their filtering; their querysets refuse snapshot
    # rewrites.
    _queryset_class = WhyExplanationQuerySet


class WhyExplanationManager(_SnapshotGuard, BaseModelManager):
    pass


class WhyExplanationAllManager(_SnapshotGuard, AllObjectsManager):
    pass


class WhyExplanationNoWorkspaceManager(_SnapshotGuard, NoWorkspaceFilterManager):
    pass


class WhyExplanation(BaseModel):
    """A saved answer to "why did this metric change?": the request, the run
    that builds it, and once completed the snapshot of what it found.

    The snapshot (``result`` and ``snapshot_at``, with ``status`` and
    ``request``) never changes after completion, so a saved explanation keeps
    saying what it said then. ``truth_status`` is recomputed later: whether
    the change still holds or the metric recovered. Model saves and queryset
    updates refuse to rewrite the snapshot; the plain base manager that
    Django uses for cascades does not check, and source retirement writes
    through it to empty a retired row's quoted turns.
    """

    STATUS_CHOICES = (
        (PENDING, "Pending"),
        (RUNNING, "Running"),
        (COMPLETED, "Completed"),
        (FAILED, "Failed"),
    )
    TRUTH_CHOICES = (
        (STILL_TRUE, "Still true"),
        (RECOVERED, "Recovered"),
        (UNKNOWN, "Unknown"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="why_explanations"
    )
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="why_explanations",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="why_explanations",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="why_explanations",
    )
    workflow_id = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PENDING)
    stage = models.CharField(max_length=32, blank=True, default="queued")
    progress = models.JSONField(default=dict, blank=True)
    # The metric, the window and the scope asked about.
    request = models.JSONField(default=dict, blank=True)
    # Built up stage by stage while the run works; the snapshot once completed.
    result = models.JSONField(default=dict, blank=True)
    snapshot_at = models.DateTimeField(null=True, blank=True)
    truth_status = models.CharField(
        max_length=16, choices=TRUTH_CHOICES, default=UNKNOWN
    )
    truth_checked_at = models.DateTimeField(null=True, blank=True)
    # When the recheck sweep last reached the row, whether or not it could
    # recheck it; within each organization's turn the longest untried go
    # first, and a row tried within the hour waits.
    truth_tried_at = models.DateTimeField(null=True, blank=True)
    # The first bucket of the run of points back past halfway, when recovered.
    # Null when recovered from before the earliest point the recheck read, so
    # the day is not known.
    recovered_at = models.DateTimeField(null=True, blank=True)
    # A later return has its own measurements. Never rewrite the saved answer.
    recovery_evidence = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    # Pinned to the project's list of changes: a saved explanation stays
    # listed past the newest ones. Not part of the snapshot, so a completed
    # row can be pinned and unpinned.
    saved_at = models.DateTimeField(null=True, blank=True)
    saved_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="saved_why_explanations",
    )

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = WhyExplanationManager()  # type: ignore[misc]
    all_objects = WhyExplanationAllManager()  # type: ignore[misc]
    no_workspace_objects = WhyExplanationNoWorkspaceManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_why_explanation"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["project", "created_at"], name="why_expl_project_created_idx"
            ),
            models.Index(
                fields=["project", "status"], name="why_expl_project_status_idx"
            ),
        ]

    def __str__(self):
        return f"Change explanation {self.id} ({self.status})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        fields = kwargs.get("update_fields")
        writes_snapshot = fields is None or not FROZEN_FIELDS.isdisjoint(fields)
        if self._state.adding or not writes_snapshot:
            super().save(*args, **kwargs)
            return
        # The stored row is locked from the check to the write, so a run that
        # completes in between cannot be overwritten by a stale instance.
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            rows = type(self)._base_manager.using(using).filter(pk=self.pk)
            stored = rows.select_for_update().values(*sorted(FROZEN_FIELDS)).first()
            if stored is not None and stored["status"] == COMPLETED:
                changed = [
                    name
                    for name in sorted(FROZEN_FIELDS)
                    if stored[name] != getattr(self, name)
                ]
                if changed:
                    raise FrozenSnapshot(
                        "A completed explanation's snapshot is final: "
                        + ", ".join(changed)
                    )
            super().save(*args, **kwargs)


RELEASE = "release"
# A change someone marked as expected from an explanation; not a release.
EXPECTED = "expected"
# Every kind a marker can have: a release, a change marked as expected, and
# the other changes "Mark a change" records, one per lane.
MARKER_KINDS = [
    (RELEASE, "Release"),
    (EXPECTED, "Expected"),
    ("prompt", "Prompt"),
    ("model", "Model"),
    ("tool", "Tool"),
    ("kb", "Knowledge base"),
    ("gateway", "Gateway"),
    ("eval", "Eval"),
    ("traffic", "Kinds of requests"),
    ("other", "Other"),
]
# Every kind but expected, which only "Mark as expected" writes.
SENT_KINDS = tuple(kind for kind, _ in MARKER_KINDS if kind != EXPECTED)
# A release's metadata may say it was a rollback: a new release named for the
# version rolled back to. The value is kept and returned as sent.
KIND_NOTE = "kind_note"
ROLLBACK = "rollback"
# A metadata url is shown as a link, so it must be a web address.
MARKER_URL_KEY = "url"
MARKER_URL_SCHEMES = ("http://", "https://")
MARKER_URL_REFUSED = "A url must start with http:// or https://."
SOURCE_API = "api"
SOURCE_UI = "ui"
MARKER_NAME_MAX = 128
MARKER_METADATA_MAX_BYTES = 2048
MARKER_METADATA_MAX_KEYS = 10
# How far from now a recorded change may be placed.
MARKER_AHEAD = timedelta(minutes=5)
MARKER_BEHIND = timedelta(days=30)


def validate_marker_name(value: Any) -> None:
    """A label shown as text: trimmed, printable and at most 128 characters."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("A name is required.")
    if value != value.strip():
        raise ValidationError("The name must not start or end with spaces.")
    if len(value) > MARKER_NAME_MAX:
        raise ValidationError(f"Must be at most {MARKER_NAME_MAX} characters.")
    if not value.isprintable():
        raise ValidationError("Use printable characters only.")


def validate_marker_metadata(value: Any) -> None:
    """At most 10 text values, at most 2 KB as JSON, no NUL characters. A
    ``url`` value must be an http(s) address, since the app shows it as a
    link; any other value is shown as text only."""
    if not isinstance(value, dict):
        raise ValidationError("Must be an object.")
    if len(value) > MARKER_METADATA_MAX_KEYS:
        raise ValidationError(f"Must have at most {MARKER_METADATA_MAX_KEYS} keys.")
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValidationError("Keys must be non-empty text.")
        if not isinstance(item, str):
            raise ValidationError("Values must be text.")
        # Postgres jsonb cannot store a NUL character.
        if "\x00" in key or "\x00" in item:
            raise ValidationError("Keys and values must not contain NUL characters.")
    url = value.get(MARKER_URL_KEY)
    if url is not None and not url.strip().lower().startswith(MARKER_URL_SCHEMES):
        raise ValidationError(MARKER_URL_REFUSED)
    try:
        # A lone surrogate is not valid text and cannot be stored either.
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        size = len(text.encode())
    except UnicodeEncodeError as error:
        raise ValidationError("Keys and values must be valid text.") from error
    if size > MARKER_METADATA_MAX_BYTES:
        raise ValidationError(f"Must be at most {MARKER_METADATA_MAX_BYTES} bytes.")


def validate_marker_at(at: datetime, now: datetime | None = None) -> None:
    """A recorded time at most 5 minutes ahead and at most 30 days back."""
    now = now or timezone.now()
    if at > now + MARKER_AHEAD:
        raise ValidationError("Must be at most 5 minutes in the future.")
    if at < now - MARKER_BEHIND:
        raise ValidationError("Must be within the last 30 days.")


class ChangeMarker(BaseModel):
    """A change recorded at a time, such as an agent release sent from CI, or
    a change marked as expected from an explanation.

    The Agent lane of the change explainer shows a project's release markers
    as candidate events; expected markers are not releases and stay out of
    it. A repeat of the same project, kind, name and time among live rows is
    the same marker; a deleted one can be recorded again.
    """

    KIND_CHOICES = MARKER_KINDS
    SOURCE_CHOICES = ((SOURCE_API, "API"), (SOURCE_UI, "UI"))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="change_markers"
    )
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="change_markers",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="change_markers",
        null=True,
        blank=True,
    )
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=RELEASE)
    name = models.CharField(max_length=MARKER_NAME_MAX)
    at = models.DateTimeField()
    source = models.CharField(max_length=8, choices=SOURCE_CHOICES)
    # The API key a key call used; no secret is kept.
    api_key_id = models.UUIDField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    # Null for key calls.
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="change_markers",
    )

    class Meta:
        db_table = "tracer_change_marker"
        ordering = ["-at"]
        indexes = [
            models.Index(fields=["project", "at"], name="change_marker_project_at_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "kind", "name", "at"],
                condition=models.Q(deleted=False),
                name="change_marker_unique_live",
            ),
        ]

    def __str__(self):
        return f"Change marker {self.name} ({self.kind})"

    @property
    def is_rollback(self) -> bool:
        """Whether the release was sent as a rollback (metadata kind_note).
        Nothing draws a rollback differently: it is a release named for the
        version rolled back to."""
        return (self.metadata or {}).get(KIND_NOTE) == ROLLBACK

    def clean(self) -> None:
        super().clean()
        errors: dict[str, list] = {}
        for field, check in (
            ("name", validate_marker_name),
            ("metadata", validate_marker_metadata),
        ):
            try:
                check(getattr(self, field))
            except ValidationError as exc:
                errors[field] = exc.messages
        if errors:
            raise ValidationError(errors)


# The key in an eval config's ``config`` that marks it as a re-score's own
# copy, which the eval lane leaves out.
RESCORE_CONFIG_KEY = "why_rescore"

# Leaves out a re-score's own pinned copies of an eval (configs holding
# RESCORE_CONFIG_KEY): eval pickers and list columns show the project's own
# evals only.
NOT_A_RESCORE_COPY = Q(config__isnull=True) | ~Q(config__has_key=RESCORE_CONFIG_KEY)


class WhyRescore(BaseModel):
    """The rows of a change explanation's eval scored again with the version
    before and the version after its change, to tell a change in how the eval
    measures from a change in what it measures.

    One Instant eval run (``eval_task``) answers it with two copies of the
    eval, each pinned to one version. ``windows`` keeps the rows read from
    before and after the onset, which the run itself does not tell apart.
    """

    STATUS_CHOICES = WhyExplanation.STATUS_CHOICES

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    explanation = models.ForeignKey(
        WhyExplanation, on_delete=models.CASCADE, related_name="rescores"
    )
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="why_rescores",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="why_rescores",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="why_rescores",
    )
    # The eval the explanation is about.
    custom_eval_config = models.ForeignKey(
        "tracer.CustomEvalConfig",
        on_delete=models.CASCADE,
        related_name="why_rescores",
    )
    old_version = models.ForeignKey(
        "model_hub.EvalTemplateVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="why_rescores_from",
    )
    new_version = models.ForeignKey(
        "model_hub.EvalTemplateVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="why_rescores_to",
    )
    # The two pinned copies the run asks, and the run's eval task.
    old_config = models.ForeignKey(
        "tracer.CustomEvalConfig",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    new_config = models.ForeignKey(
        "tracer.CustomEvalConfig",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # No database constraint: adding one would lock the busy eval task table
    # while the migration runs. Django still clears the link on delete.
    eval_task = models.ForeignKey(
        "tracer.EvalTask",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="why_rescores",
    )
    # The unit the rows are, and for "before" and "after" the window read and
    # the row ids taken from it.
    unit = models.CharField(max_length=16, default="traces")
    windows = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PENDING)
    credits_estimate = models.FloatField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, default="")

    class Meta:
        db_table = "tracer_why_rescore"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["explanation", "created_at"],
                name="why_rescore_expl_created_idx",
            ),
        ]

    def __str__(self):
        return f"Change explanation re-score {self.id} ({self.status})"
