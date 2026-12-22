"""The "Fix my agent" contract: what the user asks for, and what the platform and the
improvement engine (in its sandbox) say to each other."""

from enum import StrEnum
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from simulate.pydantic_schemas.evidence_import import ImportKind

# What one fix may ask for; the launch form shows the same limits.
SCENARIOS_MAX = 200
BUDGET_CREDITS_MAX = 500
MAX_MINUTES_MAX = 24 * 60
# Held-back cases a fix needs to count as verified. On a failure that fails every baseline
# run, 4 pass a large real fix 87% of the time and 2 only 56%.
HELD_BACK_VERIFIED_MIN = 4
# A third of the failing cases are held back, once there are enough for a third to tell.
HELD_BACK_SHARE = 3
# A run with too few failing cases gets at least this many variations of each written
# first, oversampling up to VARIATIONS_PER_CASE_MAX when few cases must clear a larger
# shortfall so typical variation reproduction rates still reach the floor.
VARIATIONS_PER_CASE = 3
VARIATIONS_PER_CASE_MAX = 6
# How much slower a candidate's replies, and how much more its own model calls per
# conversation, may be than the base version's, in percent, unless the user says.
MARGIN_PCT_DEFAULT = 25
MARGIN_PCT_MAX = 1000
ALLOWED_MODELS_MAX = 50
# Outside attempts a source run takes: its held-back split is seeded by its id, so the cap
# counts attempts on the run, however they are linked.
OUTSIDE_ATTEMPTS_MAX = 4
OUTSIDE_SUMMARY_MAX = 2000
DEFAULT_AGENT_BUDGET_CREDITS = 15
LOCKED_PATHS_MAX = 200

# Stored Epoch budgets (AgentEpochConstraint.constraints, AgentFixIssueJob.launch)
# carry this key once their budget_credits is in $1.00 credits. A stored dict
# without it was written when 1 credit was $0.01 (simulate migration 0175
# converts those; the readers convert any written later by older code).
BUDGET_CREDIT_UNIT_KEY = "budget_credit_unit"
BUDGET_CREDIT_UNIT_USD = "usd_1"
LEGACY_CENTS_PER_CREDIT = 100
# The request maximum when 1 credit was $0.01. A request budget above
# BUDGET_CREDITS_MAX and up to this can only be in those units.
LEGACY_BUDGET_CREDITS_MAX = 50_000


def legacy_cent_credits_to_usd_credits(value: Any) -> int:
    """Convert a stored $0.01-unit credit amount to whole $1.00 credits.

    Rounds down so a stored cap never grows, but a positive amount keeps at
    least 1 credit so it does not turn into a block. Negative (unlimited)
    and zero pass through.
    """
    cents = int(value)
    if cents <= 0:
        return cents
    return max(1, cents // LEGACY_CENTS_PER_CREDIT)


def stored_budget_in_usd_credits(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a stored Epoch dict with ``budget_credits`` in $1.00 credits."""
    if raw.get(BUDGET_CREDIT_UNIT_KEY) == BUDGET_CREDIT_UNIT_USD:
        return raw
    upgraded = dict(raw)
    if upgraded.get("budget_credits") is not None:
        upgraded["budget_credits"] = legacy_cent_credits_to_usd_credits(
            upgraded["budget_credits"]
        )
    upgraded[BUDGET_CREDIT_UNIT_KEY] = BUDGET_CREDIT_UNIT_USD
    return upgraded


def mark_budget_in_usd_credits(raw: dict[str, Any]) -> dict[str, Any]:
    """Tag a dict about to be stored: its ``budget_credits`` is in $1.00 credits."""
    return {**raw, BUDGET_CREDIT_UNIT_KEY: BUDGET_CREDIT_UNIT_USD}


class Surface(StrEnum):
    PROMPT = "prompt"
    TOOLS = "tools"
    SETTINGS = "settings"
    CODE = "code"


# Safe defaults when an agent has no saved Constraints: missing never means everything.
DEFAULT_AGENT_SURFACES: tuple[Surface, ...] = (Surface.PROMPT, Surface.TOOLS)


def variations_per_case_for(failing_cases: int, floor: int) -> int:
    """Variations to write per failing case when ``failing_cases`` is below ``floor``.

    Returns 0 when ``failing_cases <= 0`` or ``failing_cases >= floor``. Otherwise
    targets a 2.5x safety margin over the shortfall (40% reproduction clears ``floor``
    where uncapped), clamped to ``[VARIATIONS_PER_CASE, VARIATIONS_PER_CASE_MAX]``.
    """
    if failing_cases <= 0 or failing_cases >= floor:
        return 0
    shortfall = floor - failing_cases
    needed = -(-(5 * shortfall) // (2 * failing_cases))
    return max(VARIATIONS_PER_CASE, min(VARIATIONS_PER_CASE_MAX, needed))


def model_key(name: str) -> str:
    """A model's name as the lock compares it, without its provider: the engine counts
    "vertex_ai/gemini-3.8-flash" as the allowed "gemini-3.8-flash"."""
    return name.strip().lower().rsplit("/", 1)[-1]


class AgentEpochModelConstraint(BaseModel):
    """Whether an Epoch may switch this agent's model, and which models it may use."""

    mode: Literal["locked", "approved"] = "locked"
    approved: list[str] = Field(default_factory=list, max_length=ALLOWED_MODELS_MAX)

    @field_validator("approved")
    @classmethod
    def _clean_approved(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            trimmed = item.strip()
            if not trimmed:
                raise ValueError("approved model names cannot be blank")
            if len(trimmed) > 200:
                raise ValueError("approved model name must be at most 200 characters")
            if trimmed not in cleaned:
                cleaned.append(trimmed)
        return cleaned


class AgentEpochConstraints(BaseModel):
    """Per-agent rules every Epoch reads and may only narrow, never widen."""

    surfaces: list[Surface] = Field(
        default_factory=lambda: list(DEFAULT_AGENT_SURFACES)
    )
    locked_paths: list[str] = Field(default_factory=list, max_length=LOCKED_PATHS_MAX)
    model: AgentEpochModelConstraint = Field(default_factory=AgentEpochModelConstraint)
    budget_credits: int = Field(
        default=DEFAULT_AGENT_BUDGET_CREDITS, ge=1, le=BUDGET_CREDITS_MAX
    )
    max_minutes: int | None = Field(default=None, ge=1, le=MAX_MINUTES_MAX)
    cost_margin_pct: int = Field(default=MARGIN_PCT_DEFAULT, ge=0, le=MARGIN_PCT_MAX)
    reply_latency_margin_pct: int = Field(
        default=MARGIN_PCT_DEFAULT, ge=0, le=MARGIN_PCT_MAX
    )

    @field_validator("surfaces")
    @classmethod
    def _normalize_surfaces(cls, value: list[Surface]) -> list[Surface]:
        seen = set(value)
        return [surface for surface in Surface if surface in seen]

    @field_validator("locked_paths")
    @classmethod
    def _clean_locked_paths(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            trimmed = item.strip()
            if not trimmed:
                raise ValueError("locked paths cannot be blank")
            if len(trimmed) > 512:
                raise ValueError("locked path must be at most 512 characters")
            if any(ch in trimmed for ch in ("\n", "\r", "\x00")):
                raise ValueError("locked path contains invalid control characters")
            if trimmed not in cleaned:
                cleaned.append(trimmed)
        return cleaned


def default_epoch_constraints() -> AgentEpochConstraints:
    """Safe defaults when an agent has no saved Constraints: missing never means
    everything (Prompt and Tools only, model locked, no protected paths)."""
    return AgentEpochConstraints()


def parse_epoch_constraints(raw: object) -> AgentEpochConstraints:
    """Parse stored Constraints JSON into validated ``AgentEpochConstraints``.

    Missing or null always resolves to safe defaults (Prompt and Tools only).
    """
    if raw is None:
        return default_epoch_constraints()
    if isinstance(raw, AgentEpochConstraints):
        return raw
    return AgentEpochConstraints.model_validate(raw)


class Ending(StrEnum):
    READY = "ready"
    NO_IMPROVEMENT = "no_improvement"
    NOT_REPRODUCED = "not_reproduced"
    OUT_OF_BUDGET = "out_of_budget"
    OUT_OF_TIME = "out_of_time"
    FAILED = "failed"


class FixStep(StrEnum):
    """Where a fix is, in the steps the user follows. Variations comes first, and only
    for a run with too few failing cases."""

    VARIATIONS = "variations"
    REPRODUCE = "reproduce"
    SEARCH = "search"
    VERIFY = "verify"
    DONE = "done"


class CandidateOutcome(StrEnum):
    PENDING = "pending"
    REJECTED = "rejected"
    FINALIST = "finalist"
    WINNER = "winner"


class FixEvidence(BaseModel):
    """An evidence import that added some of a fix's targets to the suite: the evidence the
    fix came from. Ids only, never a source's name or content."""

    import_id: str
    source_kind: ImportKind
    # The added cases among the targets, in import order: each one's source and the scenario
    # it became.
    source_ids: list[str]
    scenario_keys: list[str]


# A caller of an outside attempt's routes that cannot read every case of the run: a
# coding agent's key, or an MCP sign-in granted only a coding agent's tools.
CodingAgentReader = Literal["coding_agent_key", "coding_agent_mcp"]


class OutsideChangedFile(BaseModel):
    """A file an outside attempt changes, with its lines as `git diff --numstat` counts
    them, so its coding agent can tell what it sent from what it tested."""

    path: str
    added: int
    removed: int


class OutsideCandidate(BaseModel):
    """A fix a person's own coding agent submitted. With it the engine runs verify mode:
    no Diagnose, no proposer and no model calls, only the verdict on the submitted tree."""

    # The coding agent's own words for its change, shown on the attempt and the PR.
    summary: str = Field(max_length=OUTSIDE_SUMMARY_MAX)
    # This attempt's number among the outside attempts on the source run.
    number: int = Field(ge=1, le=OUTSIDE_ATTEMPTS_MAX)
    # Who sent it, when that caller cannot read every case of the run: only from such a
    # caller does an attempt hold cases back (CodingAgentReader). None for any other.
    reader: CodingAgentReader | None = None
    # The files its change touches, counted when it was submitted.
    changed_files: list[OutsideChangedFile] = Field(default_factory=list)


class VerifyChangeSpec(BaseModel):
    """A user-selected agent version verified without a coding sandbox: one check run
    on the baseline run's targets, held-back cases, and passing must-pass cases."""

    candidate_agent_version_id: UUID
    candidate_version_number: int | None = None
    summary: str = Field(default="", max_length=OUTSIDE_SUMMARY_MAX)
    number: int = Field(default=1, ge=1, le=OUTSIDE_ATTEMPTS_MAX)


class RecheckSpec(BaseModel):
    """Re-checking an earlier Epoch's winning patch on the environment's newer
    agent version without a coding sandbox."""

    source_fix_run_id: UUID
    source_fix_run_number: int | None = None
    source_candidate_id: UUID
    target_agent_version_id: UUID
    target_version_number: int | None = None
    reused_baseline_run_id: UUID | None = None
    rebased_candidate_version_id: UUID | None = None
    rebased_base_commit: str = ""


class StoppedAtBudget(BaseModel):
    """Progress recorded when an Epoch stopped at its credit budget."""

    tried: int = Field(ge=0)
    of: int = Field(ge=0)


class FixRequest(BaseModel):
    """What the user asked for. Stored on the run as it was asked."""

    target_scenario_keys: list[str] = Field(min_length=1, max_length=SCENARIOS_MAX)
    # Cases that pass today and must still pass: every candidate shown is checked on them,
    # on top of what the engine itself guards.
    protected_scenario_keys: list[str] = Field(
        default_factory=list, max_length=SCENARIOS_MAX
    )
    # The failing cases among the targets that the worker never sees: the verdict proves the
    # fix holds on them. Chosen at launch; empty when there are too few to split.
    held_back_scenario_keys: list[str] = Field(default_factory=list)
    # The sub-goals that failed on the targets; the engine proves the fix on them.
    failing_sub_goals: list[str] = Field(min_length=1)
    surfaces: list[Surface] = Field(min_length=1)
    locked_paths: list[str] = Field(default_factory=list)
    budget_usd: float = Field(gt=0, le=BUDGET_CREDITS_MAX)
    # Cumulative time limit across in-place extensions; each segment caps at MAX_MINUTES_MAX.
    max_minutes: int = Field(gt=0)
    # Set at launch on a run with too few failing cases: the fix's first step writes
    # variations of them, and clears it once the variations that failed are targets.
    variations_pending: bool = False
    # Variations per failing case locked at launch; older runs without this field wrote
    # VARIATIONS_PER_CASE each.
    variations_per_case: int = Field(
        default=VARIATIONS_PER_CASE, ge=1, le=VARIATIONS_PER_CASE_MAX
    )
    # Each variation that became a target, with the failing case it varies: it is held
    # back with that case, and counts as that case toward verified.
    variation_parents: dict[str, str] = Field(default_factory=dict)
    # The locked version whose test split chose the held-back cases, picked at launch so
    # an unlock mid-Epoch changes nothing; None when a sample chose them.
    locked_version_id: UUID | None = None
    # The models the agent may call. Every model call a check run's spans show must name
    # one of them; with no spans, only the candidate's diff is checked.
    allowed_models: list[str] = Field(
        default_factory=list, max_length=ALLOWED_MODELS_MAX
    )
    # Optional engine (proposer) model selected from settings.AGENT_FIX_ENGINE_MODELS.
    proposer_model: str | None = None
    # How much slower a candidate's median reply, and how much more its agent's median
    # spend per conversation, may be than the base version's, in percent; and a limit on
    # that spend in US dollars.
    reply_latency_margin_pct: int = Field(
        default=MARGIN_PCT_DEFAULT, ge=0, le=MARGIN_PCT_MAX
    )
    cost_margin_pct: int = Field(default=MARGIN_PCT_DEFAULT, ge=0, le=MARGIN_PCT_MAX)
    cost_limit_usd: float | None = Field(default=None, gt=0)
    # Set at launch from the source run's spans: whether they named the agent's models,
    # and whether the agent exported its model calls at all. Without them a check run's
    # models and agent cost cannot be read, and those checks read as not verified.
    observes_models: bool = False
    meters_agent_cost: bool = False
    # Set at launch: the source run's agent names no tracing, so only the sandbox's own
    # measuring saw its model calls. The fix page and the pull request say so.
    measured_automatically: bool = False
    # Derived at launch, never asked: the evidence imports that added any target to the suite.
    # Empty when the fix did not start from evidence.
    evidence: list[FixEvidence] = Field(default_factory=list)
    # Set when the fix verifies a tree a person's own coding agent submitted.
    outside_candidate: OutsideCandidate | None = None
    # Set when the run verifies a user-selected agent version without an authoring sandbox.
    verify_change: VerifyChangeSpec | None = None
    # Set when the run re-checks a previous winner's patch on a newer agent version.
    recheck: RecheckSpec | None = None
    # Optional user-edited diagnosis text carried from an Error Feed issue into the Epoch.
    diagnosis_override: str | None = None
    # The root cause the Error Feed issue's last root-cause analysis found, carried
    # beside the diagnosis when the Epoch started from that issue.
    rca_synthesis: str | None = None
    # When continued after out_of_budget: previous budget and new total lineage budget (USD).
    continued_from_budget_usd: float | None = Field(default=None, gt=0)
    lineage_budget_usd: float | None = Field(default=None, gt=0)
    # Sub-goals excused by the suite proof per scenario when the fix launched, frozen so
    # inventory, baseline, and candidate check runs grade against one consistent set.
    # None on runs created before this field existed (readers fall back to the live proof).
    excused_sub_goals: dict[str, list[str]] | None = None

    def validate_disjoint_scenario_keys(self) -> Self:
        """Enforce disjoint target and protected scenario keys on new request intake."""
        if self.target_scenario_keys and self.protected_scenario_keys:
            overlap = sorted(
                set(self.target_scenario_keys) & set(self.protected_scenario_keys)
            )
            if overlap:
                joined = ", ".join(overlap)
                raise ValueError(
                    "target_scenario_keys and protected_scenario_keys must be disjoint"
                    f" (overlapping: {joined})"
                )
        return self


class InventoryScenario(BaseModel):
    key: str
    name: str
    tests: str
    use_case: str
    sub_goals: list[str]


class EngineBrief(BaseModel):
    """Everything the engine needs to start or resume. Held-back scenarios are part of the
    inventory: the engine's verdict keeps them from the coder."""

    fix_run_id: str
    environment_name: str
    base_agent_version_id: str
    base_commit: str
    request: FixRequest
    inventory: list[InventoryScenario]
    # The models earlier launches stopped using in the last hour because their calls were
    # lost: a relaunch starts without them.
    lost_models: list[str] = Field(default_factory=list)
    # Where a relaunched engine picks up: its attempts are numbered after the last candidate
    # an earlier launch sent, and its budget starts from what the fix has committed.
    last_attempt: int
    committed_usd: float
    # What a check run reserves of the fix's budget for each execution: a screen or the
    # variations, which are never graded, and a run a winner's grading reads (the baseline
    # repeats and a final check), its billed evals included.
    worst_case_usd_per_execution: float
    worst_case_usd_per_graded_execution: float
    deadline_at: str
    # The source run's trials that failed a sub-goal on the targets the engine searches:
    # Diagnose reads them while Reproduce runs. Never a held-back target.
    source_failures: list["CheckRecord"] = Field(default_factory=list)
    checkpoint: dict[str, Any] | None = None
    launch: int | None = None


class CandidateCreated(BaseModel):
    candidate_id: str
    agent_version_id: str
    preflight_status: str


class CheckRunRequest(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    # The base version or one of this run's candidates.
    agent_version_id: UUID
    scenario_keys: list[str] = Field(min_length=1)
    trials: int = Field(ge=1, le=20)
    # Which repeat of a check this run is: it sets the run's seed.
    repeat: int = Field(default=1, ge=1, le=20)


class FailureOwner(StrEnum):
    """Who can fix a failure: the platform, or the user (their credentials, source or plan)."""

    OURS = "ours"
    USER = "user"


class CheckFailure(BaseModel):
    """Why a check run, or one trial of it, failed to say anything about the agent."""

    owner: FailureOwner
    code: str
    message: str


class CheckRecord(BaseModel):
    """One scenario trial of a check run, in the engine's record shape."""

    scenario_key: str
    trial: int
    # "ok" when every sub-goal was judged; "error" when the trial says nothing about the agent.
    status: str
    error: str
    failure: CheckFailure | None = None
    sub_goals: dict[str, bool]
    reasons: dict[str, str]
    transcript: str
    # How long the conversation took; none for a trial that never had one.
    duration_s: float | None = None
    # The agent's own model calls, from the spans it exported: the models they named, how
    # many LLM spans arrived, and what they cost. The cost is none when no span arrived,
    # or when one counted tokens but no cost: an unpriced model is not free.
    models: list[str] = Field(default_factory=list)
    spans_seen: int = 0
    agent_cost_usd: float | None = None
    # The models of its spans that carried no cost: an unpriced model leaves the cost none.
    unpriced_models: list[str] = Field(default_factory=list)
    # The sandbox could not measure one of its model calls: its spans arrived, so none is
    # lost, and its cost is none.
    instrumentation_partial: bool = False
    # The median time from a user turn to the agent's first reply to it; for a voice call,
    # the agent's average latency. None when the conversation does not say.
    reply_latency_ms: float | None = None


class CheckRunStatus(BaseModel):
    run_id: str
    state: str
    finished: bool
    total: int
    # Set when the run itself failed, after its own retries.
    failure: CheckFailure | None = None
    records: list[CheckRecord]
    # The parallelism the run really had, once it has finished.
    parallelism: int | None = None
    # What the fix's limit is held against now, check runs included, so the engine's own
    # budget follows what the platform counts.
    committed_usd: float | None = None
    # The run's spans could not be read: its calls carry no model, cost or span count, and
    # the engine reads the run again before it fails the fix as ours.
    usage_unreadable: bool = False


class VerdictTierPart(BaseModel):
    """One check of a tier that holds several, with its own status."""

    name: str
    # passed | failed | skipped
    status: str
    detail: str = ""


class CeilingNumbers(BaseModel):
    """A ceiling's medians on the finalist's repeats, in seconds or US dollars per
    conversation: the candidate's, the base version's, the most the margin allows, and
    the limit set at launch. A number nothing measured is None."""

    baseline: float | None = None
    candidate: float | None = None
    allowed: float | None = None
    limit: float | None = None


class VerdictTier(BaseModel):
    """One check of the verdict, in the order the engine runs them."""

    name: str
    # passed | failed | pending | skipped
    status: str
    detail: str = ""
    # The checks inside the tier: the ceilings tier holds reply latency and agent cost,
    # so one measured and one not show apart.
    parts: list[VerdictTierPart] = Field(default_factory=list)
    # The ceilings tier's numbers, so a verdict shows what it was decided on.
    latency: CeilingNumbers | None = None
    cost: CeilingNumbers | None = None


class CandidateVerdict(BaseModel):
    accepted: bool
    reason: str
    target_pass_rate: tuple[float, float] | None = None
    held_back_pass_rate: tuple[float, float] | None = None
    must_pass_regressions: list[str] = Field(default_factory=list)
    # Must-pass checks that dropped within the baseline's own noise: shown, not counted.
    must_pass_within_noise: list[str] = Field(default_factory=list)
    tiers: list[VerdictTier] = Field(default_factory=list)


class EvalWarning(BaseModel):
    """A platform eval the winner passes less often than the base version."""

    name: str
    pass_rate: float
    base_pass_rate: float
    trials: int
    base_trials: int


class EvalGrading(StrEnum):
    """How far the platform's evals of a fix's winner are. A fix grades only once it has a
    winner, and its winner ships only once grading is no longer pending."""

    NONE = "none"  # No winner, so nothing is graded.
    PENDING = "pending"
    DONE = "done"
    # A grading job ended without a verdict: the winner can ship, but the evals did not
    # check all of it.
    INCOMPLETE = "incomplete"


class EvalReview(BaseModel):
    grading: EvalGrading
    warnings: list[EvalWarning] = Field(default_factory=list)
    # The platform evals compared, so "none did worse" is said only when some ran.
    compared: int = 0


class CandidateUpdate(BaseModel):
    candidate_id: UUID
    outcome: CandidateOutcome
    verdict: CandidateVerdict | None = None
    pr_title: str | None = Field(default=None, max_length=200)


class FixPlan(BaseModel):
    """The comparison the engine froze: how many scenarios of each kind, and its noise."""

    target: int
    held_back: int
    must_pass: int
    protected: int = 0
    max_candidates: int
    repeats: int
    # How far the current version's pass rate moved between its repeats, in points.
    baseline_spread_pts: int


class FixDiagnosis(BaseModel):
    causes: list[str] = Field(default_factory=list)


class FlakyProtectedCase(BaseModel):
    """A protected case the current version does not pass on every baseline run, so the fix
    could not be held to it: one sub-goal of it, with its baseline passes."""

    key: str
    name: str | None = None
    sub_goal: str
    passed: int = Field(ge=0)
    runs: int = Field(ge=1)


class EngineReport(BaseModel):
    """Progress, and at the end the run's ending. A report with an ending is the last."""

    stage: str = Field(max_length=32)
    step: FixStep | None = None
    plan: FixPlan | None = None
    diagnosis: FixDiagnosis | None = None
    candidates: list[CandidateUpdate] = Field(default_factory=list)
    ending: Ending | None = None
    summary: str = ""
    pr_title: str | None = Field(default=None, max_length=200)
    # With the failed ending: what failed and who can fix it.
    failure: CheckFailure | None = None
    winner_candidate_id: UUID | None = None
    # With the ending: the protected cases the fix could not be held to. An engine from
    # before this field sends none.
    flaky_protected: list[FlakyProtectedCase] = Field(default_factory=list)
    # The models this launch stopped using because their calls were lost, and the last
    # error it could not recover from. The fix keeps both across launches.
    lost_models: list[str] = Field(default_factory=list)
    # The user reads last_error in the failure message: the engine sends one of its
    # fixed sentences (lastErrorOf, workers/agent-fix/util.mjs), never its own text.
    last_error: str | None = None
    # Set when the engine stopped at its budget or time cap, naming how many candidates ran.
    stopped_at_budget: StoppedAtBudget | None = None
    checkpoint: dict[str, Any] | None = None


class EngineModels(BaseModel):
    """The OpenAI-compatible model gateway the engine's planner and coder call."""

    base_url: str
    api_key: str


class EngineCapability(BaseModel):
    """/run/futureagi/agent-fix.json: how the engine in its sandbox reaches the platform.
    Credentials travel in this file only, never in the sandbox's environment."""

    fix_run_id: str
    api_base: str
    token: str
    expires_at: str
    models: EngineModels


class AgentIdentity(BaseModel):
    """The agent version a fix or a run is about, as the user names it."""

    id: str | None = None
    name: str
    # github | archive
    kind: str
    version_id: str
    version_number: int | None
    # Branch and commit of a GitHub agent, e.g. "main @ 0487e25"; None otherwise.
    ref: str | None


class LaunchSourceRun(BaseModel):
    id: str
    number: int | None
    state: str
    finished_at: str | None


class LaunchEnvironment(BaseModel):
    id: str
    name: str
    version: int | None


class LaunchScenario(BaseModel):
    key: str
    name: str
    # True when every judged sub-goal held in every trial; None when nothing was judged.
    passed: bool | None
    failing_sub_goals: list[str]
    # Each trial's outcome in trial order: "passed", "failed", or None when not judged.
    trial_outcomes: list[str | None] = Field(default_factory=list)
    # The evidence import that added this scenario to the suite; None for any other scenario.
    evidence_import_id: str | None = None
    # Its split in the run's locked version; None off one, or when it can't be scored.
    split: Literal["train", "test"] | None = None


class LaunchSuggested(BaseModel):
    target_scenario_keys: list[str]
    protected_scenario_keys: list[str]


class LaunchSurface(BaseModel):
    id: Surface
    label: str
    allowed: bool
    reason: str | None = None


class LaunchDefaults(BaseModel):
    surfaces: list[Surface]
    locked_paths: list[str] = Field(default_factory=list)
    budget_credits: int
    max_minutes: int
    # The models the run's spans show the agent called; empty when they named none.
    allowed_models: list[str]
    # Whether the run's spans exported the agent's model calls, so a fix can measure
    # their cost even when they name no model.
    agent_cost_metered: bool
    # Whether the sandbox could measure none of those calls (another SDK or a direct
    # HTTP request), so their cost is unknown however a fix runs.
    agent_calls_unmeasured: bool = False
    reply_latency_margin_pct: int
    cost_margin_pct: int


class LaunchLimits(BaseModel):
    budget_credits_max: int
    max_minutes_max: int
    # The fewest failing cases a launch takes.
    scenarios_min: int
    # The failing cases a fix needs; with fewer, it writes variations of each first.
    cases_min: int
    variations_per_case: int
    # Upper bound per failing case when few cases must clear a larger shortfall.
    variations_per_case_max: int = VARIATIONS_PER_CASE_MAX
    # The fewest failing cases a fix that writes variations can still end verified from.
    verified_cases_min: int
    scenarios_max: int


class LaunchBlocked(BaseModel):
    code: str
    message: str
    # The issue whose epoch is starting in the environment, for issue_epoch_measuring.
    cluster_id: str | None = None


class ShipPath(StrEnum):
    # A GitHub agent's winner ships as a pull request on its repository.
    PULL_REQUEST = "pull_request"
    # An uploaded agent's winner ships by becoming the environment's default.
    MAKE_DEFAULT = "make_default"


class ShipReadiness(BaseModel):
    """How an epoch's winner would ship, known before launch."""

    path: ShipPath
    # Set when a pull request could not open now, with what to do; the winner's patch
    # can be downloaded either way.
    blocked: LaunchBlocked | None = None


class LaunchOrgQuotas(BaseModel):
    """Organization-wide Epoch concurrency, monthly quota, and spend cap usage."""

    running: int
    max_running: int
    queued: int
    max_queued: int
    monthly_runs_used: int
    monthly_runs_limit: int
    monthly_spend_credits: float
    monthly_spend_limit_credits: int
    remaining_spend_credits: float | None = None


class LaunchOptions(BaseModel):
    """Everything the launch form shows and prefills for one finished run."""

    source_run: LaunchSourceRun
    environment: LaunchEnvironment
    # None when neither the run nor its environment has an agent version.
    agent: AgentIdentity | None
    scenarios: list[LaunchScenario]
    suggested: LaunchSuggested
    surfaces: list[LaunchSurface]
    defaults: LaunchDefaults
    limits: LaunchLimits
    # Set when Start must be disabled, with the reason launch would give.
    blocked: LaunchBlocked | None = None
    # Set when a launch that writes variations would be refused, with the reason.
    variations_blocked: LaunchBlocked | None = None
    # The targets' cases the epoch holds back to prove its fix, picked as launch picks
    # them. On a locked version: the failing ones in its test split. Otherwise: empty
    # below the fewest it holds any back from, None when the epoch first writes
    # variations, since the held-back cases are picked with them.
    held_back_scenario_keys: list[str] | None
    # None for an agent Epoch can't change.
    ship: ShipReadiness | None
    # What chooses the held-back cases: the run's locked version's test split, or a
    # sample.
    held_back_from: Literal["locked_version", "sample"] = "sample"
    # The label of the run's locked version; None off one.
    locked_version_label: str | None = None
    # Effective Constraints on this run's agent; None when no agent version is linked.
    agent_constraints: AgentEpochConstraints | None = None
    # Scenarios in the source run that failed without any failing sub-goal and so cannot
    # be targeted by an Epoch.
    excluded_without_sub_goal_count: int = 0
    # Organization-wide Epoch concurrency, monthly quota, and spend cap snapshot.
    quotas: "LaunchOrgQuotas | None" = None


class CodingAgentTarget(BaseModel):
    """A failing case a person's own coding agent is asked to fix. Never a held-back one."""

    key: str
    name: str
    failing_sub_goals: list[str]


class OutsideAttempts(BaseModel):
    used: int
    max: int


class CodingAgentBrief(BaseModel):
    """What a person's own coding agent reads to fix a failed run, then submit its tree.
    Nothing in it names a held-back case."""

    source_run: LaunchSourceRun
    environment: LaunchEnvironment
    # None when neither the run nor its environment has an agent version: launch
    # options' refusal blocks the brief then.
    agent: AgentIdentity | None
    # The commit a GitHub agent's change must build on; "" for an uploaded agent.
    base_commit: str
    # The agent's files as the run ran them: the submitted tree holds each it keeps,
    # changed or not, and may add new ones. One left out is deleted.
    files: list[str]
    targets: list[CodingAgentTarget]
    protected_scenario_keys: list[str]
    # The paths earlier attempts on the run locked; every later attempt keeps them.
    locked_paths: list[str]
    failures: list[CheckRecord]
    attempts: OutsideAttempts
    blocked: LaunchBlocked | None = None
    # The prompt the coding agent follows, in markdown.
    instructions: str


class AttemptTier(BaseModel):
    name: str
    status: str
    # The static and target tiers' only: the others are named, not shown.
    detail: str = ""


class AttemptVerdict(BaseModel):
    """An outside attempt's verdict as its coding agent reads it: tier statuses, and the
    detail of the tiers it may learn from. Nothing in it names a held-back case."""

    id: str
    number: int
    state: str
    step: FixStep | None
    ending: Ending | None
    failure: LaunchBlocked | None
    summary: str
    tiers: list[AttemptTier]
    # Whether it uses one of the run's attempts: its change got a verdict, or it is still
    # being checked (selectors.agent_fix_outside.counts_as_attempt).
    counted: bool
    must_pass_regressions: list[str]
    patch_available: bool
    pull_request_url: str
    # What the attempt changed, file by file, to compare with `git diff --numstat` on the
    # tree its coding agent tested.
    changed_files: list[OutsideChangedFile] = Field(default_factory=list)


class VariationsProgress(BaseModel):
    """Live progress of a fix's first step while writing or checking variations."""

    phase: Literal["writing", "checking"]
    target_count: int = Field(ge=0)
    submitted_count: int = Field(ge=0)
    written_count: int = Field(ge=0)
    checked_count: int = Field(ge=0)
    check_total: int = Field(ge=0)
    elapsed_seconds: int = Field(ge=0)
