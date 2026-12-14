import math
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.conf import settings as django_settings
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from simulate.models import (
    AgentFixCandidate,
    AgentFixIssueJob,
    AgentFixRun,
    HostedHarnessJob,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.pydantic_schemas.agent_fix import (
    ALLOWED_MODELS_MAX,
    BUDGET_CREDITS_MAX,
    HELD_BACK_VERIFIED_MIN,
    MARGIN_PCT_DEFAULT,
    MARGIN_PCT_MAX,
    MAX_MINUTES_MAX,
    OUTSIDE_ATTEMPTS_MAX,
    OUTSIDE_SUMMARY_MAX,
    SCENARIOS_MAX,
    CandidateOutcome,
    Ending,
    EvalGrading,
    FailureOwner,
    FixStep,
    ShipPath,
    Surface,
    VariationsProgress,
)
from simulate.selectors.agent_fix import (
    QueuePosition,
    agent_identity,
    agent_moved_on,
    base_check_runs,
    candidate_display_number,
    candidate_display_numbers,
    candidate_siblings,
    current_agent_version_view,
    estimated_seconds_remaining,
    eval_review,
    fix_step,
    is_continuable,
    is_retryable,
    limited_validation,
    lineage_budget_usd,
    lineage_spent_usd,
    overridable_regressions,
    queue_positions_for_runs,
    recheck_preview,
    variations_progress,
    verdict_tiers,
)
from simulate.selectors.agent_fix_issue import jobs_of_epochs, live_issue
from simulate.selectors.agent_fix_outside import (
    BUDGET_HEADROOM,
    counts_as_attempt,
    hidden_epoch,
    hidden_verdict,
)
from simulate.selectors.agent_fix_verify import (
    aggregated_verify_candidates,
    check_run_cost_credits,
    checked_version_view,
    is_verify_change,
    is_verify_mode,
    usd_to_credits,
    verify_baseline_view,
    verify_chain,
)
from simulate.selectors.agent_fix_wording import (
    FixNames,
    candidate_wording,
    flaky_protected,
    stored_files,
)
from simulate.selectors.evidence_import import MAX_SOURCES
from simulate.serializers.agent_epoch_constraints import (
    AgentEpochConstraintsSerializer,
)
from simulate.serializers.harness_environment import HarnessVersionPersonSerializer
from simulate.services.harness_environment import environment_name


class CreditsField(serializers.FloatField):
    """US dollars billed, read as credits: 1 credit is $0.01."""

    def to_representation(self, value):
        if value is None:
            return None
        return round(float(value) * 100, 2)


class AgentFixLaunchSerializer(serializers.Serializer):
    # A run is known to the user by its test execution, as every run page names it.
    source_run_id = serializers.UUIDField()
    target_scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        min_length=1,
        max_length=SCENARIOS_MAX,
    )
    protected_scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        max_length=SCENARIOS_MAX,
        required=False,
        default=list,
    )
    surfaces = serializers.ListField(
        child=serializers.ChoiceField(choices=[one.value for one in Surface]),
        min_length=1,
    )
    locked_paths = serializers.ListField(
        child=serializers.CharField(max_length=512), required=False, default=list
    )
    # The fix's limit in credits; it covers the engine's model calls and the check runs.
    budget_credits = serializers.IntegerField(min_value=1, max_value=BUDGET_CREDITS_MAX)
    # Left out, the fix gets the run's launch-options defaults.max_minutes.
    max_minutes = serializers.IntegerField(
        min_value=1, max_value=MAX_MINUTES_MAX, required=False
    )
    # Engine model that proposes changes; must be listed in launch-options engine_models.
    proposer_model = serializers.CharField(
        max_length=200,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text=(
            "Preferred engine model for proposing candidate changes, passed to the"
            " engine but not enforced. Must be one of the engine_models returned by"
            " launch-options; leave unset for the platform default."
        ),
    )
    # The models the agent may call; left out, the run's defaults.allowed_models.
    allowed_models = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=ALLOWED_MODELS_MAX,
        required=False,
    )
    # How much slower a candidate's median reply, and how much more its agent's median
    # spend per conversation, may be than the current version's, in percent; left out,
    # the launch's default (see launch_fix_run).
    reply_latency_margin_pct = serializers.IntegerField(
        min_value=0, max_value=MARGIN_PCT_MAX, required=False
    )
    cost_margin_pct = serializers.IntegerField(
        min_value=0, max_value=MARGIN_PCT_MAX, required=False
    )
    # The most the agent may spend per conversation, in US dollars; none by default.
    cost_limit_usd = serializers.FloatField(required=False, allow_null=True)
    # Email the caller once when this Epoch finishes.
    notify_me = serializers.BooleanField(required=False, default=False)

    def validate_proposer_model(self, value):
        if value is None:
            return None
        cleaned = str(value).strip()
        if not cleaned:
            return None
        allowed = [
            m.strip()
            for m in getattr(django_settings, "AGENT_FIX_ENGINE_MODELS", ())
            if isinstance(m, str) and m.strip()
        ]
        if cleaned not in allowed:
            choices = ", ".join(allowed) if allowed else "(none configured)"
            raise serializers.ValidationError(
                f"Proposer model {cleaned!r} is not allowed. Choose one of: {choices}."
            )
        return cleaned

    def validate_cost_limit_usd(self, value):
        if value is not None and not (math.isfinite(value) and value > 0):
            raise serializers.ValidationError("must be a number more than 0")
        return value


class AgentFixListQuerySerializer(serializers.Serializer):
    environment_id = serializers.UUIDField(
        required=False,
        help_text="The environment whose epochs to list; left out, the epochs of every"
        " environment in the workspace.",
    )
    agent_definition_id = serializers.UUIDField(
        required=False,
        help_text="The agent whose epochs to list; left out, the epochs of every"
        " agent in the workspace.",
    )
    search = serializers.CharField(
        required=False,
        max_length=255,
        help_text="Only the epochs whose environment's name or agent's name holds it.",
    )
    # Named as ExtendedPageNumberPagination reads them.
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100)
    state = serializers.CharField(
        required=False,
        help_text="Comma-separated fix states to list, any of: "
        f"{', '.join(AgentFixRun.State.values)}.",
    )

    def validate_state(self, value):
        states = [one.strip() for one in value.split(",")]
        valid = AgentFixRun.State.values
        # An empty item (",," or a trailing comma) names no state; it is refused,
        # never read as "every state".
        unknown = sorted({one or "(empty)" for one in states} - set(valid))
        if unknown:
            raise serializers.ValidationError(
                f"Unknown state: {', '.join(unknown)}. Use any of: {', '.join(valid)}."
            )
        return states


class AgentFixChangedFileSerializer(serializers.Serializer):
    """A file an outside attempt changes, with its lines as `git diff --numstat` counts
    them."""

    path = serializers.CharField()
    added = serializers.IntegerField(min_value=0)
    removed = serializers.IntegerField(min_value=0)


class AgentFixOutsideCandidateSerializer(serializers.Serializer):
    # The coding agent's own words for its change.
    summary = serializers.CharField(allow_blank=True)
    # This attempt's number among the outside attempts on the source run.
    number = serializers.IntegerField(min_value=1, max_value=OUTSIDE_ATTEMPTS_MAX)
    # The files its change touches, counted when it was submitted; none on an attempt
    # sent before they were counted.
    changed_files = AgentFixChangedFileSerializer(many=True, required=False)


class AgentFixVerifyChangeSpecSerializer(serializers.Serializer):
    """A user-selected agent version verified without a coding sandbox."""

    candidate_agent_version_id = serializers.UUIDField()
    candidate_version_number = serializers.IntegerField(
        allow_null=True, required=False, default=None
    )
    summary = serializers.CharField(allow_blank=True, required=False, default="")
    number = serializers.IntegerField(
        min_value=1, max_value=OUTSIDE_ATTEMPTS_MAX, default=1
    )


class AgentFixRecheckSpecSerializer(serializers.Serializer):
    """A stale winning patch re-checked on the environment's current agent version."""

    source_fix_run_id = serializers.UUIDField()
    source_fix_run_number = serializers.IntegerField(
        allow_null=True, required=False, default=None
    )
    source_candidate_id = serializers.UUIDField()
    target_agent_version_id = serializers.UUIDField()
    target_version_number = serializers.IntegerField(
        allow_null=True, required=False, default=None
    )
    reused_baseline_run_id = serializers.UUIDField(
        allow_null=True, required=False, default=None
    )
    rebased_candidate_version_id = serializers.UUIDField(
        allow_null=True, required=False, default=None
    )
    rebased_base_commit = serializers.CharField(
        allow_blank=True, required=False, default=""
    )


class AgentFixRequestSerializer(serializers.Serializer):
    target_scenario_keys = serializers.ListField(child=serializers.CharField())
    # A fix started before protected cases existed has none.
    protected_scenario_keys = serializers.ListField(
        child=serializers.CharField(), default=list
    )
    # The targets the worker never sees; a fix started before the split has none.
    held_back_scenario_keys = serializers.ListField(
        child=serializers.CharField(), default=list
    )
    failing_sub_goals = serializers.ListField(child=serializers.CharField())
    surfaces = serializers.ListField(child=serializers.CharField())
    locked_paths = serializers.ListField(child=serializers.CharField())
    budget_credits = CreditsField(source="budget_usd")
    max_minutes = serializers.IntegerField()
    # True while the fix's first step writes variations of the run's failing cases.
    variations_pending = serializers.BooleanField(default=False)
    # Each variation that became a target, with the failing case it varies.
    variation_parents = serializers.DictField(
        child=serializers.CharField(), default=dict
    )
    # What the fix is held to beyond the scenarios. A fix started before these existed
    # reads as FixRequest reads it: untraced, so its lock and cost limit are not verified.
    proposer_model = serializers.CharField(
        allow_null=True, required=False, default=None
    )
    allowed_models = serializers.ListField(child=serializers.CharField(), default=list)
    reply_latency_margin_pct = serializers.IntegerField(default=MARGIN_PCT_DEFAULT)
    cost_margin_pct = serializers.IntegerField(default=MARGIN_PCT_DEFAULT)
    cost_limit_usd = serializers.FloatField(allow_null=True, default=None)
    observes_models = serializers.BooleanField(default=False)
    meters_agent_cost = serializers.BooleanField(default=False)
    # Only the sandbox's own measuring saw the source run's model calls.
    measured_automatically = serializers.BooleanField(default=False)
    # Set when the epoch verifies a fix a person's own coding agent submitted.
    outside_candidate = AgentFixOutsideCandidateSerializer(
        allow_null=True, default=None
    )
    # Set when the run verifies a user-selected agent version without a sandbox.
    verify_change = AgentFixVerifyChangeSpecSerializer(
        allow_null=True, required=False, default=None
    )
    # Set when the run re-checks a stale winner's patch on a newer agent version.
    recheck = AgentFixRecheckSpecSerializer(
        allow_null=True, required=False, default=None
    )
    # Present when this Epoch continued an earlier out-of-budget Epoch.
    continued_from_budget_credits = CreditsField(
        source="continued_from_budget_usd",
        allow_null=True,
        required=False,
        default=None,
    )
    lineage_budget_credits = CreditsField(
        source="lineage_budget_usd",
        allow_null=True,
        required=False,
        default=None,
    )
    # Optional user-edited diagnosis text carried from an Error Feed issue.
    diagnosis_override = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, default=None
    )


class AgentFixVerdictTierPartSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64)
    status = serializers.ChoiceField(choices=["passed", "failed", "skipped"])
    detail = serializers.CharField(required=False, allow_blank=True, default="")


class AgentFixCeilingNumbersSerializer(serializers.Serializer):
    baseline = serializers.FloatField(allow_null=True, required=False, default=None)
    candidate = serializers.FloatField(allow_null=True, required=False, default=None)
    allowed = serializers.FloatField(allow_null=True, required=False, default=None)
    limit = serializers.FloatField(allow_null=True, required=False, default=None)


class AgentFixVerdictTierSerializer(serializers.Serializer):
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=["passed", "failed", "pending", "skipped"])
    detail = serializers.CharField(required=False, allow_blank=True, default="")
    # The checks inside a tier that holds several, each with its own status; a tier
    # from an older engine has none.
    parts = AgentFixVerdictTierPartSerializer(many=True, required=False, default=list)
    # The ceilings tier's medians and limits; null on every other tier and from an
    # engine that does not send them.
    latency = AgentFixCeilingNumbersSerializer(
        required=False, allow_null=True, default=None
    )
    cost = AgentFixCeilingNumbersSerializer(
        required=False, allow_null=True, default=None
    )


class AgentFixPlanSerializer(serializers.Serializer):
    target = serializers.IntegerField(min_value=0)
    held_back = serializers.IntegerField(min_value=0)
    must_pass = serializers.IntegerField(min_value=0)
    protected = serializers.IntegerField(min_value=0, required=False, default=0)
    max_candidates = serializers.IntegerField(min_value=0)
    repeats = serializers.IntegerField(min_value=0)
    baseline_spread_pts = serializers.IntegerField(min_value=0)


class AgentFixDiagnosisSerializer(serializers.Serializer):
    causes = serializers.ListField(child=serializers.CharField(), default=list)


class AgentFixAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField(required=False, allow_null=True, default=None)
    name = serializers.CharField()
    kind = serializers.CharField()
    version_id = serializers.UUIDField()
    version_number = serializers.IntegerField(allow_null=True)
    ref = serializers.CharField(allow_null=True)


class AgentFixEnvironmentSerializer(serializers.Serializer):
    name = serializers.CharField()
    version = serializers.IntegerField(allow_null=True)
    default_agent_version_id = serializers.UUIDField(allow_null=True)


class AgentFixVerdictSerializer(serializers.Serializer):
    accepted = serializers.BooleanField()
    reason = serializers.CharField()
    target_pass_rate = serializers.ListField(
        child=serializers.FloatField(), allow_null=True, required=False
    )
    held_back_pass_rate = serializers.ListField(
        child=serializers.FloatField(), allow_null=True, required=False
    )
    must_pass_regressions = serializers.ListField(child=serializers.CharField())
    must_pass_within_noise = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    # The verdict's checks in order; a verdict from an older engine has none.
    tiers = AgentFixVerdictTierSerializer(many=True, required=False, default=list)


class AgentFixFlakyProtectedSerializer(serializers.Serializer):
    """A protected case the current version does not pass on every baseline run, so the fix
    could not be held to it."""

    key = serializers.CharField()
    # An unnamed scenario reaches the engine's inventory as "".
    name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, default=None
    )
    sub_goal = serializers.CharField()
    passed = serializers.IntegerField(min_value=0)
    runs = serializers.IntegerField(min_value=1)


class AgentFixStoppedAtBudgetSerializer(serializers.Serializer):
    """Progress recorded when an Epoch stopped at its budget cap."""

    tried = serializers.IntegerField(min_value=0)
    of = serializers.IntegerField(min_value=0)


class AgentFixReportSerializer(serializers.Serializer):
    ending = serializers.CharField(allow_null=True)
    summary = serializers.CharField(allow_blank=True)
    winner_candidate_id = serializers.CharField(allow_null=True)
    # A report from before this field reads as none.
    flaky_protected = AgentFixFlakyProtectedSerializer(
        many=True, required=False, default=list
    )
    stopped_at_budget = AgentFixStoppedAtBudgetSerializer(
        allow_null=True, required=False, default=None
    )


class AgentFixFailureSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    conflicting_files = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class AgentFixLaunchBlockedSerializer(AgentFixFailureSerializer):
    cluster_id = serializers.CharField(
        allow_null=True,
        help_text="For issue_epoch_measuring, the issue whose epoch is starting in the"
        " environment; its page shows it. Null otherwise.",
    )


class AgentFixShipReadinessSerializer(serializers.Serializer):
    """How an epoch's winner would ship, known before launch."""

    path = serializers.ChoiceField(
        choices=[one.value for one in ShipPath],
        help_text="pull_request for a GitHub agent; make_default for an uploaded one.",
    )
    blocked = AgentFixFailureSerializer(
        allow_null=True,
        help_text="Why a pull request couldn't open now, and what to do; the winner's"
        " patch can be downloaded either way.",
    )


class AgentFixCheckRunSerializer(serializers.Serializer):
    """A Run the fix started to check a candidate or the base version. It stays out of
    the environment's run list; its results open by ``run_id`` and ``test_execution_id``,
    the environment's run and this execution of it."""

    # Null once that run or execution is deleted (with_result_links).
    run_id = serializers.UUIDField(source="linked_run_test_id", allow_null=True)
    test_execution_id = serializers.UUIDField(
        source="linked_test_execution_id", allow_null=True
    )
    # The engine's name for the run ("baseline", "c2-target"), for display.
    label = serializers.CharField(source="fix_label")
    state = serializers.CharField()
    cost_credits = serializers.SerializerMethodField()

    @swagger_serializer_method(
        serializer_or_field=serializers.FloatField(allow_null=True)
    )
    def get_cost_credits(self, run: HostedHarnessJob) -> float | None:
        return check_run_cost_credits(run, costs=self.context.get("check_run_costs"))


class AgentFixOverrideSerializer(serializers.Serializer):
    """Shipping a candidate the verdict refused, on the user's reason."""

    # True when only the must-pass check refused it and no protected case regressed.
    allowed = serializers.BooleanField()
    # The must-pass checks it regressed, as "scenario key: check"; empty unless allowed.
    regressions = serializers.ListField(child=serializers.CharField())
    # Who shipped it anyway and why; blank and null until someone does.
    reason = serializers.CharField(allow_blank=True)
    by = HarnessVersionPersonSerializer(allow_null=True)
    at = serializers.DateTimeField(allow_null=True)


def _hidden(context: dict, fix_run: AgentFixRun) -> set[str]:
    """The cases a read that does not name held-back cases leaves out of ``fix_run``: its
    own held-back cases, and what the view's ``also_hidden`` adds for its caller."""
    held = set((fix_run.request or {}).get("held_back_scenario_keys") or [])
    if also_hidden := context.get("also_hidden"):
        held |= set(also_hidden(fix_run))
    return held


class AgentFixCandidateSerializer(serializers.ModelSerializer):
    attempt = serializers.SerializerMethodField()
    display_number = serializers.SerializerMethodField()
    agent_version_id = serializers.UUIDField()
    version_number = serializers.IntegerField(source="agent_version.version_number")
    verdict = AgentFixVerdictSerializer(allow_null=True)
    # Blank until a pull request is opened for it, so not always a URL.
    pull_request_url = serializers.CharField(allow_blank=True)
    check_runs = serializers.SerializerMethodField()
    cost_credits = serializers.SerializerMethodField()
    override = serializers.SerializerMethodField()

    @swagger_serializer_method(serializer_or_field=serializers.IntegerField())
    def get_attempt(self, candidate: AgentFixCandidate) -> int:
        return int(getattr(candidate, "_chain_attempt", candidate.attempt))

    @swagger_serializer_method(serializer_or_field=serializers.IntegerField())
    def get_display_number(self, candidate: AgentFixCandidate) -> int:
        numbers: dict[UUID, int] = self.context.setdefault(
            "_candidate_display_numbers", {}
        )
        if candidate.id in numbers:
            return numbers[candidate.id]
        chain_attempt = getattr(candidate, "_chain_attempt", None)
        if chain_attempt is not None:
            return max(1, int(chain_attempt))
        run_id = getattr(candidate, "fix_run_id", None)
        if run_id is not None:
            seen_runs: set[UUID] = self.context.setdefault(
                "_candidate_display_runs", set()
            )
            if run_id not in seen_runs:
                seen_runs.add(run_id)
                numbers.update(candidate_display_numbers(candidate_siblings(candidate)))
            if candidate.id in numbers:
                return numbers[candidate.id]
        return candidate_display_number(candidate)

    def _candidate_check_runs(
        self, candidate: AgentFixCandidate
    ) -> list[HostedHarnessJob]:
        owner = getattr(candidate, "_chain_fix_run", None) or candidate.fix_run
        runs = getattr(owner, "check_run_list", None) or []
        return [
            run for run in runs if run.agent_version_id == candidate.agent_version_id
        ]

    @swagger_serializer_method(
        serializer_or_field=AgentFixCheckRunSerializer(many=True)
    )
    def get_check_runs(self, candidate: AgentFixCandidate) -> list[dict[str, Any]]:
        return list(
            AgentFixCheckRunSerializer(
                self._candidate_check_runs(candidate), many=True, context=self.context
            ).data
        )

    @swagger_serializer_method(
        serializer_or_field=serializers.FloatField(allow_null=True)
    )
    def get_cost_credits(self, candidate: AgentFixCandidate) -> float | None:
        costs = self.context.get("check_run_costs")
        values = [
            cost
            for run in self._candidate_check_runs(candidate)
            if (cost := check_run_cost_credits(run, costs=costs)) is not None
        ]
        if not values:
            return None
        return round(sum(values), 2)

    @swagger_serializer_method(serializer_or_field=AgentFixOverrideSerializer)
    def get_override(self, candidate: AgentFixCandidate) -> dict:
        regressions = overridable_regressions(candidate)
        return AgentFixOverrideSerializer(
            {
                "allowed": bool(regressions),
                "regressions": regressions,
                "reason": candidate.override_reason,
                "by": candidate.override_by,
                "at": candidate.override_at,
            }
        ).data

    def to_representation(self, candidate: AgentFixCandidate) -> dict:
        data = super().to_representation(candidate)
        # The checks as the pull request reads them; the stored verdict is unchanged.
        if data["verdict"] is not None:
            data["verdict"]["tiers"] = AgentFixVerdictTierSerializer(
                verdict_tiers(candidate), many=True
            ).data
        return data

    class Meta:
        model = AgentFixCandidate
        fields = [
            "id",
            "attempt",
            "display_number",
            "agent_version_id",
            "version_number",
            "summary",
            "outcome",
            "verdict",
            "check_runs",
            "cost_credits",
            "override",
            "pull_request_url",
            "created_at",
        ]


class AgentFixCandidateWordingSerializer(serializers.Serializer):
    """What the epoch page says about a candidate, word for word as its pull request."""

    # Its pass rate and whether a must-pass scenario broke; blank before it has a rate.
    headline = serializers.CharField(allow_blank=True)
    # The must-pass check's result; blank before the check ran.
    must_pass = serializers.CharField(allow_blank=True)
    # The must-pass scenarios it broke, each counted once.
    must_pass_broken = serializers.IntegerField(min_value=0)
    # The files and lines its patch changes; null when they were not counted.
    changes = serializers.CharField(allow_null=True)
    # What a reviewer must know before trusting it.
    caveats = serializers.ListField(child=serializers.CharField())


class AgentFixCandidateDetailSerializer(AgentFixCandidateSerializer):
    """A candidate in one epoch's read, with its words. They read the fix's eval review
    and its scenarios' names, so a list leaves them out."""

    wording = serializers.SerializerMethodField()

    @swagger_serializer_method(serializer_or_field=AgentFixCandidateWordingSerializer)
    def get_wording(self, candidate: AgentFixCandidate) -> dict:
        wording = candidate_wording(
            candidate,
            verdict_tiers(candidate),
            review=self.context.get("eval_review"),
            files=stored_files(candidate),
            names=self.context["fix_names"],
            verdict=self._shown_verdict(candidate),
        )
        return AgentFixCandidateWordingSerializer(wording.model_dump()).data

    def _shown_verdict(self, candidate: AgentFixCandidate) -> dict[str, Any] | None:
        """The verdict its words are made from: the stored one for a read that names the
        held-back cases (AgentFixRunSerializer), else the one hidden_epoch serves."""
        if self.context.get("held_back_visible", False) or not candidate.verdict:
            return None
        return hidden_verdict(
            candidate.verdict, _hidden(self.context, candidate.fix_run)
        )

    class Meta(AgentFixCandidateSerializer.Meta):
        fields = [*AgentFixCandidateSerializer.Meta.fields, "wording"]


class AgentFixEpochIssueSerializer(serializers.Serializer):
    """The Error Feed issue an epoch was run from, as the feed shows it now."""

    job_id = serializers.UUIDField()
    cluster_id = serializers.CharField()
    project_id = serializers.UUIDField()
    # The issue's title, as the Error Feed shows it; an issue may have none yet.
    title = serializers.CharField(allow_null=True)


class AgentFixBaselineRunSerializer(serializers.Serializer):
    """Baseline run identity for an Epoch or change verification."""

    id = serializers.UUIDField()
    run_id = serializers.UUIDField(allow_null=True)
    number = serializers.IntegerField(allow_null=True)
    agent_version_id = serializers.UUIDField(allow_null=True)
    agent_version_label = serializers.CharField(allow_null=True)
    agent_version_number = serializers.IntegerField(allow_null=True)


class AgentFixVariationsProgressSerializer(serializers.Serializer):
    """Live Step 1 progress while an active Epoch writes or checks variations."""

    phase = serializers.ChoiceField(choices=["writing", "checking"])
    target_count = serializers.IntegerField(min_value=0)
    submitted_count = serializers.IntegerField(min_value=0)
    written_count = serializers.IntegerField(min_value=0)
    checked_count = serializers.IntegerField(min_value=0)
    check_total = serializers.IntegerField(min_value=0)
    elapsed_seconds = serializers.IntegerField(min_value=0)


class AgentFixCheckedVersionSerializer(serializers.Serializer):
    """Latest verified candidate's agent version."""

    id = serializers.UUIDField()
    version_number = serializers.IntegerField(allow_null=True)
    label = serializers.CharField(allow_null=True)  # type: ignore[assignment]  # the API field is named label, as Field's own
    ref = serializers.CharField(allow_null=True)


class AgentFixQueueSerializer(serializers.Serializer):
    """Fair-share queue placement for a queued Epoch."""

    position = serializers.IntegerField(min_value=1)
    ahead = serializers.IntegerField(min_value=0)
    reason = serializers.ChoiceField(choices=["org_limit", "platform_capacity"])
    estimated_wait_seconds = serializers.IntegerField(allow_null=True, min_value=0)


class AgentFixRunSerializer(serializers.ModelSerializer):
    """An epoch. A list passes ``issue_links`` (selectors.agent_fix_issue.jobs_of_epochs
    for its page) in the context, so its issues are read once.

    Only a read with ``held_back_visible`` in its context names the held-back cases: the
    view passes it for a person's signed-in session alone, so the Epoch page can mark them.
    Every other read, and any without the flag, gets selectors.agent_fix_outside.hidden_epoch."""

    environment_id = serializers.UUIDField()
    # The run's test execution, as for launch; null once the run is deleted
    # (selectors.agent_fix.fix_runs_for_read).
    source_run_id = serializers.UUIDField(source="source_execution_id", allow_null=True)
    base_agent_version_id = serializers.UUIDField()
    request = AgentFixRequestSerializer()
    report = AgentFixReportSerializer(allow_null=True)
    failure = AgentFixFailureSerializer(allow_null=True)
    # The engine's model calls and the sealed check runs, as billed.
    spent_credits = serializers.SerializerMethodField()
    # What the limit is held against: the spend plus a worst case for each unsealed check run.
    committed_credits = serializers.SerializerMethodField()
    candidates = serializers.SerializerMethodField()
    check_runs = serializers.SerializerMethodField()
    # The fix's place among the environment's fixes, and its run's among its runs.
    number = serializers.IntegerField(allow_null=True)
    source_run_number = serializers.IntegerField(allow_null=True)
    mode = serializers.SerializerMethodField()
    baseline_run = serializers.SerializerMethodField()
    checked_version = serializers.SerializerMethodField()
    step = serializers.SerializerMethodField()
    plan = AgentFixPlanSerializer(allow_null=True)
    diagnosis = AgentFixDiagnosisSerializer(allow_null=True)
    agent = serializers.SerializerMethodField()
    environment = serializers.SerializerMethodField()
    # The failed fix this one starts again, and whether this one may be started again.
    retried_from_id = serializers.UUIDField(allow_null=True)
    retryable = serializers.SerializerMethodField()
    # The previous outside attempt on the same run; null for the first and for an epoch
    # the engine made itself.
    attempt_of_id = serializers.UUIDField(allow_null=True)
    # For an outside attempt, whether it uses one of its run's attempts: its change got a
    # verdict, or it is still being checked. Null for an epoch the engine made itself.
    counted = serializers.SerializerMethodField()
    # Some cases held back, but too few to call the fix verified, whatever its verdict
    # says. With none held back it is proven on the targets only, and this is false.
    limited_validation = serializers.SerializerMethodField()
    held_back_verified_min = serializers.SerializerMethodField()
    # The Error Feed issue it was run from; null for an epoch run from a run, or once
    # its issue is gone.
    issue = serializers.SerializerMethodField()
    # Run from an Error Feed issue, which `issue` alone can't say once the issue is gone.
    from_issue = serializers.SerializerMethodField()
    # Honest time-left estimate while active; null until >=1 check run completes.
    estimated_seconds_remaining = serializers.SerializerMethodField()
    # Queue position, reason, and wait estimate while state is queued; null otherwise.
    queue = serializers.SerializerMethodField()
    # Engine model chosen to propose changes for this Epoch; null for platform default.
    proposer_model = serializers.SerializerMethodField()
    # Whether the requesting user will receive an email when this Epoch finishes.
    notify_me = serializers.SerializerMethodField()
    # Whether Raise budget and continue can start a continuation from this Epoch.
    continuable = serializers.SerializerMethodField()
    # Total spend and authorized cap across this Epoch's lineage (retries/continuations).
    lineage_spent_credits = serializers.SerializerMethodField()
    lineage_budget_credits = serializers.SerializerMethodField()
    # Whether the environment's default agent version moved past this Epoch's base.
    agent_moved_on = serializers.SerializerMethodField()
    current_agent_version = serializers.SerializerMethodField()
    # User disposition orthogonal to state so Reopen restores the original ending.
    closed_as = serializers.SerializerMethodField()
    closed_at = serializers.DateTimeField(allow_null=True)
    closed_by = HarnessVersionPersonSerializer(allow_null=True)
    variations_progress = serializers.SerializerMethodField()

    def _verify_chain_runs(self, fix_run: AgentFixRun) -> list[AgentFixRun]:
        if not is_verify_mode(fix_run):
            return [fix_run]
        preloaded: dict[UUID, list[AgentFixRun]] | None = self.context.get(
            "verify_chains"
        )
        if preloaded is not None and fix_run.id in preloaded:
            return preloaded[fix_run.id]
        cached: dict[UUID, list[AgentFixRun]] = self.context.setdefault(
            "_verify_chains", {}
        )
        if fix_run.id not in cached:
            cached[fix_run.id] = verify_chain(fix_run)
        return cached[fix_run.id]

    def _candidates(self, fix_run: AgentFixRun) -> list[AgentFixCandidate]:
        cached: dict[UUID, list[AgentFixCandidate]] = self.context.setdefault(
            "_candidates_by_run", {}
        )
        if fix_run.id not in cached:
            candidates = aggregated_verify_candidates(
                fix_run, chain=self._verify_chain_runs(fix_run)
            )
            numbers = self.context.setdefault("_candidate_display_numbers", {})
            numbers.update(candidate_display_numbers(candidates))
            cached[fix_run.id] = candidates
        return cached[fix_run.id]

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_proposer_model(self, fix_run: AgentFixRun) -> str | None:
        req = fix_run.request if isinstance(fix_run.request, dict) else {}
        val = req.get("proposer_model")
        return str(val) if isinstance(val, str) and val.strip() else None

    @swagger_serializer_method(serializer_or_field=serializers.FloatField())
    def get_spent_credits(self, fix_run: AgentFixRun) -> float:
        if is_verify_mode(fix_run):
            total = sum(
                (
                    getattr(run, "fix_spent_usd", None)
                    if getattr(run, "fix_spent_usd", None) is not None
                    else run.spent_usd
                )
                or Decimal(0)
                for run in self._verify_chain_runs(fix_run)
            )
            return usd_to_credits(Decimal(total))
        spent = getattr(fix_run, "fix_spent_usd", None)
        return usd_to_credits(
            Decimal(spent if spent is not None else fix_run.spent_usd)
        )

    @swagger_serializer_method(serializer_or_field=serializers.FloatField())
    def get_committed_credits(self, fix_run: AgentFixRun) -> float:
        if is_verify_mode(fix_run):
            total = sum(
                (
                    getattr(run, "committed_usd", None)
                    if getattr(run, "committed_usd", None) is not None
                    else run.spent_usd
                )
                or Decimal(0)
                for run in self._verify_chain_runs(fix_run)
            )
            return usd_to_credits(Decimal(total))
        committed = getattr(fix_run, "committed_usd", None)
        return usd_to_credits(
            Decimal(committed if committed is not None else fix_run.spent_usd)
        )

    @swagger_serializer_method(
        serializer_or_field=AgentFixCandidateSerializer(many=True)
    )
    def get_candidates(self, fix_run: AgentFixRun) -> list[dict[str, Any]]:
        return list(
            AgentFixCandidateSerializer(
                self._candidates(fix_run), many=True, context=self.context
            ).data
        )

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(choices=["epoch", "verify"])
    )
    def get_mode(self, fix_run: AgentFixRun) -> str:
        return "verify" if is_verify_mode(fix_run) else "epoch"

    @swagger_serializer_method(
        serializer_or_field=AgentFixBaselineRunSerializer(allow_null=True)
    )
    def get_baseline_run(self, fix_run: AgentFixRun) -> dict | None:
        view = verify_baseline_view(
            fix_run, source_run_links=self.context.get("source_run_links")
        )
        return AgentFixBaselineRunSerializer(view).data if view is not None else None

    @swagger_serializer_method(
        serializer_or_field=AgentFixCheckedVersionSerializer(allow_null=True)
    )
    def get_checked_version(self, fix_run: AgentFixRun) -> dict | None:
        view = checked_version_view(fix_run, candidates=self._candidates(fix_run))
        return AgentFixCheckedVersionSerializer(view).data if view is not None else None

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_retryable(self, fix_run: AgentFixRun) -> bool:
        if is_verify_change(fix_run):
            return False
        return is_retryable(fix_run)

    @swagger_serializer_method(
        serializer_or_field=serializers.BooleanField(allow_null=True)
    )
    def get_counted(self, fix_run: AgentFixRun) -> bool | None:
        if not is_verify_mode(fix_run):
            return None
        return counts_as_attempt(fix_run)

    @swagger_serializer_method(
        serializer_or_field=AgentFixEpochIssueSerializer(allow_null=True)
    )
    def get_issue(self, fix_run: AgentFixRun) -> dict | None:
        job = self._issue_job(fix_run)
        if job is None:
            return None
        issue = live_issue(job.evidence_import.source_issue)
        if issue is None:
            return None
        return {
            "job_id": job.id,
            "cluster_id": issue.cluster_id,
            "project_id": issue.project_id,
            # A blank title reads as none, as the contract allows.
            "title": issue.title or None,
        }

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_from_issue(self, fix_run: AgentFixRun) -> bool:
        """Run from an Error Feed issue, even once the issue is gone."""
        job = self._issue_job(fix_run)
        if job is None:
            return False
        # Non-issue imports launched via run_import_epoch reuse AgentFixIssueJob
        # with source_issue=None and sample=[]; create_issue_job always stores
        # a non-empty sample so a later SET_NULL on source_issue still reads true.
        return job.evidence_import.source_issue_id is not None or bool(job.sample)

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_estimated_seconds_remaining(self, fix_run: AgentFixRun) -> int | None:
        return estimated_seconds_remaining(fix_run)

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_notify_me(self, fix_run: AgentFixRun) -> bool:
        user_id = self.context.get("user_id")
        if not user_id:
            return False
        return str(user_id) in (fix_run.notify_user_ids or ())

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_continuable(self, fix_run: AgentFixRun) -> bool:
        return is_continuable(fix_run)

    @swagger_serializer_method(serializer_or_field=serializers.FloatField())
    def get_lineage_spent_credits(self, fix_run: AgentFixRun) -> float:
        preloaded: dict[UUID, Decimal] | None = self.context.get("lineage_spent_by_run")
        if preloaded is not None and fix_run.id in preloaded:
            return usd_to_credits(preloaded[fix_run.id])
        return usd_to_credits(lineage_spent_usd(fix_run))

    @swagger_serializer_method(serializer_or_field=serializers.FloatField())
    def get_lineage_budget_credits(self, fix_run: AgentFixRun) -> float:
        return usd_to_credits(lineage_budget_usd(fix_run))

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_agent_moved_on(self, fix_run: AgentFixRun) -> bool:
        return agent_moved_on(fix_run, candidates=self._candidates(fix_run))

    @swagger_serializer_method(
        serializer_or_field=AgentFixCheckedVersionSerializer(allow_null=True)
    )
    def get_current_agent_version(self, fix_run: AgentFixRun) -> dict | None:
        view = current_agent_version_view(fix_run)
        return AgentFixCheckedVersionSerializer(view).data if view is not None else None

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(
            choices=AgentFixRun.ClosedAs.values, allow_null=True
        )
    )
    def get_closed_as(self, fix_run: AgentFixRun) -> str | None:
        return fix_run.closed_as or None

    def _issue_job(self, fix_run: AgentFixRun) -> AgentFixIssueJob | None:
        """The issue job the epoch came from: a list's ``issue_links``, or read once
        for a single epoch."""
        listed: dict[UUID, AgentFixIssueJob] | None = self.context.get("issue_links")
        if listed is not None:
            return listed.get(fix_run.id)
        read: dict[UUID, AgentFixIssueJob | None] = self.context.setdefault(
            "_issue_links", {}
        )
        if fix_run.id not in read:
            read[fix_run.id] = jobs_of_epochs([fix_run]).get(fix_run.id)
        return read[fix_run.id]

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_limited_validation(self, fix_run: AgentFixRun) -> bool:
        return limited_validation(fix_run)

    @swagger_serializer_method(serializer_or_field=serializers.IntegerField())
    def get_held_back_verified_min(self, _fix_run: AgentFixRun) -> int:
        return HELD_BACK_VERIFIED_MIN

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(
            choices=[one.value for one in FixStep], allow_null=True
        )
    )
    def get_step(self, fix_run: AgentFixRun) -> str | None:
        return fix_step(fix_run)

    @swagger_serializer_method(
        serializer_or_field=AgentFixVariationsProgressSerializer(allow_null=True)
    )
    def get_variations_progress(self, fix_run: AgentFixRun) -> dict[str, Any] | None:
        preloaded: dict[UUID, VariationsProgress | None] | None = self.context.get(
            "variations_progress_by_run"
        )
        if preloaded is not None:
            progress = preloaded.get(fix_run.id)
        else:
            cached: dict[UUID, VariationsProgress | None] = self.context.setdefault(
                "_variations_progress_by_run", {}
            )
            if fix_run.id not in cached:
                cached[fix_run.id] = variations_progress(fix_run)
            progress = cached[fix_run.id]
        return (
            AgentFixVariationsProgressSerializer(progress.model_dump()).data
            if progress is not None
            else None
        )

    @swagger_serializer_method(serializer_or_field=AgentFixAgentSerializer)
    def get_agent(self, fix_run: AgentFixRun) -> dict:
        return agent_identity(fix_run.base_agent_version).model_dump(mode="json")

    @swagger_serializer_method(
        serializer_or_field=AgentFixQueueSerializer(allow_null=True)
    )
    def get_queue(self, fix_run: AgentFixRun) -> dict[str, Any] | None:
        if fix_run.state != AgentFixRun.State.QUEUED:
            return None
        positions: dict[UUID, QueuePosition] | None = self.context.get(
            "queue_positions"
        )
        if positions is None:
            positions = queue_positions_for_runs([fix_run])
        pos = positions.get(fix_run.id)
        if pos is None:
            return None
        return {
            "position": pos.position,
            "ahead": pos.ahead,
            "reason": pos.reason,
            "estimated_wait_seconds": pos.estimated_wait_seconds,
        }

    @swagger_serializer_method(serializer_or_field=AgentFixEnvironmentSerializer)
    def get_environment(self, fix_run: AgentFixRun) -> dict:
        environment = fix_run.environment
        version = environment.environment_version
        return {
            "name": environment_name(environment),
            "version": version.version_number if version else None,
            "default_agent_version_id": environment.agent_version_id,
        }

    @swagger_serializer_method(
        serializer_or_field=AgentFixCheckRunSerializer(many=True)
    )
    def get_check_runs(self, fix_run: AgentFixRun) -> list[dict[str, Any]]:
        """The base version's runs; each candidate lists its own."""
        preloaded: dict[UUID, list[HostedHarnessJob]] | None = self.context.get(
            "base_check_runs_by_run"
        )
        runs = (
            preloaded[fix_run.id]
            if preloaded is not None and fix_run.id in preloaded
            else base_check_runs(fix_run)
        )
        return list(
            AgentFixCheckRunSerializer(runs, many=True, context=self.context).data
        )

    def to_representation(self, fix_run: AgentFixRun) -> dict:
        data = super().to_representation(fix_run)
        if self.context.get("held_back_visible", False):
            return data
        return hidden_epoch(data, _hidden(self.context, fix_run))

    class Meta:
        model = AgentFixRun
        fields = [
            "id",
            "number",
            "mode",
            "baseline_run",
            "checked_version",
            "environment_id",
            "environment",
            "source_run_id",
            "source_run_number",
            "base_agent_version_id",
            "agent",
            "state",
            "stage",
            "step",
            "plan",
            "diagnosis",
            "request",
            "proposer_model",
            "spent_credits",
            "committed_credits",
            "report",
            "failure",
            "retried_from_id",
            "retryable",
            "continuable",
            "lineage_spent_credits",
            "lineage_budget_credits",
            "estimated_seconds_remaining",
            "queue",
            "notify_me",
            "agent_moved_on",
            "current_agent_version",
            "closed_as",
            "closed_at",
            "closed_by",
            "attempt_of_id",
            "counted",
            "limited_validation",
            "held_back_verified_min",
            "issue",
            "from_issue",
            "check_runs",
            "variations_progress",
            "candidates",
            "started_at",
            "finished_at",
            "created_at",
        ]


class AgentFixEvalWarningSerializer(serializers.Serializer):
    name = serializers.CharField()
    pass_rate = serializers.FloatField()
    base_pass_rate = serializers.FloatField()
    trials = serializers.IntegerField()
    base_trials = serializers.IntegerField()


class AgentFixRecheckPreviewSerializer(serializers.Serializer):
    """Cost and baseline-reuse preview before starting a stale re-check."""

    reuses_baseline = serializers.BooleanField()
    baseline_run_id = serializers.UUIDField(allow_null=True)
    baseline_run_number = serializers.IntegerField(allow_null=True)
    steps = serializers.IntegerField(min_value=1)
    scenario_count = serializers.IntegerField(min_value=0)
    estimated_credits = serializers.FloatField(min_value=0)
    target_agent_version = AgentFixCheckedVersionSerializer()


class AgentFixRunDetailSerializer(AgentFixRunSerializer):
    """One fix's read. The warnings read every call of its graded check runs, so a list
    leaves them out."""

    eval_warnings = serializers.SerializerMethodField()
    eval_grading = serializers.SerializerMethodField()
    candidates = serializers.SerializerMethodField()
    # The protected scenarios the fix could not be held to, word for word as its pull
    # request says them.
    flaky_protected_text = serializers.SerializerMethodField()
    # Each scenario's stored name by its key, the name the words above use; a scenario
    # with no name is left out, so its key is never shown. Only a read that names the
    # held-back cases (held_back_visible) names them here too.
    scenario_names = serializers.SerializerMethodField()
    recheck_preview = serializers.SerializerMethodField()

    @swagger_serializer_method(
        serializer_or_field=AgentFixCandidateDetailSerializer(many=True)
    )
    def get_candidates(self, fix_run: AgentFixRun) -> list[dict[str, Any]]:
        return list(
            AgentFixCandidateDetailSerializer(
                self._candidates(fix_run), many=True, context=self.context
            ).data
        )

    def to_representation(self, instance: AgentFixRun) -> dict:
        self._review = eval_review(instance)
        # Its candidates' caveats say when the winner's evals did not finish. They name
        # scenarios and checks from one lookup for all candidates.
        self.context["eval_review"] = self._review
        self.context["fix_names"] = FixNames(instance)
        return super().to_representation(instance)

    @swagger_serializer_method(
        serializer_or_field=AgentFixEvalWarningSerializer(many=True)
    )
    def get_eval_warnings(self, fix_run: AgentFixRun) -> list[dict[str, Any]]:
        warnings = [one.model_dump() for one in self._review.warnings]
        return list(AgentFixEvalWarningSerializer(warnings, many=True).data)

    @swagger_serializer_method(
        serializer_or_field=serializers.ListField(child=serializers.CharField())
    )
    def get_flaky_protected_text(self, fix_run: AgentFixRun) -> list[str]:
        report = fix_run.report or {}
        if not self.context.get("held_back_visible", False):
            hidden = _hidden(self.context, fix_run)
            report = {
                **report,
                "flaky_protected": [
                    row
                    for row in report.get("flaky_protected") or []
                    if str(row.get("key")) not in hidden
                ],
            }
        return flaky_protected(report, self.context["fix_names"])

    @swagger_serializer_method(
        serializer_or_field=serializers.DictField(child=serializers.CharField())
    )
    def get_scenario_names(self, fix_run: AgentFixRun) -> dict[str, str]:
        names: FixNames = self.context["fix_names"]
        return names.scenarios

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(
            choices=[one.value for one in EvalGrading]
        )
    )
    def get_eval_grading(self, fix_run: AgentFixRun) -> str:
        return self._review.grading.value

    @swagger_serializer_method(
        serializer_or_field=AgentFixRecheckPreviewSerializer(allow_null=True)
    )
    def get_recheck_preview(self, fix_run: AgentFixRun) -> dict | None:
        if not self.context.get("held_back_visible", False):
            return None
        preview = recheck_preview(fix_run)
        return (
            AgentFixRecheckPreviewSerializer(preview).data
            if preview is not None
            else None
        )

    class Meta(AgentFixRunSerializer.Meta):
        fields = [
            *AgentFixRunSerializer.Meta.fields,
            "eval_warnings",
            "eval_grading",
            "flaky_protected_text",
            "scenario_names",
            "recheck_preview",
        ]


class AgentFixListEnvironmentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    agent_type = serializers.CharField(help_text="``voice`` or ``chat``.")


class AgentFixRunListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = AgentFixRunSerializer(many=True)
    environment_counts = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="For each environment on this page, by id, how many of the listed"
        " epochs it has across every page.",
    )
    environments = AgentFixListEnvironmentSerializer(
        many=True,
        help_text="Every environment in the workspace that has an epoch, newest first,"
        " whatever the page, state or search: what a filter by environment offers.",
    )


class AgentFixShipSerializer(serializers.Serializer):
    # Why a candidate only its must-pass check refused ships anyway; required for one,
    # refused for any other.
    override_reason = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=2000
    )


class AgentFixMakeDefaultSerializer(serializers.Serializer):
    outcome = serializers.CharField()


class AgentFixPullRequestSerializer(serializers.Serializer):
    pull_request_url = serializers.URLField()


class AgentFixNotifySerializer(serializers.Serializer):
    enabled = serializers.BooleanField(required=False, allow_null=True, default=None)


class AgentFixNotifyResponseSerializer(serializers.Serializer):
    notify_me = serializers.BooleanField()


class AgentFixContinueSerializer(serializers.Serializer):
    budget_credits = serializers.IntegerField(
        min_value=1, max_value=BUDGET_CREDITS_MAX, required=False, allow_null=True
    )
    extra_minutes = serializers.IntegerField(
        min_value=1, max_value=MAX_MINUTES_MAX, required=False, allow_null=True
    )
    notify_me = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if attrs.get("budget_credits") is None and attrs.get("extra_minutes") is None:
            raise serializers.ValidationError(
                "Specify budget_credits, extra_minutes, or both."
            )
        return attrs


class AgentFixRecheckRequestSerializer(serializers.Serializer):
    notify_me = serializers.BooleanField(required=False, default=False)


class AgentFixDispositionSerializer(serializers.Serializer):
    closed_as = serializers.ChoiceField(
        choices=AgentFixRun.ClosedAs.choices, allow_null=True
    )


# The engine's calls from its sandbox. The services take the pydantic contract
# (simulate.pydantic_schemas.agent_fix); these serializers are its HTTP shape.


class AgentFixCandidateUploadSerializer(serializers.Serializer):
    attempt = serializers.IntegerField(min_value=1, max_value=32767)
    summary = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=4000
    )
    tree = serializers.FileField()


class AgentFixCandidateCreatedSerializer(serializers.Serializer):
    candidate_id = serializers.UUIDField()
    agent_version_id = serializers.UUIDField()
    preflight_status = serializers.CharField()


class AgentFixCheckRunRequestSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=64)
    agent_version_id = serializers.UUIDField()
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=255), min_length=1
    )
    trials = serializers.IntegerField(min_value=1, max_value=20)
    repeat = serializers.IntegerField(min_value=1, max_value=20, default=1)


class AgentFixCheckRunCreatedSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()


class AgentFixCheckRunCancelRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        allow_null=True,
    )


class AgentFixCheckRunCancelResponseSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=HostedHarnessJob.State.choices)


class AgentFixCandidateUpdateSerializer(serializers.Serializer):
    candidate_id = serializers.UUIDField()
    outcome = serializers.ChoiceField(choices=[one.value for one in CandidateOutcome])
    verdict = AgentFixVerdictSerializer(required=False, allow_null=True)


class AgentFixEngineFailureSerializer(serializers.Serializer):
    owner = serializers.ChoiceField(choices=[one.value for one in FailureOwner])
    code = serializers.CharField(max_length=64)
    message = serializers.CharField(allow_blank=True, max_length=500)


class AgentFixEngineReportSerializer(serializers.Serializer):
    stage = serializers.CharField(max_length=32)
    step = serializers.ChoiceField(
        choices=[one.value for one in FixStep], required=False, allow_null=True
    )
    plan = AgentFixPlanSerializer(required=False, allow_null=True)
    diagnosis = AgentFixDiagnosisSerializer(required=False, allow_null=True)
    candidates = AgentFixCandidateUpdateSerializer(
        many=True, required=False, default=list
    )
    ending = serializers.ChoiceField(
        choices=[one.value for one in Ending], required=False, allow_null=True
    )
    summary = serializers.CharField(required=False, allow_blank=True, default="")
    failure = AgentFixEngineFailureSerializer(required=False, allow_null=True)
    winner_candidate_id = serializers.UUIDField(required=False, allow_null=True)
    flaky_protected = AgentFixFlakyProtectedSerializer(
        many=True, required=False, default=list
    )
    lost_models = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=50,
        required=False,
        default=list,
    )
    last_error = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    stopped_at_budget = AgentFixStoppedAtBudgetSerializer(
        required=False, allow_null=True, default=None
    )
    checkpoint = serializers.JSONField(required=False, allow_null=True, default=None)


class AgentFixEngineStateSerializer(serializers.Serializer):
    state = serializers.CharField()


class AgentFixLaunchOptionsQuerySerializer(serializers.Serializer):
    source_run_id = serializers.UUIDField()


class AgentFixLaunchSourceRunSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.IntegerField(allow_null=True)
    state = serializers.CharField()
    finished_at = serializers.CharField(allow_null=True)


class AgentFixLaunchEnvironmentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    version = serializers.IntegerField(allow_null=True)


class AgentFixLaunchScenarioSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    passed = serializers.BooleanField(allow_null=True)
    failing_sub_goals = serializers.ListField(child=serializers.CharField())
    evidence_import_id = serializers.UUIDField(
        allow_null=True,
        help_text="The evidence import that added this scenario to the suite; null for "
        "any other scenario. A failing one offers Run Epoch from that evidence.",
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.values,
        allow_null=True,
        help_text="Its split in the run's locked version; null off a locked version, or "
        "when it can't be scored. A test-split case is never must-pass, and a failing one is "
        "held back.",
    )


class AgentFixLaunchSuggestedSerializer(serializers.Serializer):
    target_scenario_keys = serializers.ListField(child=serializers.CharField())
    protected_scenario_keys = serializers.ListField(child=serializers.CharField())


class AgentFixLaunchSurfaceSerializer(serializers.Serializer):
    id = serializers.ChoiceField(choices=[one.value for one in Surface])
    label = serializers.CharField()
    allowed = serializers.BooleanField()
    reason = serializers.CharField(allow_null=True)


class AgentFixLaunchDefaultsSerializer(serializers.Serializer):
    surfaces = serializers.ListField(
        child=serializers.ChoiceField(choices=[one.value for one in Surface])
    )
    locked_paths = serializers.ListField(child=serializers.CharField(), default=list)
    budget_credits = serializers.IntegerField()
    max_minutes = serializers.IntegerField()
    # The models the run's spans show the agent called; empty when the agent is not
    # traced, so a fix cannot see its model calls or their cost.
    allowed_models = serializers.ListField(child=serializers.CharField())
    # Whether the run's spans exported the agent's model calls at all.
    agent_cost_metered = serializers.BooleanField()
    # Whether the sandbox could measure none of them, so their cost is unknown.
    agent_calls_unmeasured = serializers.BooleanField()
    reply_latency_margin_pct = serializers.IntegerField()
    cost_margin_pct = serializers.IntegerField()


class AgentFixLaunchLimitsSerializer(serializers.Serializer):
    budget_credits_max = serializers.IntegerField()
    max_minutes_max = serializers.IntegerField()
    # The fewest failing cases a launch takes.
    scenarios_min = serializers.IntegerField()
    # The failing cases a fix needs; with fewer it first writes variations of each.
    cases_min = serializers.IntegerField()
    variations_per_case = serializers.IntegerField()
    # Upper bound per failing case when few cases must clear a larger shortfall.
    variations_per_case_max = serializers.IntegerField(required=False)
    # Fewer failing cases than this can only end with limited validation.
    verified_cases_min = serializers.IntegerField()
    scenarios_max = serializers.IntegerField()


class AgentFixMustPassSummarySerializer(serializers.Serializer):
    """Total must-pass scenarios in the suite and how many passing baseline scenarios
    are re-run with each candidate."""

    total = serializers.IntegerField(min_value=0)
    rerun_with_candidate = serializers.IntegerField(min_value=0)


class AgentFixOrgQuotasSerializer(serializers.Serializer):
    running = serializers.IntegerField(min_value=0)
    max_running = serializers.IntegerField()
    queued = serializers.IntegerField(min_value=0)
    max_queued = serializers.IntegerField()
    monthly_runs_used = serializers.IntegerField(min_value=0)
    monthly_runs_limit = serializers.IntegerField()
    monthly_spend_credits = serializers.FloatField(min_value=0)
    monthly_spend_limit_credits = serializers.IntegerField()
    remaining_spend_credits = serializers.FloatField(allow_null=True)


class AgentFixLaunchOptionsSerializer(serializers.Serializer):
    source_run = AgentFixLaunchSourceRunSerializer()
    environment = AgentFixLaunchEnvironmentSerializer()
    agent = AgentFixAgentSerializer(
        allow_null=True,
        help_text="Null when neither the run nor its environment has an agent version;"
        " blocked then says what to do.",
    )
    scenarios = AgentFixLaunchScenarioSerializer(many=True)
    suggested = AgentFixLaunchSuggestedSerializer()
    surfaces = AgentFixLaunchSurfaceSerializer(many=True)
    defaults = AgentFixLaunchDefaultsSerializer()
    limits = AgentFixLaunchLimitsSerializer()
    # Set when Start must be disabled, with the reason launch would give.
    blocked = AgentFixLaunchBlockedSerializer(allow_null=True)
    # Set when a launch that first writes variations would be refused, with the reason.
    variations_blocked = AgentFixFailureSerializer(allow_null=True)
    held_back_scenario_keys = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        help_text="The suggested targets the Epoch holds back to prove its fix, picked as"
        " launch picks them: on a locked version, the failing ones in its test split;"
        " otherwise empty when too few fail to hold any back, null when the Epoch first"
        " writes variations, since they are picked with the variations.",
    )
    ship = AgentFixShipReadinessSerializer(
        allow_null=True, help_text="Null for an agent Epoch can't change."
    )
    held_back_from = serializers.ChoiceField(
        choices=["locked_version", "sample"],
        help_text="What chooses the held-back cases: the run's locked version's test "
        "split, or a sample of the run's failing cases.",
    )
    locked_version_label = serializers.CharField(
        allow_null=True,
        help_text="The label of the run's locked version; null off a locked version.",
    )
    agent_constraints = AgentEpochConstraintsSerializer(
        allow_null=True,
        required=False,
        default=None,
        help_text="Effective Epoch constraints configured on the agent; null when no"
        " agent version is linked.",
    )
    quotas = AgentFixOrgQuotasSerializer(
        allow_null=True,
        required=False,
        default=None,
        help_text="Organization-wide Epoch concurrency, monthly quota, and spend cap usage.",
    )
    engine_models = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text="Allowed engine (proposer) models that may be selected as proposer_model.",
    )
    must_pass_summary = serializers.SerializerMethodField()
    excluded_without_sub_goal_count = serializers.IntegerField(
        min_value=0,
        required=False,
        help_text="Scenarios in the source run that failed without any failing"
        " sub-goal and so cannot be targeted by an Epoch.",
    )

    @swagger_serializer_method(
        serializer_or_field=AgentFixMustPassSummarySerializer(allow_null=True)
    )
    def get_must_pass_summary(self, _options: Any) -> dict[str, int] | None:
        return self.context.get("must_pass_summary")


# A person's own coding agent: the brief it fixes a run from, its submitted attempt, and
# the attempt's verdict. None of them names a held-back case.


class AgentFixCodingAgentBriefQuerySerializer(serializers.Serializer):
    source_run_id = serializers.UUIDField()


class AgentFixCodingAgentTargetSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    failing_sub_goals = serializers.ListField(child=serializers.CharField())


class AgentFixCodingAgentFailureSerializer(serializers.Serializer):
    """One failed trial of the run on a target, as its coding agent reads it."""

    scenario_key = serializers.CharField()
    trial = serializers.IntegerField()
    sub_goals = serializers.DictField(child=serializers.BooleanField())
    reasons = serializers.DictField(child=serializers.CharField(allow_blank=True))
    transcript = serializers.CharField(allow_blank=True)


class AgentFixOutsideAttemptsSerializer(serializers.Serializer):
    used = serializers.IntegerField()
    max = serializers.IntegerField()


class AgentFixCodingAgentBriefSerializer(serializers.Serializer):
    source_run = AgentFixLaunchSourceRunSerializer()
    environment = AgentFixLaunchEnvironmentSerializer()
    agent = AgentFixAgentSerializer(
        allow_null=True,
        help_text="Null when neither the run nor its environment has an agent version;"
        " the brief is blocked then.",
    )
    base_commit = serializers.CharField(
        allow_blank=True,
        help_text="The commit a GitHub agent's change must start from; blank for an "
        "uploaded agent.",
    )
    files = serializers.ListField(
        child=serializers.CharField(),
        help_text="The agent's files as the run ran them. The submitted tree holds each "
        "one it keeps, changed or not, and may add new files; one left out is deleted.",
    )
    targets = AgentFixCodingAgentTargetSerializer(many=True)
    protected_scenario_keys = serializers.ListField(child=serializers.CharField())
    locked_paths = serializers.ListField(
        child=serializers.CharField(),
        help_text="The paths earlier attempts on the run locked: every later attempt "
        "keeps them, and may lock more.",
    )
    failures = AgentFixCodingAgentFailureSerializer(many=True)
    attempts = AgentFixOutsideAttemptsSerializer()
    # Set when an attempt would be refused now, with the reason submit would give.
    blocked = AgentFixFailureSerializer(allow_null=True)
    instructions = serializers.CharField(
        help_text="The prompt the coding agent follows, in markdown."
    )


class _OutsideAttemptFields(serializers.Serializer):
    """What every outside attempt sends besides its change."""

    # A run is known to the user by its test execution, as for launch.
    source_run_id = serializers.UUIDField()
    summary = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=OUTSIDE_SUMMARY_MAX
    )
    base_commit = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=64,
        help_text="A GitHub agent's change is refused unless this is the brief's "
        "base_commit.",
    )
    # Added to the previous attempt's locked paths: an attempt never unlocks one.
    locked_paths = serializers.ListField(
        child=serializers.CharField(max_length=512), required=False
    )
    budget_credits = serializers.IntegerField(
        min_value=1,
        max_value=BUDGET_CREDITS_MAX,
        required=False,
        help_text=f"The attempt's limit in credits. Left out, the attempt's hold × "
        f"{BUDGET_HEADROOM}, capped at {BUDGET_CREDITS_MAX:,} credits. Its hold is the "
        "most its check runs can hold at once.",
    )


class AgentFixCodingAgentAttemptSerializer(_OutsideAttemptFields):
    tree = serializers.FileField(
        help_text="A `source/`-rooted tar.gz: each file of the brief it keeps, changed "
        "or not, and any new file. A file of the brief left out is deleted."
    )


class AgentFixSentFileSerializer(serializers.Serializer):
    path = serializers.CharField(max_length=1024)
    # The file's whole new text, as UTF-8.
    content = serializers.CharField(allow_blank=True, trim_whitespace=False)


class AgentFixCodingAgentChangesSerializer(_OutsideAttemptFields):
    """An outside attempt sent as its changes on the run's tree: a coding agent that can't
    upload a tree (MCP) sends each new or changed text file in full, and the paths it
    deletes."""

    files = AgentFixSentFileSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Each file the change adds or changes, with its full new text. Send the "
        "exact files you tested. A binary file needs `fagi epoch submit`.",
    )
    deleted_paths = serializers.ListField(
        child=serializers.CharField(max_length=1024),
        required=False,
        default=list,
        help_text="Each file of the brief the change deletes.",
    )


class AgentFixAttemptTierSerializer(serializers.Serializer):
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=["passed", "failed", "pending", "skipped"])
    # Blank on every tier but static and target: the others run on cases the coding
    # agent was not given.
    detail = serializers.CharField(allow_blank=True)


class AgentFixAttemptVerdictSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.IntegerField()
    state = serializers.ChoiceField(choices=AgentFixRun.State.choices)
    step = serializers.ChoiceField(
        choices=[one.value for one in FixStep], allow_null=True
    )
    ending = serializers.ChoiceField(
        choices=[one.value for one in Ending], allow_null=True
    )
    failure = AgentFixFailureSerializer(allow_null=True)
    summary = serializers.CharField(allow_blank=True)
    tiers = AgentFixAttemptTierSerializer(many=True)
    # Whether it uses one of the run's attempts: its change got a verdict, or it is still
    # being checked. One that ended before a verdict may be sent again.
    counted = serializers.BooleanField()
    must_pass_regressions = serializers.ListField(child=serializers.CharField())
    patch_available = serializers.BooleanField()
    # Blank until a pull request is opened for it.
    pull_request_url = serializers.CharField(allow_blank=True)
    # What the attempt changed, file by file: compare with `git diff --numstat` on the
    # tree its coding agent tested.
    changed_files = AgentFixChangedFileSerializer(many=True)


class AgentFixIssueRunSerializer(AgentFixLaunchSerializer):
    """Run Epoch after the review: the drafted scenarios kept, and the launch form's
    settings. The baseline takes the place of the launch form's run and scenarios."""

    REPLACED_BY_BASELINE = (
        "source_run_id",
        "target_scenario_keys",
        "protected_scenario_keys",
    )

    case_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_SOURCES,
        help_text="The import's cases to keep: drafted ones, and repeats of scenarios"
        " the suite already holds.",
    )
    diagnosis_override = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=4000,
    )

    def get_fields(self):
        fields = super().get_fields()
        for name in self.REPLACED_BY_BASELINE:
            del fields[name]
        return fields


class AgentFixIssueDefaultsSerializer(serializers.Serializer):
    surfaces = AgentFixLaunchSurfaceSerializer(many=True)
    locked_paths = serializers.ListField(child=serializers.CharField(), default=list)
    budget_credits = serializers.IntegerField()
    budget_credits_max = serializers.IntegerField()
    max_minutes_max = serializers.IntegerField()
    reply_latency_margin_pct = serializers.IntegerField()
    cost_margin_pct = serializers.IntegerField()
    agent_constraints = AgentEpochConstraintsSerializer(
        allow_null=True, required=False, default=None
    )


class AgentFixVerifyOptionsQuerySerializer(serializers.Serializer):
    environment_id = serializers.UUIDField(required=False)
    source_run_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if not attrs.get("environment_id") and not attrs.get("source_run_id"):
            raise serializers.ValidationError(
                "Provide either environment_id or source_run_id."
            )
        return attrs


class AgentFixVerifyAgentVersionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    version_number = serializers.IntegerField(allow_null=True)
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    ref = serializers.CharField(allow_null=True)
    is_default = serializers.BooleanField()
    created_at = serializers.DateTimeField()


class AgentFixVerifyBaselineRunSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.IntegerField(allow_null=True)
    agent_version_id = serializers.UUIDField(allow_null=True)
    agent_version_label = serializers.CharField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)
    scenario_count = serializers.IntegerField()
    failed_count = serializers.IntegerField()


class AgentFixVerifyCountsSerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    held_back = serializers.IntegerField(min_value=0)
    must_pass = serializers.IntegerField(min_value=0)


class AgentFixVerifyOptionsSerializer(serializers.Serializer):
    environment = AgentFixLaunchEnvironmentSerializer()
    agent_versions = AgentFixVerifyAgentVersionSerializer(many=True)
    baseline_runs = AgentFixVerifyBaselineRunSerializer(many=True)
    selected_run_id = serializers.UUIDField(allow_null=True)
    counts = AgentFixVerifyCountsSerializer(allow_null=True)
    attempts = AgentFixOutsideAttemptsSerializer()
    blocked = AgentFixFailureSerializer(allow_null=True)


class AgentFixVerifyCreateSerializer(serializers.Serializer):
    source_run_id = serializers.UUIDField()
    agent_version_id = serializers.UUIDField()
    summary = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=OUTSIDE_SUMMARY_MAX
    )
    notify_me = serializers.BooleanField(required=False, default=False)
