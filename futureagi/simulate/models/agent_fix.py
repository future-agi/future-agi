import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class AgentFixRun(BaseModel):
    """One "Fix my agent" run: the improvement engine works on an environment's agent in a
    sandbox and proposes candidate agent versions, proven on the environment's scenarios."""

    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        STOPPING = "stopping", "Stopping"
        READY = "ready", "Ready for review"
        NO_IMPROVEMENT = "no_improvement", "No safe improvement"
        NOT_REPRODUCED = "not_reproduced", "Could not reproduce"
        OUT_OF_BUDGET = "out_of_budget", "Stopped at budget"
        OUT_OF_TIME = "out_of_time", "Stopped at time limit"
        STOPPED = "stopped", "Stopped"
        FAILED = "failed", "Failed"
        # Even with variations of its failing cases, too few failed to prove a fix.
        TOO_FEW_CASES = "too_few_cases", "Too few failing cases"

    class ClosedAs(models.TextChoices):
        SUPERSEDED = "superseded", "Superseded"
        DISMISSED = "dismissed", "Dismissed"

    ACTIVE_STATES = (State.QUEUED, State.RUNNING, State.STOPPING)
    PAUSE_STATES = (State.OUT_OF_BUDGET, State.OUT_OF_TIME)
    # The endings an Epoch can reach before any check of a candidate's change: a
    # failure, the platform's or the agent's, a baseline that passed when measured
    # again, the budget or time limit, a stop (a person's own included), or too few failing cases.
    UNCHECKED_ENDINGS = frozenset(
        {
            State.FAILED,
            State.NOT_REPRODUCED,
            State.OUT_OF_BUDGET,
            State.OUT_OF_TIME,
            State.STOPPED,
            State.TOO_FEW_CASES,
        }
    )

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
        "simulate.HostedHarnessJob", on_delete=models.CASCADE, related_name="+"
    )
    source_run = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    base_agent_version = models.ForeignKey(
        "simulate.AgentVersion", on_delete=models.PROTECT, related_name="+"
    )
    # The suite version the fix runs on when it wrote variations of its failing cases;
    # null runs the source run's.
    suite_version = models.ForeignKey(
        "simulate.HarnessSuiteVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # The failed fix this one starts again: check runs that one finished are reused.
    retried_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="retries",
    )
    # The previous outside attempt on the same source run: a person's own coding agent
    # submitted the fix this one verifies. Check runs that one finished are reused.
    attempt_of = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="next_attempts",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    state = models.CharField(max_length=32, choices=State.choices, default=State.QUEUED)
    # The engine's current stage, as it last reported it.
    stage = models.CharField(max_length=32, blank=True, default="")
    # Which of the user's four steps that stage belongs to (simulate.pydantic_schemas.agent_fix.FixStep).
    step = models.CharField(max_length=16, blank=True, default="")
    # The comparison the engine froze (FixPlan), and what it diagnosed (FixDiagnosis).
    plan = models.JSONField(null=True, blank=True)
    diagnosis = models.JSONField(null=True, blank=True)
    # What the user asked for (simulate.pydantic_schemas.agent_fix.FixRequest).
    request = models.JSONField()
    spent_usd = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    # The engine's closing report (simulate.pydantic_schemas.agent_fix.FixReport).
    report = models.JSONField(null=True, blank=True)
    # What the fix keeps from its engines' reports across launches: lost_models, each model
    # a launch stopped using with when it was lost, and last_error, the last error an engine
    # could not recover from.
    engine_notes = models.JSONField(null=True, blank=True)
    failure = models.JSONField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    # The sandbox now running the engine. A relaunch rotates the token, so a sandbox
    # that outlived its attempt can no longer call back.
    sandbox_attempt = models.PositiveIntegerField(default=0)
    sandbox_ref = models.CharField(max_length=255, blank=True, default="")
    token_hash = models.CharField(max_length=64, blank=True, default="")
    token_expires_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    # Users who asked for an email when this epoch finishes (string UUIDs).
    notify_user_ids = models.JSONField(default=list, db_default=[], blank=True)
    # Stamped atomically before sending completion emails so retries never double-send.
    notified_at = models.DateTimeField(null=True, blank=True)
    # Orthogonal to `state`: marks an unshipped finished epoch superseded or dismissed
    # while preserving its original ending so Reopen restores it without data loss.
    closed_as = models.CharField(
        max_length=16,
        choices=ClosedAs.choices,
        blank=True,
        default="",
        db_default="",
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_agent_fix_run"
        constraints = [
            models.UniqueConstraint(
                fields=["environment"],
                condition=models.Q(state__in=["queued", "running", "stopping"]),
                name="uniq_active_agent_fix_per_environment",
            ),
        ]
        indexes = [
            models.Index(
                fields=["environment", "-created_at"], name="idx_agent_fix_env_created"
            ),
            models.Index(
                fields=["created_at", "id"],
                condition=models.Q(state="queued", deleted=False),
                name="idx_agent_fix_queued_fifo",
            ),
            models.Index(
                fields=["organization", "state"],
                condition=models.Q(
                    state__in=["queued", "running", "stopping"], deleted=False
                ),
                name="idx_agent_fix_org_active",
            ),
        ]


class AgentFixCandidate(BaseModel):
    """One change the engine proposed, stored as an agent version that is never made the
    environment's default unless the user asks."""

    class Outcome(models.TextChoices):
        PENDING = "pending", "Pending"
        REJECTED = "rejected", "Rejected"
        FINALIST = "finalist", "Finalist"
        WINNER = "winner", "Winner"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    fix_run = models.ForeignKey(
        AgentFixRun, on_delete=models.CASCADE, related_name="candidates"
    )
    attempt = models.PositiveSmallIntegerField()
    agent_version = models.ForeignKey(
        "simulate.AgentVersion", on_delete=models.PROTECT, related_name="+"
    )
    # The candidate's change against the base version, as a git patch.
    patch_object_key = models.CharField(max_length=512)
    # Each file that patch changes, as [path, added lines, removed lines], counted when it
    # was stored; null when it could not be counted.
    changed_files = models.JSONField(null=True, blank=True)
    summary = models.TextField(blank=True, default="")
    outcome = models.CharField(
        max_length=16, choices=Outcome.choices, default=Outcome.PENDING
    )
    verdict = models.JSONField(null=True, blank=True)
    # A GitHub agent's winner ships as a pull request on its repository, opened once.
    pull_request_url = models.URLField(max_length=512, blank=True, default="")
    # Who shipped a candidate only its must-pass check refused, and the reason they gave.
    override_reason = models.TextField(blank=True, default="")
    override_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    override_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_agent_fix_candidate"
        ordering = ("attempt",)
        constraints = [
            models.UniqueConstraint(
                fields=["fix_run", "attempt"], name="uniq_agent_fix_candidate_attempt"
            ),
        ]


class AgentFixIssueJob(BaseModel):
    """One Run Epoch from an evidence import (an Error Feed issue or any other source).
    For an issue, a sample of its traces is imported as evidence for one environment, and
    the builder drafts them into scenarios. A person reviews the drafts, and the kept ones
    join the environment's suite. A run of the current version on them is the baseline,
    and the epoch starts from that run.

    The issue, when there is one, is the import's (``EvidenceImport.source_issue``). The
    job's phase is derived from what it holds (selectors.agent_fix_issue.issue_job_phase),
    never stored."""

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
        "simulate.HostedHarnessJob", on_delete=models.CASCADE, related_name="+"
    )
    # An import holds one open job; Run Epoch asked again after one ended makes another.
    evidence_import = models.ForeignKey(
        "simulate.EvidenceImport", on_delete=models.CASCADE, related_name="issue_jobs"
    )
    # The traces picked, each with why (pydantic_schemas.agent_fix_issue.SamplePick).
    sample = models.JSONField(default=list)
    # What the person asked for at Run Epoch (pydantic_schemas.agent_fix_issue.IssueLaunch).
    launch = models.JSONField(null=True, blank=True)
    # The current version's run on the kept scenarios; the epoch starts from it.
    baseline_run = models.OneToOneField(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="issue_job_baseline",
    )
    # The epoch launched from the baseline. A retry of it is a new epoch that names this
    # one as retried_from.
    fix_run = models.OneToOneField(
        AgentFixRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="issue_job",
    )
    # Why the job ended before an epoch started: {code, message}.
    ending = models.JSONField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_agent_fix_issue_job"
        constraints = [
            # One baseline at a time per environment: its epoch takes the environment's
            # one active epoch once the baseline finishes.
            models.UniqueConstraint(
                fields=["environment"],
                condition=models.Q(
                    baseline_run__isnull=False,
                    fix_run__isnull=True,
                    ending__isnull=True,
                    deleted=False,
                ),
                name="uniq_measuring_issue_job_per_environment",
            ),
        ]
        indexes = [
            models.Index(
                fields=["environment", "-created_at"], name="idx_issue_job_env_created"
            ),
        ]


class AgentFixEvalTopUp(BaseModel):
    """What a fix's winner billed grading a check run it neither started nor adopted: a
    baseline an earlier fix's winner claimed, topped up with the verdicts it lacks. The run's
    ``fix_eval_cost_usd`` still holds every eval it billed; these rows are the part its owner
    does not pay, each charged to the fix whose winner queued it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    fix_run = models.ForeignKey(
        AgentFixRun, on_delete=models.CASCADE, related_name="eval_top_ups"
    )
    run = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="eval_top_ups",
    )
    eval_cost_usd = models.DecimalField(
        max_digits=10, decimal_places=4, default=0, db_default=0
    )

    class Meta:
        db_table = "simulate_agent_fix_eval_top_up"
        constraints = [
            models.UniqueConstraint(
                fields=["fix_run", "run"], name="uniq_agent_fix_eval_top_up"
            ),
        ]
