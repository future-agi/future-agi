"""Authoritative mapping from harness failure codes and domains to plain-English ended reasons."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypedDict

from django.db import models

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.constants.live_view import PROVIDER_RATE_LIMITED_CODE


class FailureDomain(models.TextChoices):
    AGENT = "agent", "Agent"
    SIMULATOR = "simulator", "Simulator"
    ENVIRONMENT = "environment", "Environment"
    CONNECTIVITY = "connectivity", "Connectivity"
    INFRASTRUCTURE = "infrastructure", "Infrastructure"
    GRADING = "grading", "Grading"
    PLATFORM_SYNC = "platform_sync", "Platform sync"
    ARTIFACT = "artifact", "Artifact"


NON_AGENT_FAILURE_DOMAINS: frozenset[str] = frozenset(
    domain for domain in FailureDomain.values if domain != FailureDomain.AGENT
)


class LiveEndedReasonCode(models.TextChoices):
    AGENT_NOT_READY_IN_TIME = "agent_not_ready_in_time", "Agent not ready in time"
    WORLD_UNAVAILABLE = "world_unavailable", "World unavailable"
    DEPENDENCY_NOT_READY_IN_TIME = (
        "dependency_not_ready_in_time",
        "Dependency not ready in time",
    )
    DEPENDS_ON_TIMEOUT = "depends_on_timeout", "Dependency startup timeout"
    SANDBOX_LAUNCH_FAILED = "sandbox_launch_failed", "Sandbox launch failed"
    HOSTED_LAUNCH_FAILED = "hosted_launch_failed", "Hosted launch failed"
    SANDBOX_NOT_READY = "sandbox_not_ready", "Sandbox not ready"
    SANDBOX_DISAPPEARED = "sandbox_disappeared", "Sandbox disappeared"
    SANDBOX_UNREACHABLE = "sandbox_unreachable", "Sandbox unreachable"
    SCHEDULER_UNAVAILABLE = "scheduler_unavailable", "Scheduler unavailable"
    SERVICE_STOPPED = "service_stopped", "Service stopped"
    WORLD_START_FAILED = "world_start_failed", "World start failed"
    WORLD_UNHEALTHY = "world_unhealthy", "World unhealthy"
    READY_NOT_READY = "ready_not_ready", "Scenario setup not ready"
    PROVIDER_RATE_LIMITED = PROVIDER_RATE_LIMITED_CODE, "Provider rate limited"
    EXTERNAL_SERVICE_UNAVAILABLE = (
        "external_service_unavailable",
        "External service unavailable",
    )
    CALL_FAILED = "call_failed", "Call failed"
    VOICE_CALL_NOT_COMPLETED = "voice_call_not_completed", "Voice call not completed"
    CHAT_TARGET_TIMEOUT = "chat_target_timeout", "Chat target timeout"
    CHAT_TARGET_REFUSED = "chat_target_refused", "Chat target refused"
    PROVIDER_CALL_OPEN = "provider_call_open", "Provider call open"
    PROVIDER_UNCHECKED = "provider_unchecked", "Provider unchecked"
    USER_CANCELED = USER_CANCELED, "User canceled"
    TTL_EXCEEDED = "ttl_exceeded", "Time limit exceeded"
    RUN_STOPPED = "run_stopped", "Run stopped"
    SKIPPED = "skipped", "Skipped"
    NOT_STARTED = "not_started", "Not started"
    RESULT_NOT_RECEIVED = "result_not_received", "Result not received"
    TERMINAL_DELIVERY_INCOMPLETE = (
        "terminal_delivery_incomplete",
        "Terminal delivery incomplete",
    )
    EVIDENCE_MISSING = "evidence_missing", "Evidence missing"
    EVIDENCE_UNDELIVERABLE = "evidence_undeliverable", "Evidence undeliverable"
    USAGE_EXHAUSTED = "usage_exhausted", "Usage exhausted"
    USAGE_CHECK_FAILED = "usage_check_failed", "Usage check failed"
    OFFLINE_CONTROL_FAILED = "offline_control_failed", "Offline control failed"
    FREEZE_FAILED = "freeze_failed", "Freeze failed"
    SIMULATOR_STALLED = "simulator_stalled", "Simulator stalled"
    ACTOR_MISSING = "actor_missing", "Actor missing"
    WORKER_LIMITS_NOT_ENFORCED = (
        "worker_limits_not_enforced",
        "Worker limits not enforced",
    )
    GRADING_FAILED = "grading_failed", "Grading failed"
    GRADING_INCOMPLETE = "grading_incomplete", "Grading incomplete"
    AGENT_EXITED_BEFORE_READY = (
        "agent_exited_before_ready",
        "Agent exited before ready",
    )
    TARGET_AGENT_STALLED = "target_agent_stalled", "Target agent stalled"
    DUPLICATE_COMMITS = "duplicate_commits", "Duplicate commits"
    MAX_TURNS_REACHED = "max_turns_reached", "Max turns reached"
    CONVERSATION_TIMEOUT = "conversation_timeout", "Conversation timeout"
    SILENCE_TIMEOUT = "silence_timeout", "Silence timeout"
    AGENT_ERROR = "agent_error", "Agent error"
    UNKNOWN_FAILURE = "unknown_failure", "Unknown failure"


STOP_CANCEL_FAILURE_CODES: frozenset[str] = frozenset(
    {
        LiveEndedReasonCode.USER_CANCELED.value,
        LiveEndedReasonCode.TTL_EXCEEDED.value,
    }
)

ENVIRONMENT_NOT_READY_TEXT = "Didn't start — the environment wasn't ready"

ENDED_REASON_TEXT_BY_CODE: Mapping[str, str] = {
    LiveEndedReasonCode.AGENT_NOT_READY_IN_TIME.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.WORLD_UNAVAILABLE.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.DEPENDENCY_NOT_READY_IN_TIME.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.DEPENDS_ON_TIMEOUT.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.SANDBOX_LAUNCH_FAILED.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.HOSTED_LAUNCH_FAILED.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.SANDBOX_NOT_READY.value: ENVIRONMENT_NOT_READY_TEXT,
    LiveEndedReasonCode.SANDBOX_DISAPPEARED.value: (
        "Interrupted — the sandbox stopped unexpectedly"
    ),
    LiveEndedReasonCode.SANDBOX_UNREACHABLE.value: (
        "Interrupted — lost connection to the sandbox"
    ),
    LiveEndedReasonCode.SCHEDULER_UNAVAILABLE.value: (
        "Didn't start — the scheduler wasn't available"
    ),
    LiveEndedReasonCode.SERVICE_STOPPED.value: (
        "Interrupted — the simulation worker restarted"
    ),
    LiveEndedReasonCode.WORLD_START_FAILED.value: (
        "Didn't start — the simulated environment failed to start"
    ),
    LiveEndedReasonCode.WORLD_UNHEALTHY.value: (
        "Interrupted — the simulated environment became unhealthy"
    ),
    LiveEndedReasonCode.READY_NOT_READY.value: (
        "Didn't start — scenario setup wasn't ready"
    ),
    LiveEndedReasonCode.PROVIDER_RATE_LIMITED.value: (
        "Paused by provider rate limit — not counted against the agent"
    ),
    LiveEndedReasonCode.EXTERNAL_SERVICE_UNAVAILABLE.value: (
        "Interrupted — the external provider wasn't reachable"
    ),
    LiveEndedReasonCode.CALL_FAILED.value: (
        "Interrupted — the call could not be completed"
    ),
    LiveEndedReasonCode.VOICE_CALL_NOT_COMPLETED.value: (
        "Interrupted — the voice call ended before completing"
    ),
    LiveEndedReasonCode.CHAT_TARGET_TIMEOUT.value: (
        "Stopped — the agent didn't reply in time"
    ),
    LiveEndedReasonCode.CHAT_TARGET_REFUSED.value: (
        "Didn't start — the agent refused the connection"
    ),
    LiveEndedReasonCode.PROVIDER_CALL_OPEN.value: (
        "Stop not confirmed — the provider call may still be open"
    ),
    LiveEndedReasonCode.PROVIDER_UNCHECKED.value: (
        "Stop not confirmed — could not verify the provider call ended"
    ),
    LiveEndedReasonCode.USER_CANCELED.value: "Stopped by user",
    LiveEndedReasonCode.TTL_EXCEEDED.value: "Stopped — run reached its time limit",
    LiveEndedReasonCode.RUN_STOPPED.value: "Stopped before this trial finished",
    LiveEndedReasonCode.SKIPPED.value: (
        "Didn't start — the run ended before this trial began"
    ),
    LiveEndedReasonCode.NOT_STARTED.value: (
        "Didn't start — the run ended before this trial began"
    ),
    LiveEndedReasonCode.RESULT_NOT_RECEIVED.value: (
        "Interrupted — the trial ended before its result arrived"
    ),
    LiveEndedReasonCode.TERMINAL_DELIVERY_INCOMPLETE.value: (
        "Interrupted — the run ended before all results were delivered"
    ),
    LiveEndedReasonCode.EVIDENCE_MISSING.value: (
        "Not scored — required trial evidence was missing"
    ),
    LiveEndedReasonCode.EVIDENCE_UNDELIVERABLE.value: (
        "Not scored — trial evidence could not be delivered"
    ),
    LiveEndedReasonCode.USAGE_EXHAUSTED.value: "Stopped — usage limit reached",
    LiveEndedReasonCode.USAGE_CHECK_FAILED.value: (
        "Interrupted — could not verify usage allowance"
    ),
    LiveEndedReasonCode.OFFLINE_CONTROL_FAILED.value: (
        "Interrupted — platform control check failed"
    ),
    LiveEndedReasonCode.FREEZE_FAILED.value: (
        "Interrupted — could not prepare the run environment"
    ),
    LiveEndedReasonCode.SIMULATOR_STALLED.value: (
        "Interrupted — the simulated caller stopped responding"
    ),
    LiveEndedReasonCode.ACTOR_MISSING.value: (
        "Not scored — a required participant wasn't available"
    ),
    LiveEndedReasonCode.WORKER_LIMITS_NOT_ENFORCED.value: (
        "Not scored — participant limits could not be enforced"
    ),
    LiveEndedReasonCode.GRADING_FAILED.value: (
        "Not scored — grading could not complete"
    ),
    LiveEndedReasonCode.GRADING_INCOMPLETE.value: (
        "Not scored — required grading checks did not complete"
    ),
    LiveEndedReasonCode.AGENT_EXITED_BEFORE_READY.value: (
        "Agent exited before it was ready"
    ),
    LiveEndedReasonCode.TARGET_AGENT_STALLED.value: (
        "Agent stopped responding during the trial"
    ),
    LiveEndedReasonCode.DUPLICATE_COMMITS.value: (
        "Agent repeated an action after an earlier write"
    ),
    LiveEndedReasonCode.MAX_TURNS_REACHED.value: "Reached the conversation turn limit",
    LiveEndedReasonCode.CONVERSATION_TIMEOUT.value: (
        "Reached the conversation time limit"
    ),
    LiveEndedReasonCode.SILENCE_TIMEOUT.value: "Ended due to silence timeout",
    LiveEndedReasonCode.AGENT_ERROR.value: "Ended due to an agent error",
}

ENDED_REASON_DEFAULT_DOMAIN_BY_CODE: Mapping[str, str] = {
    LiveEndedReasonCode.AGENT_NOT_READY_IN_TIME.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.WORLD_UNAVAILABLE.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.DEPENDENCY_NOT_READY_IN_TIME.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.DEPENDS_ON_TIMEOUT.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.SANDBOX_LAUNCH_FAILED.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.HOSTED_LAUNCH_FAILED.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.SANDBOX_NOT_READY.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.SANDBOX_DISAPPEARED.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.SANDBOX_UNREACHABLE.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.SCHEDULER_UNAVAILABLE.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.SERVICE_STOPPED.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.WORLD_START_FAILED.value: FailureDomain.ENVIRONMENT.value,
    LiveEndedReasonCode.WORLD_UNHEALTHY.value: FailureDomain.ENVIRONMENT.value,
    LiveEndedReasonCode.READY_NOT_READY.value: FailureDomain.SIMULATOR.value,
    LiveEndedReasonCode.PROVIDER_RATE_LIMITED.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.EXTERNAL_SERVICE_UNAVAILABLE.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.CALL_FAILED.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.VOICE_CALL_NOT_COMPLETED.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.CHAT_TARGET_TIMEOUT.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.CHAT_TARGET_REFUSED.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.PROVIDER_CALL_OPEN.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.PROVIDER_UNCHECKED.value: FailureDomain.CONNECTIVITY.value,
    LiveEndedReasonCode.USER_CANCELED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.TTL_EXCEEDED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.RUN_STOPPED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.SKIPPED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.NOT_STARTED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.RESULT_NOT_RECEIVED.value: FailureDomain.INFRASTRUCTURE.value,
    LiveEndedReasonCode.TERMINAL_DELIVERY_INCOMPLETE.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.EVIDENCE_MISSING.value: FailureDomain.ARTIFACT.value,
    LiveEndedReasonCode.EVIDENCE_UNDELIVERABLE.value: FailureDomain.ARTIFACT.value,
    LiveEndedReasonCode.USAGE_EXHAUSTED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.USAGE_CHECK_FAILED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.OFFLINE_CONTROL_FAILED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.FREEZE_FAILED.value: FailureDomain.PLATFORM_SYNC.value,
    LiveEndedReasonCode.SIMULATOR_STALLED.value: FailureDomain.SIMULATOR.value,
    LiveEndedReasonCode.ACTOR_MISSING.value: FailureDomain.SIMULATOR.value,
    LiveEndedReasonCode.WORKER_LIMITS_NOT_ENFORCED.value: FailureDomain.SIMULATOR.value,
    LiveEndedReasonCode.GRADING_FAILED.value: FailureDomain.GRADING.value,
    LiveEndedReasonCode.GRADING_INCOMPLETE.value: FailureDomain.GRADING.value,
    LiveEndedReasonCode.AGENT_EXITED_BEFORE_READY.value: FailureDomain.AGENT.value,
    LiveEndedReasonCode.TARGET_AGENT_STALLED.value: FailureDomain.AGENT.value,
    LiveEndedReasonCode.DUPLICATE_COMMITS.value: FailureDomain.AGENT.value,
    LiveEndedReasonCode.MAX_TURNS_REACHED.value: FailureDomain.AGENT.value,
    LiveEndedReasonCode.CONVERSATION_TIMEOUT.value: FailureDomain.AGENT.value,
    LiveEndedReasonCode.SILENCE_TIMEOUT.value: FailureDomain.AGENT.value,
    LiveEndedReasonCode.AGENT_ERROR.value: FailureDomain.AGENT.value,
}

ENDED_REASON_TEXT_BY_DOMAIN: Mapping[str, str] = {
    FailureDomain.INFRASTRUCTURE.value: (
        "Interrupted — an infrastructure issue stopped this trial"
    ),
    FailureDomain.CONNECTIVITY.value: (
        "Interrupted — a connectivity issue stopped this trial"
    ),
    FailureDomain.ENVIRONMENT.value: ENVIRONMENT_NOT_READY_TEXT,
    FailureDomain.SIMULATOR.value: "Interrupted — a simulator issue stopped this trial",
    FailureDomain.GRADING.value: "Not scored — grading could not complete",
    FailureDomain.PLATFORM_SYNC.value: (
        "Interrupted — the run stopped before this trial finished"
    ),
    FailureDomain.ARTIFACT.value: "Not scored — trial evidence could not be saved",
    FailureDomain.AGENT.value: "Ended due to an agent error",
}

_VALID_DOMAINS: frozenset[str] = frozenset(FailureDomain.values)
_MAX_CODE_LENGTH = 128


class LiveTrialEndedReason(TypedDict):
    code: str
    domain: str
    text: str


def resolve_live_ended_reason(
    *,
    code: str | None,
    domain: str | None = None,
) -> LiveTrialEndedReason:
    """Map a canonical failure or stop code and domain to plain-English wording."""
    normalized_code = (
        str(code or "").strip().lower()[:_MAX_CODE_LENGTH]
        or LiveEndedReasonCode.UNKNOWN_FAILURE.value
    )
    normalized_domain = str(domain or "").strip().lower()
    if normalized_domain not in _VALID_DOMAINS:
        normalized_domain = ENDED_REASON_DEFAULT_DOMAIN_BY_CODE.get(
            normalized_code, FailureDomain.INFRASTRUCTURE.value
        )
    friendly_text = ENDED_REASON_TEXT_BY_CODE.get(
        normalized_code,
        ENDED_REASON_TEXT_BY_DOMAIN[normalized_domain],
    )
    return {
        "code": normalized_code,
        "domain": normalized_domain,
        "text": friendly_text,
    }


__all__ = [
    "ENDED_REASON_DEFAULT_DOMAIN_BY_CODE",
    "ENDED_REASON_TEXT_BY_CODE",
    "ENDED_REASON_TEXT_BY_DOMAIN",
    "ENVIRONMENT_NOT_READY_TEXT",
    "FailureDomain",
    "LiveEndedReasonCode",
    "LiveTrialEndedReason",
    "NON_AGENT_FAILURE_DOMAINS",
    "STOP_CANCEL_FAILURE_CODES",
    "resolve_live_ended_reason",
]
