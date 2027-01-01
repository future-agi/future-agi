"""Keys and codes the hosted harness's ingestion and the worker record share."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

# When the runner's case-started ping moved a voice call to ONGOING; bounds the internal runner's billed duration.
ALK_ONGOING_AT_KEY = "alk_ongoing_at"
# The duration a result reported when it differs from the one billed: the audit trail for a billing dispute.
ALK_REPORTED_DURATION_KEY = "alk_reported_duration_seconds"
# Where a call keeps what changed in the world during its trial, per participant, and what each actor decided.
TRIAL_STATE_KEY = "harness_trial_state"
# The authored scenario key of the case a call ran, on the call's metadata. A receipt's `scenario_key` names the trial's
# own execution, never the case.
SCENARIO_KEY = "harness_scenario_key"
# The trial notice ALK seals when a separately wired worker reached the world on the shared address.
WORKER_CHANNEL_BYPASSED = "worker_channel_bypassed"
# How the world holds a worker to its limits, and the words the cards show for it.
WORKER_ENFORCEMENT_LABELS = {
    "held_at_world": "Limits enforced: this participant's tools and deadline are checked on every call",
    "not_enforced": "Limits can't be enforced: this participant runs inside the app, so its calls can't be told apart",
    "bypassed": "Limits skipped in this run: its calls went through the main app",
    "unknown": "Not confirmed yet: no run has shown this participant's own calls",
}
# The trial notice ALK seals when a scenario relies on worker limits this environment cannot hold.
WORKER_LIMITS_NOT_ENFORCED = "worker_limits_not_enforced"
# The trial notice ALK seals naming each worker whose deadline did not hold (e.g. it kept running after its cancel).
WORKER_DEADLINE_NOT_ENFORCED = "worker_deadline_not_enforced"
# The trial notice ALK seals when some of a trial's hand-offs could not be recorded.
HAND_OFFS_INCOMPLETE = "hand_offs_incomplete"
# Failure codes of a trial the harness held as the scenario's problem, not the agent's: its checks were never graded,
# so no platform evaluation grades it either.
SCENARIO_FAILURE_CODES = frozenset({"actor_missing", "worker_limits_not_enforced"})
# Trial endings said in the customer copy registry's own words, on the call and wherever a run is read.
REGISTRY_TRIAL_FAILURES = frozenset(
    {"evidence_missing", "target_agent_stalled", "vapi_target_id_unavailable"}
)
# Failures whose code settles the domain, whichever one the harness sealed them with.
FAILURE_DOMAIN_BY_CODE: Mapping[str, str] = {
    "check_broken": "grading",
    "evidence_missing": "artifact",
    "evidence_unmeasured": "artifact",
}
# The cancel reason and failure code of a run the user stopped; a fix ending or an environment delete has its own.
USER_CANCELED = "user_canceled"
DELETE_CANCEL_REASON = "environment_deleted"
# Connectors whose build seals a provider target record for the agent.
PROVIDER_IMPORT_CONNECTORS = frozenset({"retell_chat", "retell", "vapi"})
HARNESS_SUB_GOAL_REASON_MAX_LENGTH = 2000
# Kinds a complete Run needs as evidence; recordings and other media cannot use their protected share.
EVIDENCE_ARTIFACT_KINDS = frozenset(
    {"build", "transcript", "tool_trace", "world_state", "result", "log"}
)


def protected_evidence_bytes(max_artifact_bytes: int) -> int:
    return max(0, max_artifact_bytes) // 10


EGRESS_BLOCKED = "egress_blocked"
_EGRESS_SETTING = "Additional egress domains (security.allowed_egress_domains)"
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_BLOCKED_HOST = re.compile(
    rf"^(?:{_DNS_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{1,58}}[a-z0-9])$"
)
_MAX_BLOCKED_HOSTS = 10


def failure_domain_of(failure: Mapping[str, Any] | None) -> str:
    """The domain a receipt's failure counts under, so one stored before ingest settled it reads like a new one."""
    if not isinstance(failure, Mapping):
        return ""
    code = str(failure.get("code") or "").strip().lower()
    domain = str(failure.get("domain") or "").strip().lower()
    return FAILURE_DOMAIN_BY_CODE.get(code, domain)


def blocked_hosts_from(failure: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(failure, Mapping):
        return []
    details = failure.get("details")
    raw = (
        details.get("blocked_hosts")
        if isinstance(details, Mapping) and "blocked_hosts" in details
        else failure.get("blocked_hosts")
    )
    if not isinstance(raw, (list, tuple)):
        return []
    hosts: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        host = item.strip().lower().rstrip(".")
        if (
            len(host) > 253
            or host.endswith(".localhost")
            or _BLOCKED_HOST.fullmatch(host) is None
            or host in hosts
        ):
            continue
        hosts.append(host)
        if len(hosts) >= _MAX_BLOCKED_HOSTS:
            break
    return hosts


def egress_blocked_message(hosts: Sequence[str] = ()) -> str:
    target = ", ".join(hosts) or "a website"
    sites = "these websites" if len(hosts) > 1 else "this website"
    return (
        f"The environment blocked the request to {target}. "
        "Only approved websites are allowed. "
        f"To allow access, add {sites} to {_EGRESS_SETTING}."
    )


# Draft reasons a validation with the pairing's agent version settles: never proved there, not reached, ended or failed
# on the way, or proved with another agent version. Each caller adds the reasons its own question also covers.
VALIDATION_SETTLES = frozenset(
    {
        "not_validated",
        "validation_incomplete",
        "validation_failed",
        "validation_ended_on_our_side",
        "proved_on_other_agent",
    }
)
