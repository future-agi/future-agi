import uuid

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class EvidenceImport(BaseModel):
    """Observe sessions or calls, dataset rows, or transcripts a person added,
    chosen to turn into tests of one environment. Observe sources and dataset
    rows are frozen as ids and read again on every view, so evidence deleted
    later reads as unavailable instead of living on here. A transcript has no
    source to read again, so its redacted text is kept on its case until the
    import is deleted."""

    class SourceKind(models.TextChoices):
        SESSION = "session", "Session"
        CALL = "call", "Call"
        # One trace read as one exchange: an SDK agent's trace with no session
        # and no conversation root.
        TRACE = "trace", "Trace"
        TRANSCRIPT = "transcript", "Transcript"
        DATASET = "dataset", "Dataset rows"
        ERROR_FEED = "error_feed", "Error Feed issue"
        FAILING_CASE = "failing_case", "Failing case"

    class Goal(models.TextChoices):
        """What the person asks the drafted scenarios to be."""

        REPRODUCE = "reproduce", "Reproduce the failure"
        PRESERVE = "preserve", "Keep a success as a regression"
        # Two generated variants of each source, never something that happened.
        VARIANTS = "variants", "Make variations"

    class StartingData(models.TextChoices):
        """What drafting does for a case whose record holds no starting state."""

        SYNTHETIC = "synthetic", "Make it up"
        CONVERSATION = "conversation", "Conversation only"
        BLOCKED = "blocked", "Keep blocked"

    class StopReason(models.TextChoices):
        """Why no further batch starts."""

        USER = "user", "Stop pressed"
        # The organization's usage refused the next batch's builder turn.
        USAGE_LIMIT = "usage_limit", "Usage limit reached"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="evidence_imports",
    )
    # The Observe project; none for transcripts and dataset rows.
    project = models.ForeignKey(
        "tracer.Project",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    # Dataset rows only: their dataset, and which of its columns is the
    # conversation, the labels and the expected outcome
    # (pydantic_schemas.evidence_import.DatasetColumns).
    dataset = models.ForeignKey(
        "model_hub.Dataset",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    dataset_columns = models.JSONField(null=True, blank=True)
    # The Error Feed issue whose traces these are, when an epoch was run from it
    # (AgentFixIssueJob). Read through its redirect_to, as the feed reads it.
    source_issue = models.ForeignKey(
        "tracer.TraceErrorGroup",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="epoch_imports",
    )
    # The environment's agent version when the import was made.
    agent_version = models.ForeignKey(
        "simulate.AgentVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    source_kind = models.CharField(max_length=16, choices=SourceKind.choices)
    # Transcripts and dataset rows: the person said they come from production.
    # An Observe import's provenance is its project's.
    declared_production = models.BooleanField(default=False)
    # Transcripts only: what redaction replaced when the text was stored
    # (pydantic_schemas.evidence_import.StoredRedaction).
    redaction = models.JSONField(null=True, blank=True)
    # db_default on the columns below: a build from before them inserts imports
    # and cases without them, during a rollout and after a rollback.
    goal = models.CharField(
        max_length=16,
        choices=Goal.choices,
        default=Goal.REPRODUCE,
        db_default=Goal.REPRODUCE,
    )
    starting_data = models.CharField(
        max_length=16,
        choices=StartingData.choices,
        default=StartingData.SYNTHETIC,
        db_default=StartingData.SYNTHETIC,
    )
    # Where the added scenarios go (HarnessScenarioLabel); blank for no suite.
    suite = models.CharField(max_length=120, blank=True, default="", db_default="")
    tags = models.JSONField(default=list, db_default=[], blank=True)
    # An Observe select-all: the filter the person picked by (model_hub
    # SelectionSerializer), kept as the record of what it resolved to.
    selection = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    # Stop: no further batch starts; the batch drafting now keeps its drafts.
    drafting_stopped_at = models.DateTimeField(null=True, blank=True)
    # Why drafting stopped; null while it is not stopped.
    drafting_stopped_reason = models.CharField(
        max_length=16, choices=StopReason.choices, null=True, blank=True
    )
    # Batches settled since drafting last started from idle.
    drafting_batches_done = models.PositiveIntegerField(default=0, db_default=0)
    # The throwaway job whose builder chat is drafting cases now; it and its chat
    # are deleted once the turn settles.
    drafting_job = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="evidence_drafting",
    )
    # Trials per drafted scenario in the private reproduce run (0 = skip).
    reproduce_trials = models.PositiveSmallIntegerField(default=0, db_default=0)
    # Private unnumbered suite and environment versions built to reproduce drafts
    # before the person adds them to the environment's suite.
    check_suite_version = models.ForeignKey(
        "simulate.HarnessSuiteVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    check_environment_version = models.ForeignKey(
        "simulate.HarnessEnvironmentVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_evidence_import"
        indexes = [
            models.Index(
                fields=["environment", "-created_at"],
                name="idx_evidence_import_env",
            ),
        ]
        constraints = [
            # An Observe or Error Feed import has its project, a dataset import
            # its dataset, and a transcript or failing-case import neither.
            models.CheckConstraint(
                condition=(
                    models.Q(
                        source_kind__in=("transcript", "failing_case"),
                        project__isnull=True,
                        dataset__isnull=True,
                    )
                    | models.Q(
                        source_kind="dataset",
                        project__isnull=True,
                        dataset__isnull=False,
                    )
                    | (
                        ~models.Q(
                            source_kind__in=("transcript", "dataset", "failing_case")
                        )
                        & models.Q(project__isnull=False, dataset__isnull=True)
                    )
                ),
                name="evidence_import_source_by_kind",
            ),
        ]

    def delete(self, using=None, keep_parents=False):
        """Soft-deletes the import; a transcript's stored text goes with it."""
        with transaction.atomic(using=using):
            EvidenceImportCase._base_manager.filter(evidence_import=self).update(
                transcript=None
            )
            self.redaction = None
            super().delete(using=using, keep_parents=keep_parents)


class EvidenceImportCase(BaseModel):
    """One session, call, dataset row or transcript of an import: its id, what
    it held when the import was made, and what became of it."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending review"
        # Waiting for its batch, or in the batch drafting now (the drafting
        # command's case ids say which).
        QUEUED = "queued", "Queued"
        # A person removed the draft, with their reason.
        REJECTED = "rejected", "Rejected"
        # A person merged it into another draft (``merged_into``), which keeps
        # its source as one more provenance.
        MERGED = "merged", "Merged"
        UNAVAILABLE = "unavailable", "Unavailable"
        DRAFTED = "drafted", "Drafted"
        BLOCKED = "blocked", "Blocked"
        ADDED = "added", "Added to the suite"
        # A person discarded it, keeping the cases of the import already added.
        DISCARDED = "discarded", "Discarded"
        # Its source or its content is already a case of the environment
        # (``duplicate_of``): it is proposed there, once, and counts as one more
        # source of that case.
        DUPLICATE = "duplicate", "Already imported"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evidence_import = models.ForeignKey(
        EvidenceImport, on_delete=models.CASCADE, related_name="cases"
    )

    class ReasonCode(models.TextChoices):
        """Why a case is blocked, as a code the review maps to a fixed sentence."""

        NONE = "", "None"
        NO_STARTING_STATE = "no_starting_state", "No starting state"
        NOT_DRAFTED = "not_drafted", "Not drafted"
        BUILDER_CHANGED_ENVIRONMENT = (
            "builder_changed_environment",
            "Builder changed the environment",
        )
        DRAFTING_FAILED = "drafting_failed", "Drafting failed"
        TIMED_OUT = "timed_out", "Timed out"
        UNREADABLE_DRAFT = "unreadable_draft", "Unreadable draft"
        NO_VERSION = "no_version", "No version"

    class Shows(models.TextChoices):
        NONE = "", "Not said"
        FAILURE = "failure", "Failure"
        SUCCESS = "success", "Success"
        PARTIAL = "partial", "Partial evidence"

    # Where the person put it in the selection.
    position = models.PositiveSmallIntegerField()
    source_id = models.CharField(max_length=320)
    # Session's trace ids, or the session id of a trace/call, at first read.
    # Older and unread cases rely on live Observe pairing.
    paired_source_ids = models.JSONField(null=True, blank=True)
    # Per-case Observe unit ("session", "call", "trace") for mixed Error Feed imports.
    source_unit = models.CharField(max_length=16, blank=True, default="", db_default="")
    # Per-case Error Feed issue ID (keeps EvidenceImport.source_issue exclusive to
    # AgentFixIssueJob; stored as a plain UUID rather than an FK to high-volume
    # TraceErrorGroup so migrations never lock tracer_trace_error_group).
    source_issue_id = models.UUIDField(null=True, blank=True, db_index=True)
    # Per-case failing run ID and scenario key for failing-case imports.
    # Stored as a plain UUID rather than an FK to high-volume TestExecution so
    # migrations never lock simulate_test_execution and provenance degrades cleanly.
    source_run_id = models.UUIDField(null=True, blank=True, db_index=True)
    source_scenario_key = models.CharField(
        max_length=255, blank=True, default="", db_default=""
    )
    # Private reproduce check outcome (pydantic_schemas.evidence_import.CaseReproduction).
    reproduction = models.JSONField(null=True, blank=True)
    # 0 for the source itself; 1..N for generated variants/variations, each with
    # ``variant_of`` pointing at its parent case.
    variant = models.PositiveSmallIntegerField(default=0, db_default=0)
    variant_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="variants",
    )
    # The drafted case a person merged this one into: it keeps this source as
    # one more provenance when it is added.
    merged_into = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="merged",
    )
    # What a person knows the source by: a transcript's own id, else its name,
    # redacted. Shown, never put in a builder prompt.
    source_ref = models.CharField(max_length=255, blank=True, default="", db_default="")
    # What the record shows, as drafting was asked to treat it.
    shows = models.CharField(
        max_length=16, choices=Shows.choices, blank=True, default="", db_default=""
    )
    reason_code = models.CharField(
        max_length=32,
        choices=ReasonCode.choices,
        blank=True,
        default="",
        db_default="",
    )
    # What each part of the source held when it was read, by part name
    # ({"transcript": {"status", "reason"}, ...}); null until it is read. A large
    # import reads its sources one batch at a time, when the batch drafts.
    parts = models.JSONField(null=True, blank=True)
    # The builder's notes on the draft, from its import_notes.json
    # (pydantic_schemas.evidence_import.DraftNotes); never part of the suite.
    draft_notes = models.JSONField(null=True, blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    reason = models.CharField(max_length=255, blank=True, default="")
    # SHA-256 of what the source held when the import was made; blank when it
    # held nothing the project still keeps.
    digest = models.CharField(max_length=64, blank=True, default="")
    # SHA-256 of the conversation alone (turns, tool calls, expected outcome; no
    # ids or times), as the import stored it, so two sources holding the same
    # case are told apart from two different ones; blank when unreadable.
    content_digest = models.CharField(
        max_length=64, blank=True, default="", db_index=True
    )
    # The case of the environment this one repeats; its sources are that case's
    # provenance too.
    duplicate_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="duplicates",
    )
    # The scenario the builder drafted for the case: its key and title, its
    # folder (suite files only, never the environment's) and the environment it
    # was proved on.
    scenario_key = models.CharField(max_length=255, blank=True, default="")
    scenario_name = models.CharField(max_length=255, blank=True, default="")
    proposal_object_key = models.CharField(max_length=512, blank=True, default="")
    environment_hash = models.CharField(max_length=128, blank=True, default="")
    # Checks the builder added to the environment's catalogue for this scenario,
    # as catalogue entries (ALK's SubGoal): new names only, never an edit.
    new_sub_goals = models.JSONField(default=list, blank=True)
    # A transcript's redacted text, cut to the import's size
    # (pydantic_schemas.evidence_import.StoredTranscript); none for Observe sources.
    transcript = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = "simulate_evidence_import_case"
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(
                fields=["evidence_import", "source_id", "variant"],
                name="uniq_evidence_import_case_source_variant",
            ),
        ]


class EvidenceReproduceRun(BaseModel):
    """One private check run launched to reproduce drafted scenarios of an
    evidence import before they join the suite. Excluded from user-facing run
    lists via ``evidence_reproducing__isnull=True``."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evidence_import = models.ForeignKey(
        EvidenceImport,
        on_delete=models.CASCADE,
        related_name="reproduce_runs",
    )
    run = models.OneToOneField(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="evidence_reproducing",
    )
    chunk_index = models.PositiveSmallIntegerField(default=0, db_default=0)
    case_ids = models.JSONField(default=list, db_default=[], blank=True)

    class Meta:
        db_table = "simulate_evidence_reproduce_run"
        ordering = ("chunk_index", "created_at")


class HarnessScenarioLabel(BaseModel):
    """The named suite and tags a person gave a scenario of an environment when
    it was added. Kept beside the suite, not in its scenario.json, so the
    runtime never sees it, and not versioned with the suite."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="scenario_labels",
    )
    scenario_key = models.CharField(max_length=255)
    suite = models.CharField(max_length=120, blank=True, default="")
    tags = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "simulate_harness_scenario_label"
        constraints = [
            models.UniqueConstraint(
                fields=["environment", "scenario_key"],
                name="uniq_harness_scenario_label",
            ),
        ]
