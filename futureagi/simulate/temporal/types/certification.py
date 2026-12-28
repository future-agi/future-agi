from dataclasses import dataclass, field

# Shared between CertificationCaseWorkflow's activity retry policy and
# certification_submit_run's final-attempt failure cleanup.
ACTIVITY_MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class CertificationWorkflowInput:
    campaign_id: str


@dataclass(frozen=True)
class CertificationCaseInput:
    case_id: str
    expected_terminal: str = "completed"
    max_duration_seconds: int = 7200
    allow_advance: bool = False


@dataclass(frozen=True)
class CertificationCasesOutput:
    pending_cases: list[CertificationCaseInput] = field(default_factory=list)
    active_cases: list[CertificationCaseInput] = field(default_factory=list)
    max_active_cases: int = 2
    cancel_requested: bool = False


@dataclass(frozen=True)
class CertificationSubmitOutput:
    hosted_harness_job_id: str = ""
    settled: bool = False
    run_after_build: bool = True


@dataclass(frozen=True)
class CertificationAdvanceOutput:
    advanced: bool = False


@dataclass(frozen=True)
class CertificationPollOutput:
    done: bool
    job_state: str


@dataclass(frozen=True)
class CertificationReconcileOutput:
    ok: bool
    missing: list[str]
    failure_class: str | None


@dataclass(frozen=True)
class CertificationResultInput:
    case_id: str
    outcome: str
    failure_class: str | None = None
    failure_detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CertificationCampaignInput:
    campaign_id: str


@dataclass(frozen=True)
class CertificationNotifyOutput:
    delivered: int
    failed: int
    skipped: int


@dataclass(frozen=True)
class CertificationFinalizeOutput:
    state: str
    cases_completed: int = 0
    cases_failed: int = 0


@dataclass(frozen=True)
class CertificationWorkflowOutput:
    campaign_id: str
    state: str
    cases_completed: int
    cases_failed: int
