import uuid
from collections.abc import Iterable
from typing import Any

from django.db import models, router, transaction
from django.db.models import Q
from django.utils import timezone

from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)
from tfc.utils.base_model import (
    AllObjectsManager,
    BaseModel,
    BaseModelManager,
    NoWorkspaceFilterManager,
)
from tracer.models.project import Project


class TopicConfigStatus(models.TextChoices):
    OFF = "off", "Off"
    PREVIEWING = "previewing", "Previewing"
    BACKFILLING = "backfilling", "Backfilling"
    LIVE = "live", "Live"
    PAUSED_CREDITS = "paused_credits", "Paused for credits"


class TopicTaxonomySource(models.TextChoices):
    SETUP = "setup", "Setup"
    REFIT = "refit", "Refit"
    HUMAN = "human", "Human"


class TopicStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    CANDIDATE = "candidate", "Candidate"
    HIDDEN = "hidden", "Hidden"
    MERGED = "merged", "Merged"


class TopicOrigin(models.TextChoices):
    DISCOVERED = "discovered", "Discovered"
    USER = "user", "User"
    INSIGHTS = "insights", "Insights"
    ASK = "ask", "Ask"
    REVIEW = "review", "Review"


class TopicEditOp(models.TextChoices):
    RENAME = "rename", "Rename"
    MERGE = "merge", "Merge"
    HIDE = "hide", "Hide"
    UNHIDE = "unhide", "Unhide"
    SPLIT = "split", "Split"
    ADD = "add", "Add"
    MOVE_SESSION = "move_session", "Move session"
    ACCEPT = "accept", "Accept"
    IGNORE = "ignore", "Ignore"
    UNMERGE = "unmerge", "Unmerge"
    REORDER = "reorder", "Reorder"
    MARK_HANDOFF = "mark_handoff", "Mark hand-off"
    UNDO = "undo", "Undo"


class TopicReviewState(models.TextChoices):
    OPEN = "open", "Open"
    ACCEPTED = "accepted", "Accepted"
    MERGED = "merged", "Merged"
    IGNORED = "ignored", "Ignored"


class TopicUnit(models.TextChoices):
    """What one reading covers: a session (canonical session id) or a trace
    (trace id), as Insights names its units."""

    SESSIONS = "sessions", "Sessions"
    TRACES = "traces", "Traces"


class ReadingModel(models.TextChoices):
    FAST = "fast", "Fast"
    BALANCED = "balanced", "Balanced"
    THOROUGH = "thorough", "Thorough"


class ReadingMode(models.TextChoices):
    """How a unit was read: by the model, or without one (basic reading)."""

    MODEL = "model", "Model"
    BASIC = "basic", "Basic"


class TopicNamedBy(models.TextChoices):
    MODEL = "model", "Model"
    KEYWORDS = "keywords", "Keywords"
    HUMAN = "human", "Human"


class AssignedBy(models.TextChoices):
    CENTROID = "centroid", "Centroid"
    REFIT = "refit", "Refit"
    HUMAN = "human", "Human"
    LABEL = "label", "Label"


class ReadingVerdict(models.TextChoices):
    """What a person says of a unit's reading."""

    RIGHT = "right", "Right"
    WRONG = "wrong", "Wrong"


class FactOutcome(models.TextChoices):
    RESOLVED = "resolved", "Resolved"
    PARTIALLY_RESOLVED = "partially_resolved", "Partially resolved"
    ESCALATED = "escalated", "Escalated"
    UNRESOLVED = "unresolved", "Unresolved"
    ABANDONED = "abandoned", "Abandoned"
    UNCLEAR = "unclear", "Unclear"


class Feeling(models.TextChoices):
    SATISFIED = "satisfied", "Satisfied"
    NEUTRAL = "neutral", "Neutral"
    CONFUSED = "confused", "Confused"
    FRUSTRATED = "frustrated", "Frustrated"


# A reading's outcome as the API's outcome bucket (CONTRACT §2.2). Keyed by
# str: it is also read with plain outcome strings, which equal the members.
OUTCOME_BUCKET: dict[str, str] = {
    FactOutcome.RESOLVED: "resolved",
    FactOutcome.PARTIALLY_RESOLVED: "partial",
    FactOutcome.ESCALATED: "escalated",
    FactOutcome.UNRESOLVED: "unresolved",
    FactOutcome.ABANDONED: "unresolved",
    FactOutcome.UNCLEAR: "unclear",
}


def _in_current_scope(queryset: models.QuerySet) -> models.QuerySet:
    """Narrow Topics rows to the current organization and workspace, through
    the owning project. The default workspace also sees the organization's
    projects in no workspace and in its other default workspaces, as the base
    managers do. No current context narrows nothing."""
    organization = get_current_organization()
    if organization is not None:
        queryset = queryset.filter(project__organization_id=organization.id)
    workspace = get_current_workspace()
    if workspace is None:
        return queryset
    if getattr(workspace, "is_default", False):
        organization_id = workspace.organization_id
        return queryset.filter(
            Q(project__workspace=workspace)
            | Q(
                project__workspace__is_default=True,
                project__workspace__organization_id=organization_id,
            )
            | Q(
                project__workspace__isnull=True,
                project__organization_id=organization_id,
            )
        )
    return queryset.filter(project__workspace=workspace)


class _ProjectScoped(models.Manager):
    # Topics rows carry no workspace of their own, so the base managers'
    # workspace filter never applies; these reach it through the project. For
    # a default workspace that is an outer join, so lock rows read through
    # them with select_for_update(of=("self",)). no_workspace_objects stays
    # unscoped for maintenance.
    def get_queryset(self) -> models.QuerySet:
        return _in_current_scope(super().get_queryset())


class TopicsManager(_ProjectScoped, BaseModelManager):
    pass


class TopicsAllManager(_ProjectScoped, AllObjectsManager):
    pass


class ProjectDeleted(ValueError):
    """A Topics write to a project that has been deleted."""


def _require_live_projects(project_ids: Iterable[Any], using: str) -> None:
    """Lock the projects as project deletion does, and refuse a write to one
    that is gone. Deletion clears review quotes under the same lock, so an
    item lands either before that cleanup or not at all. Call it inside a
    transaction on ``using``, the database the write goes to."""
    ids = {str(pk) for pk in project_ids if pk is not None}
    projects = Project._base_manager.using(using).filter(pk__in=ids, deleted=False)
    locked = projects.order_by("pk").select_for_update(no_key=True)
    live = {str(pk) for pk in locked.values_list("pk", flat=True)}
    if live != ids:
        raise ProjectDeleted("Topics are not written to a deleted project.")


# Where ``TopicConfig.backfill_progress`` keeps what the project says its
# agent does.
AGENT_DESCRIPTION = "agent_description"


class TopicConfig(BaseModel):
    """A project's Topics settings: whether sessions are sorted into topics,
    through which lenses, over which sessions, and how far the sorting got.

    Topics is opt-in per project: a new config is off and nothing turns it on
    but a user. Session text is read as is unless ``redact_pii`` is set.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.OneToOneField(
        Project, on_delete=models.CASCADE, related_name="topic_config"
    )
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="topic_configs",
    )
    enabled = models.BooleanField(default=False)
    # Explicit policy, separate from a temporary reader fallback.
    basic_only = models.BooleanField(default=False)
    status = models.CharField(
        max_length=16,
        choices=TopicConfigStatus.choices,
        default=TopicConfigStatus.OFF,
    )
    # Built-in lens ids, and custom lenses as {id, name, question, mode, labels}.
    lenses = models.JSONField(default=list, blank=True)
    # The sessions to sort, in the trace filter wire format.
    scope_filters = models.JSONField(default=list, blank=True)
    # Share of sessions sorted, from 0 to 1.
    coverage_rate = models.FloatField(default=1.0)
    # How long a session stays quiet before it is read.
    readiness_s = models.PositiveIntegerField(default=600)
    redact_pii = models.BooleanField(default=False)
    # Empty: names follow the language of the sessions.
    naming_language = models.CharField(max_length=32, blank=True, default="")
    # The newest session end already read.
    last_swept_at = models.DateTimeField(null=True, blank=True)
    # How far the first sort and each new lens's sort got, and what the project
    # says its agent does (``agent_description``). A new sort starts from
    # ``new_progress``, which keeps the latter.
    backfill_progress = models.JSONField(default=dict, blank=True)
    # What one reading covers (CONTRACT C2); set on the first enable.
    unit = models.CharField(
        max_length=16, choices=TopicUnit.choices, default=TopicUnit.SESSIONS
    )
    # Empty: every environment; else one, such as "production".
    environment = models.CharField(max_length=32, blank=True, default="")
    reading_model = models.CharField(
        max_length=16, choices=ReadingModel.choices, default=ReadingModel.FAST
    )
    # Written by the drain only: whether the last batch read with the model.
    reading_mode = models.CharField(
        max_length=8, choices=ReadingMode.choices, default=ReadingMode.MODEL
    )
    # Monthly Topics credits for this project; null: the organization's
    # Insights cap only.
    credit_cap = models.FloatField(null=True, blank=True)
    # "credits", "license" or empty.
    paused_reason = models.CharField(max_length=16, blank=True, default="")
    # The embedding model the centroids were built with.
    embed_model = models.CharField(max_length=64, blank=True, default="")
    enabled_at = models.DateTimeField(null=True, blank=True)
    last_refit_at = models.DateTimeField(null=True, blank=True)
    last_layout_at = models.DateTimeField(null=True, blank=True)
    # A resumed session is read again at most this many times.
    max_rereads = models.PositiveSmallIntegerField(default=2)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_config"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(coverage_rate__gte=0, coverage_rate__lte=1),
                name="topic_config_coverage_range",
            ),
        ]

    def __str__(self):
        return f"Topics config for {self.project_id} ({self.status})"

    @property
    def agent_description(self) -> str:
        """What the project says its agent does, in its own words: given with
        each session the model reads, so what the agent should have done is
        known. Empty when it was not said."""
        return str((self.backfill_progress or {}).get(AGENT_DESCRIPTION) or "")

    @agent_description.setter
    def agent_description(self, value) -> None:
        # A new dict, never the one shared with another reader of the row.
        progress = dict(self.backfill_progress or {})
        progress.pop(AGENT_DESCRIPTION, None)
        text = str(value or "").strip()
        if text:
            progress[AGENT_DESCRIPTION] = text
        self.backfill_progress = progress

    def new_progress(self, **progress) -> dict:
        """The ``backfill_progress`` a sort starts or ends on: ``progress``
        alone, with what the project says its agent does kept."""
        said = self.agent_description
        return {**progress, **({AGENT_DESCRIPTION: said} if said else {})}


class TopicTaxonomyVersion(BaseModel):
    """One frozen set of topics for a project and lens. Sessions are sorted
    against a version, so counts within it stay comparable."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_taxonomy_versions"
    )
    lens = models.CharField(max_length=64)
    version = models.PositiveIntegerField()
    frozen_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(
        max_length=16,
        choices=TopicTaxonomySource.choices,
        default=TopicTaxonomySource.SETUP,
    )
    centroid_count = models.PositiveIntegerField(default=0)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_taxonomy_version"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "lens", "version"],
                name="topic_taxonomy_version_unique",
            ),
        ]

    def __str__(self):
        return f"Topics taxonomy {self.lens} v{self.version}"


class CrossScopeLink(ValueError):
    """A topic link between two projects or two lenses."""


_TOPIC_LINKS = ("parent", "merged_into")
_TOPIC_LINK_KEYS = frozenset({"parent", "parent_id", "merged_into", "merged_into_id"})
_TOPIC_SCOPE_KEYS = frozenset({"project", "project_id", "lens"})


def _topic_scope(value: Any) -> tuple[str, str] | None:
    """The project and lens of the topic that ``value`` (a topic or its id)
    names, as stored; an unsaved topic answers for itself."""
    if value is None:
        return None
    if not isinstance(value, Topic) and hasattr(value, "resolve_expression"):
        raise CrossScopeLink("A topic link must name a topic.")
    pk = value.pk if isinstance(value, Topic) else value
    rows = Topic._base_manager.filter(pk=pk).values_list("project_id", "lens")
    stored = rows.first()
    if stored is None and isinstance(value, Topic):
        stored = (value.project_id, value.lens)
    if stored is None:
        # The foreign key refuses a topic that does not exist.
        return None
    return str(stored[0]), stored[1]


class TopicQuerySet(models.QuerySet):
    """Refuses bulk writes that would link topics across projects or lenses,
    or move a linked topic to another project or lens."""

    def update(self, **kwargs: Any) -> int:
        targets = [
            scope
            for key in sorted(kwargs.keys() & _TOPIC_LINK_KEYS)
            if (scope := _topic_scope(kwargs[key])) is not None
        ]
        if kwargs.keys() & _TOPIC_SCOPE_KEYS:
            ids = self.values("pk")
            linked = Topic._base_manager.filter(
                Q(pk__in=ids, parent__isnull=False)
                | Q(pk__in=ids, merged_into__isnull=False)
                | Q(parent__in=ids)
                | Q(merged_into__in=ids)
            )
            if targets or linked.exists():
                raise CrossScopeLink("A linked topic keeps its project and lens.")
        for project_id, lens in targets:
            if self.exclude(project_id=project_id, lens=lens).exists():
                raise CrossScopeLink("Linked topics share a project and lens.")
        return super().update(**kwargs)

    def bulk_create(
        self,
        objs: Iterable[Any],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Any = None,
        unique_fields: Any = None,
    ) -> list[Any]:
        objs = list(objs)
        changed = set(update_fields or ()) if update_conflicts else set()
        if changed & (_TOPIC_LINK_KEYS | _TOPIC_SCOPE_KEYS):
            raise CrossScopeLink("A conflict update keeps a topic's links and scope.")
        for obj in objs:
            obj.check_links()
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )


class TopicManager(_ProjectScoped, BaseModelManager):
    _queryset_class = TopicQuerySet


class TopicAllManager(_ProjectScoped, AllObjectsManager):
    _queryset_class = TopicQuerySet


class TopicNoWorkspaceManager(NoWorkspaceFilterManager):
    _queryset_class = TopicQuerySet


class Topic(BaseModel):
    """A topic in a project's lens. Its id stays the same through renames,
    moves and refits; a merged topic points at the topic it went into."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topics"
    )
    lens = models.CharField(max_length=64)
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="children",
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=16, choices=TopicStatus.choices, default=TopicStatus.ACTIVE
    )
    # Cascades rather than clearing, so a merged topic never loses its target
    # while it still exists; topics are soft-deleted in normal use.
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="merged_topics",
    )
    # Set once a person edits the topic; a refit keeps it as it is.
    human_locked = models.BooleanField(default=False)
    origin = models.CharField(
        max_length=16, choices=TopicOrigin.choices, default=TopicOrigin.DISCOVERED
    )
    # Where it came from: the report, run and category, or the task, config
    # and answer.
    origin_ref = models.JSONField(default=dict, blank=True)
    created_version = models.PositiveIntegerField(null=True, blank=True)
    first_seen_at = models.DateTimeField(null=True, blank=True)
    # A person's order of the lens's topics; null: not ordered.
    position = models.IntegerField(null=True, blank=True)
    # {text, evidence: [{quote, unit_id}], fix, as_of}.
    root_cause = models.JSONField(default=dict, blank=True)
    # A topic whose sessions are meant to end with a person.
    expected_handoff = models.BooleanField(default=False)
    named_by = models.CharField(
        max_length=16, choices=TopicNamedBy.choices, default=TopicNamedBy.MODEL
    )
    # {done, total, started_at, finished_at} while sessions are sorted in.
    sort_progress = models.JSONField(default=dict, blank=True)
    # Up to three example phrases a person gave.
    examples = models.JSONField(default=list, blank=True)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicManager()  # type: ignore[misc]
    all_objects = TopicAllManager()  # type: ignore[misc]
    no_workspace_objects = TopicNoWorkspaceManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["project", "lens", "status"],
                name="topic_project_lens_status_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    ~models.Q(status="merged") | models.Q(merged_into__isnull=False)
                ),
                name="topic_merged_needs_target",
            ),
        ]

    def __str__(self):
        return f"Topic {self.name} ({self.status})"

    def check_links(self) -> None:
        """Refuse a parent or merge target in another project or lens, and a
        move to another project or lens while topics link to this one."""
        own = (str(self.project_id), self.lens)
        for name in _TOPIC_LINKS:
            # A missing target reads as None; its foreign key refuses it.
            scope = _topic_scope(getattr(self, name, None))
            if scope is not None and scope != own:
                raise CrossScopeLink("Linked topics share a project and lens.")
        if self._state.adding:
            return
        referrers = Q(parent_id=self.pk) | Q(merged_into_id=self.pk)
        stray = Topic._base_manager.filter(referrers).exclude(pk=self.pk)
        if stray.exclude(project_id=self.project_id, lens=self.lens).exists():
            raise CrossScopeLink("A linked topic keeps its project and lens.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.check_links()
        super().save(*args, **kwargs)


class AppendOnly(TypeError):
    """A write that would change or remove a recorded topic edit."""


class TopicEditQuerySet(models.QuerySet):
    def update(self, **kwargs: Any) -> int:
        raise AppendOnly("Topic edits are append-only.")

    def delete(self) -> tuple[int, dict[str, int]]:
        raise AppendOnly("Topic edits are append-only.")

    def bulk_create(
        self,
        objs: Iterable[Any],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Any = None,
        unique_fields: Any = None,
    ) -> list[Any]:
        # A conflict update would rewrite the stored edit it collides with.
        if update_conflicts:
            raise AppendOnly("Topic edits are append-only.")
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            unique_fields=unique_fields,
        )


class _AppendOnlyGuard:
    # The managers keep their filtering; their querysets refuse every change.
    _queryset_class = TopicEditQuerySet


class TopicEditManager(_AppendOnlyGuard, _ProjectScoped, BaseModelManager):
    pass


class TopicEditAllManager(_AppendOnlyGuard, _ProjectScoped, AllObjectsManager):
    pass


class TopicEditNoWorkspaceManager(_AppendOnlyGuard, NoWorkspaceFilterManager):
    pass


class TopicEdit(BaseModel):
    """One change a person made to a project's topics: a rename, merge, hide,
    split, move and so on. Edits are only ever added. Model saves other than
    a plain insert, model deletes, queryset updates and deletes, and bulk
    inserts that update on conflict all refuse; the plain base manager that
    Django uses for cascades does not check.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_edits"
    )
    lens = models.CharField(max_length=64)
    op = models.CharField(max_length=16, choices=TopicEditOp.choices)
    payload = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="topic_edits",
    )
    at = models.DateTimeField(default=timezone.now)
    taxonomy_version = models.PositiveIntegerField(null=True, blank=True)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicEditManager()  # type: ignore[misc]
    all_objects = TopicEditAllManager()  # type: ignore[misc]
    no_workspace_objects = TopicEditNoWorkspaceManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_edit"
        ordering = ["-at"]
        indexes = [
            models.Index(
                fields=["project", "lens", "at"],
                name="topic_edit_project_lens_at_idx",
            ),
        ]

    def __str__(self):
        return f"Topic edit {self.op} ({self.lens})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Only ever a plain insert: an update, or a save that may fall back to
        # one, would rewrite a stored edit with the same id.
        if (
            args
            or not self._state.adding
            or kwargs.get("force_update")
            or kwargs.get("update_fields") is not None
        ):
            raise AppendOnly("Topic edits are append-only.")
        kwargs["force_insert"] = True
        super().save(**kwargs)

    def delete(
        self, using: Any = None, keep_parents: bool = False
    ) -> tuple[int, dict[str, int]]:
        raise AppendOnly("Topic edits are append-only.")


class TopicReviewItemQuerySet(models.QuerySet):
    # Set by QuerySet.__init__; django-stubs does not declare them.
    _db: str | None
    _hints: dict[str, Any]

    def _write_db(self) -> str:
        # Not self.db: until Django's own method marks this queryset for
        # writing, that names the database reads go to.
        return self._db or router.db_for_write(self.model, **self._hints)

    def bulk_create(self, objs: Iterable[Any], *args: Any, **kwargs: Any) -> list[Any]:
        objs = list(objs)
        using = self._write_db()
        with transaction.atomic(using=using):
            _require_live_projects((obj.project_id for obj in objs), using)
            return super().bulk_create(objs, *args, **kwargs)

    def update(self, **kwargs: Any) -> int:
        # bulk_update writes through here too.
        if "quotes" not in kwargs:
            return super().update(**kwargs)
        using = self._write_db()
        with transaction.atomic(using=using):
            rows = self.using(using).order_by().values_list("project_id", flat=True)
            _require_live_projects(rows.distinct(), using)
            return super().update(**kwargs)


class TopicReviewItemManager(_ProjectScoped, BaseModelManager):
    _queryset_class = TopicReviewItemQuerySet


class TopicReviewItemAllManager(_ProjectScoped, AllObjectsManager):
    _queryset_class = TopicReviewItemQuerySet


class TopicReviewItemNoWorkspaceManager(NoWorkspaceFilterManager):
    _queryset_class = TopicReviewItemQuerySet


class TopicReviewItem(BaseModel):
    """A possible new topic waiting for a person to accept, merge or ignore
    it. ``quotes`` holds short excerpts copied from sessions.

    Every save and bulk insert, and every queryset update that writes
    quotes, first locks the projects as project deletion does and refuses a
    deleted one, so the write lands either before deletion clears the quotes
    or not at all."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_review_items"
    )
    lens = models.CharField(max_length=64)
    centroid_ref = models.CharField(max_length=255, blank=True, default="")
    proposed_name = models.CharField(max_length=255)
    sessions = models.PositiveIntegerField(default=0)
    first_seen = models.DateTimeField(null=True, blank=True)
    daily = models.JSONField(default=list, blank=True)
    quotes = models.JSONField(default=list, blank=True)
    state = models.CharField(
        max_length=16,
        choices=TopicReviewState.choices,
        default=TopicReviewState.OPEN,
    )
    decided_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="topic_review_decisions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    description = models.TextField(blank=True, default="")
    # The suggestion's centroid, kept when it is ignored so a repeat is
    # recognised.
    centroid = models.JSONField(default=list, blank=True)
    embed_model = models.CharField(max_length=64, blank=True, default="")
    merge_suggestion = models.ForeignKey(
        Topic,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="review_suggestions",
    )

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicReviewItemManager()  # type: ignore[misc]
    all_objects = TopicReviewItemAllManager()  # type: ignore[misc]
    no_workspace_objects = TopicReviewItemNoWorkspaceManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_review_item"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["project", "lens", "state"],
                name="topic_review_proj_lens_st_idx",
            ),
        ]

    def __str__(self):
        return f"Topic review item {self.proposed_name} ({self.state})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            _require_live_projects([self.project_id], using)
            super().save(*args, **kwargs)


# ─── Topic facts (CONTRACT C1: Postgres, read and written only through
# ``tracer.services.topics.store``) ──────────────────────────────────────────


class TopicSessionFact(BaseModel):
    """One reading of one unit (a session or a trace): what the user wanted,
    how it ended, what the user did, the unit's numbers and attributes, and
    the lens answers' embeddings. ``quotes`` holds short excerpts copied from
    the unit; retention and erasure remove them with the fact."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_facts"
    )
    unit = models.CharField(
        max_length=16, choices=TopicUnit.choices, default=TopicUnit.SESSIONS
    )
    # The canonical session id (dashed lower-case uuid when it parses) or
    # the trace id.
    unit_id = models.CharField(max_length=128)
    user_id = models.CharField(max_length=255, blank=True, default="")
    started_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)
    summary = models.TextField(blank=True, default="")
    # {lens_id: {"answer": str, "label": str}}
    lens_readings = models.JSONField(default=dict, blank=True)
    outcome = models.CharField(
        max_length=24, choices=FactOutcome.choices, default=FactOutcome.UNCLEAR
    )
    sentiment = models.SmallIntegerField(null=True, blank=True)
    feeling = models.CharField(
        max_length=12, choices=Feeling.choices, blank=True, default=""
    )
    failure_present = models.BooleanField(default=False)
    failure_mode = models.CharField(max_length=255, blank=True, default="")
    # {"reasked", "corrected", "left_mid", "asked_human"}: 0 or 1 each.
    signals = models.JSONField(default=dict, blank=True)
    no_tool = models.BooleanField(default=False)
    silent_failure = models.BooleanField(default=False)
    language = models.CharField(max_length=16, blank=True, default="")
    # [{"quote": str, "turn": int}], at most 3.
    quotes = models.JSONField(default=list, blank=True)
    # The [Turn N] exchange where it first went wrong.
    broke_turn = models.IntegerField(null=True, blank=True)
    # {"cost_usd", "latency_ms", "tokens", "error_count", "traces", "turns",
    # "duration_ms"}
    metrics = models.JSONField(default=dict, blank=True)
    # Root-span scalar attributes plus the system dims, at most 64 keys.
    attrs = models.JSONField(default=dict, blank=True)
    # {custom_eval_config_id: {"passed", "score", "label"}}
    evals = models.JSONField(default=dict, blank=True)
    # {lens_id: [float]}, unit-normalised.
    embeddings = models.JSONField(default=dict, blank=True)
    embed_model = models.CharField(max_length=64, blank=True, default="")
    reading_mode = models.CharField(
        max_length=8, choices=ReadingMode.choices, default=ReadingMode.MODEL
    )
    reads = models.PositiveSmallIntegerField(default=1)
    read_at = models.DateTimeField(default=timezone.now)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_session_fact"
        ordering = ["-started_at"]
        indexes = [
            models.Index(
                fields=["project", "started_at"],
                name="topic_fact_proj_start_idx",
            ),
            models.Index(
                fields=["project", "-read_at"],
                condition=models.Q(deleted=False),
                name="topic_latest_read_idx",
            ),
            # The window reads' columns (totals, a topic page's numbers, the
            # units in scope), so they read the index alone, not the rows.
            models.Index(
                fields=["project", "started_at"],
                include=[
                    "id",
                    "unit",
                    "user_id",
                    "outcome",
                    "feeling",
                    "sentiment",
                    "no_tool",
                    "silent_failure",
                    "failure_present",
                    "reading_mode",
                    "metrics",
                    "signals",
                ],
                condition=models.Q(deleted=False),
                name="topic_fact_window_cover_idx",
            ),
            # A window's units and their users alone (the Topics list's
            # distinct users): far narrower than the index above.
            models.Index(
                fields=["project", "started_at"],
                include=["id", "user_id"],
                condition=models.Q(deleted=False),
                name="topic_fact_window_users_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "unit", "unit_id"],
                condition=models.Q(deleted=False),
                name="topic_fact_unit_unique",
            ),
        ]

    def __str__(self):
        return f"Topic fact {self.unit}:{self.unit_id}"


class TopicAssignment(BaseModel):
    """Where one unit sits in one lens: its topic (null is Other) and
    subtopic. A person's move (``assigned_by="human"``) is never replaced by
    the sorting. A subtopic without a topic is a note for the sorting alone,
    of where a nightly run under way has the unit go: the unit is in Other
    (``tracer.services.topics.night``)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_assignments"
    )
    lens = models.CharField(max_length=64)
    fact = models.ForeignKey(
        TopicSessionFact, on_delete=models.CASCADE, related_name="assignments"
    )
    unit_id = models.CharField(max_length=128)
    started_at = models.DateTimeField(default=timezone.now)
    topic = models.ForeignKey(
        Topic,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assignments",
    )
    sub_topic = models.ForeignKey(
        Topic,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sub_assignments",
    )
    # 1 - cosine to the topic's centroid.
    distance = models.FloatField(null=True, blank=True)
    assigned_by = models.CharField(
        max_length=8, choices=AssignedBy.choices, default=AssignedBy.CENTROID
    )
    taxonomy_version = models.PositiveIntegerField(default=0)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_assignment"
        ordering = ["-started_at"]
        indexes = [
            models.Index(
                fields=["project", "lens", "topic", "started_at"],
                name="topic_asg_lens_topic_idx",
            ),
            models.Index(
                fields=["project", "unit_id"],
                name="topic_asg_proj_unit_idx",
            ),
            models.Index(
                fields=["project", "lens", "started_at"],
                condition=models.Q(deleted=False),
                name="topic_asg_window_idx",
            ),
            # A lens's window with each unit's fact and topics, so its joins
            # and counts read the index alone, not the rows.
            models.Index(
                fields=["project", "lens", "started_at"],
                include=["fact", "topic", "sub_topic"],
                condition=models.Q(deleted=False),
                name="topic_asg_window_cover_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "lens", "fact"],
                condition=models.Q(deleted=False),
                name="topic_assignment_unique",
            ),
        ]

    def __str__(self):
        return f"Topic assignment {self.lens}:{self.unit_id}"


class TopicReadingVerdict(models.Model):
    """What one person says of one unit's reading in one lens: that it is
    right or that it is wrong and then, where they say so, that nothing broke
    or the turn where it really broke (the reading's own [Turn N] count).

    ``read_at`` is the reading's. A person's next word replaces their row and
    taking it back deletes it (``tracer.services.topics.verdicts``). It goes
    with the reading: it is deleted when the unit is read again and when its
    fact is tombstoned or erased. No count, chart or report reads it, and
    writing one never touches the fact."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # No constraint in the database: the fact's own holds it to a project that
    # is there, and adding one would hold up every write to the projects.
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="topic_reading_verdicts",
        db_constraint=False,
    )
    lens = models.CharField(max_length=64)
    # Found by the constraint's index, whose first column it is.
    fact = models.ForeignKey(
        TopicSessionFact,
        on_delete=models.CASCADE,
        related_name="verdicts",
        db_index=False,
    )
    actor = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="topic_reading_verdicts",
    )
    verdict = models.CharField(max_length=8, choices=ReadingVerdict.choices)
    # With "wrong" only, and never both.
    nothing_broke = models.BooleanField(default=False)
    broke_turn = models.PositiveIntegerField(null=True, blank=True)
    read_at = models.DateTimeField()
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "tracer_topic_reading_verdict"
        ordering = ["-at"]
        constraints = [
            models.UniqueConstraint(
                fields=["fact", "lens", "actor"],
                name="topic_reading_verdict_unique",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(nothing_broke=False, broke_turn__isnull=True)
                    | models.Q(
                        verdict="wrong", nothing_broke=True, broke_turn__isnull=True
                    )
                    | models.Q(
                        verdict="wrong", nothing_broke=False, broke_turn__isnull=False
                    )
                ),
                name="topic_reading_verdict_place",
            ),
        ]

    def __str__(self):
        return f"Topic reading verdict {self.lens}: {self.verdict}"


# The topic id an hour's counts keep for Other (no topic) and no sub-topic,
# so the counts' key has no NULL in it.
NO_TOPIC = uuid.UUID(int=0)


class TopicHourCount(models.Model):
    """One lens's units of one UTC hour (``hour``, its start) in one topic
    and sub-topic (NO_TOPIC for none), with the counts the Topics grouped
    reads sum over them (``tracer.services.topics.hour_counts``). The lens
    "" holds every live unit of the hour, whatever it was sorted into. A row
    is only ever a recount of its hour's units; an hour written since its
    recount is marked (``TopicHourMark``) and is not read from here."""

    id = models.BigAutoField(primary_key=True)
    # Found by the constraint's index, whose first column it is.
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    lens = models.CharField(max_length=64, blank=True, default="")
    hour = models.DateTimeField()
    unit = models.CharField(max_length=16)
    topic_id = models.UUIDField(default=NO_TOPIC)
    sub_topic_id = models.UUIDField(default=NO_TOPIC)
    n = models.BigIntegerField(default=0)
    no_tool = models.BigIntegerField(default=0)
    silent = models.BigIntegerField(default=0)
    errored = models.BigIntegerField(default=0)
    # The Hit an error measure's own rule (``measures.error_q``): an error
    # logged or, where no error count is stored, a failure.
    hit_error = models.BigIntegerField(default=0)
    cost_sum = models.FloatField(default=0)
    cost_n = models.BigIntegerField(default=0)
    o_resolved = models.BigIntegerField(default=0)
    o_partial = models.BigIntegerField(default=0)
    o_escalated = models.BigIntegerField(default=0)
    o_unresolved = models.BigIntegerField(default=0)
    o_unclear = models.BigIntegerField(default=0)
    f_satisfied = models.BigIntegerField(default=0)
    f_neutral = models.BigIntegerField(default=0)
    f_confused = models.BigIntegerField(default=0)
    f_frustrated = models.BigIntegerField(default=0)
    s_reasked = models.BigIntegerField(default=0)
    s_corrected = models.BigIntegerField(default=0)
    s_left_mid = models.BigIntegerField(default=0)
    s_asked_human = models.BigIntegerField(default=0)
    # Read by a model (not the basic reading), and with a failure or a
    # logged error.
    model_read = models.BigIntegerField(default=0)
    erroring = models.BigIntegerField(default=0)
    # Lens "" only: the units the falls-short lens found no problem in.
    no_problem = models.BigIntegerField(default=0)
    # Units a read scoped by its facts counts elsewhere or not at all: the
    # fact is deleted, of another project or started in another hour than
    # its assignment says. Such a read uses the hour only when this is 0.
    odd = models.BigIntegerField(default=0)

    class Meta:
        db_table = "tracer_topic_hour_count"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "lens", "hour", "unit", "topic_id", "sub_topic_id"],
                name="topic_hour_count_key",
            ),
        ]

    def __str__(self):
        return f"Topic hour count {self.lens}:{self.hour}"


class TopicHourMark(models.Model):
    """A lens's UTC hour whose units a transaction changed (the lens "" for
    the facts themselves), so its counts (``TopicHourCount``) are read from
    the units until ``hour_counts.roll_up`` has recounted it. Written by
    statement triggers on the assignments and the facts (migration 0175) in
    the transaction that changed them, one row a transaction: ``txid`` is
    that transaction's own id, so no two writers ever wait for each other
    here."""

    id = models.BigAutoField(primary_key=True)
    # Found by the constraint's index, whose first column it is.
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    lens = models.CharField(max_length=64, blank=True, default="")
    hour = models.DateTimeField()
    txid = models.BigIntegerField()
    # When the transaction started: with ``txid``, a key no other
    # transaction has, also after a restore into another database server.
    marked_at = models.DateTimeField()

    class Meta:
        db_table = "tracer_topic_hour_mark"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "lens", "hour", "txid", "marked_at"],
                name="topic_hour_mark_key",
            ),
        ]

    def __str__(self):
        return f"Topic hour mark {self.lens}:{self.hour}"


class TopicHourCountState(models.Model):
    """A project's hour counts. ``marked_at`` is null while it holds units
    written before the hours were marked (migration 0175): its grouped reads
    read the units until ``hour_counts.roll_up`` has marked each of its
    hours. A project with no row was marked from its first unit."""

    project = models.OneToOneField(
        Project,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="+",
        db_constraint=False,
    )
    marked_at = models.DateTimeField(null=True, blank=True)
    # The last recount of one of its hours.
    rolled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "tracer_topic_hour_count_state"

    def __str__(self):
        return f"Topic hour counts of {self.project_id}"


class TopicCentroid(BaseModel):
    """A topic's centre in one taxonomy version of a lens: the mean of its
    members' vectors, built with ``embed_model``."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_centroids"
    )
    lens = models.CharField(max_length=64)
    taxonomy_version = models.PositiveIntegerField()
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="centroids")
    vector = models.JSONField(default=list, blank=True)
    member_count = models.PositiveIntegerField(default=0)
    embed_model = models.CharField(max_length=64, blank=True, default="")
    frozen_at = models.DateTimeField(null=True, blank=True)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_centroid"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "lens", "taxonomy_version", "topic"],
                name="topic_centroid_unique",
            ),
        ]

    def __str__(self):
        return f"Topic centroid {self.lens} v{self.taxonomy_version}"


class TopicMapLayout(BaseModel):
    """One run of the conversation map's layout for a lens."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_map_layouts"
    )
    lens = models.CharField(max_length=64)
    layout_version = models.CharField(max_length=64)
    scheme = models.CharField(max_length=64, blank=True, default="")
    computed_at = models.DateTimeField(default=timezone.now)
    point_count = models.PositiveIntegerField(default=0)
    sessions_per_point = models.PositiveIntegerField(default=1)
    # {"min": [x, y, z], "max": [x, y, z]}
    bounds = models.JSONField(default=dict, blank=True)

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_map_layout"
        ordering = ["-computed_at"]
        indexes = [
            models.Index(
                fields=["project", "lens", "computed_at"],
                name="topic_layout_lens_at_idx",
            ),
        ]

    def __str__(self):
        return f"Topic map layout {self.lens} {self.layout_version}"


class TopicMapPoint(BaseModel):
    """Where one unit's dot sits on a lens's map. ``placed`` dots were added
    since the last full layout and are drawn hollow."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="topic_map_points"
    )
    lens = models.CharField(max_length=64)
    fact = models.ForeignKey(
        TopicSessionFact, on_delete=models.CASCADE, related_name="map_points"
    )
    unit_id = models.CharField(max_length=128)
    x = models.FloatField(default=0.0)
    y = models.FloatField(default=0.0)
    z = models.FloatField(default=0.0)
    placed = models.BooleanField(default=False)
    layout_version = models.CharField(max_length=64, blank=True, default="")

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = TopicsManager()  # type: ignore[misc]
    all_objects = TopicsAllManager()  # type: ignore[misc]

    class Meta:
        db_table = "tracer_topic_map_point"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "lens", "fact"],
                condition=models.Q(deleted=False),
                name="topic_map_point_unique",
            ),
        ]

    def __str__(self):
        return f"Topic map point {self.lens}:{self.unit_id}"


class TopicCreditEntry(models.Model):
    """Project spend for one billed batch. Never stores customer text.

    The UUID is also the billing event's idempotency key. Retiring a session
    must not change a project's spend or make room for duplicate charges.
    """

    event_id = models.UUIDField(primary_key=True, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="+")
    occurred_at = models.DateTimeField(default=timezone.now)
    credits = models.DecimalField(max_digits=22, decimal_places=10)
    units = models.PositiveIntegerField()
    emitted = models.BooleanField(default=False)

    class Meta:
        db_table = "tracer_topic_credit_entry"
        indexes = [
            models.Index(
                fields=("project", "occurred_at"), name="topic_credit_project_month"
            ),
        ]
