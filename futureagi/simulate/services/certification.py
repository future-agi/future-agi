"""Production certification campaign service layer.

Owns everything the Temporal workflow and APIs need from the Django side:
campaign admission/creation, case job-payload construction, evidence
reconciliation, failure classification, and the notification outbox.

Rules carried over from the certification plan:

- A campaign is uniquely identified by (organization, deployment_id,
  suite_digest); re-posting the same deployment+suite returns the existing
  campaign exactly once.
- Each case becomes an ordinary HostedHarnessJob submitted through
  ``admit_hosted_job`` with an exact-once idempotency key.
- Job state alone is never success — ``reconcile_case`` verifies the evidence
  checklist before a case can pass.
- Notifications go through the outbox; delivery failure never changes results.
"""

from __future__ import annotations

import copy

import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone

from simulate.certification.manifest import (
    CertificationManifestError,
    campaign_idempotency_key,
    canonical_digest,
    case_idempotency_key,
    expand_enabled_cases,
    load_suite,
    pending_summary,
    require_admission_ready,
    suite_digest,
    validate_manifest,
)

logger = structlog.get_logger(__name__)

POLL_INTERVAL_SECONDS = 30

# Blocking classes end a case as failed; exploratory evaluation problems only
# alert. Mirrors the plan's failure taxonomy.
BLOCKING_FAILURE_CLASSES = frozenset(
    {
        "configuration",
        "source",
        "authoring",
        "environment",
        "target",
        "transport",
        "evidence",
        "cleanup",
        "stable_behavior",
    }
)

_RECORDING_KINDS = {
    "recording_combined",
    "recording_stereo",
    "recording_customer",
    "recording_assistant",
}
_VOICE_RUN_TESTS = {"l2_audio_room_speak_l2"}

# HostedHarnessJob terminal states (job.State mirrors these strings).
_JOB_TERMINAL = {"completed", "failed", "canceled"}
_JOB_FAILED = {"failed"}

# Attempt.terminal_failure domains -> campaign failure classes.
_TERMINAL_DOMAIN_CLASS = {
    "infrastructure": "environment",
    "target": "target",
    "transport": "transport",
    "authoring": "authoring",
    "source": "source",
    "configuration": "configuration",
}


class CertificationError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def as_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


# ---------------------------------------------------------------------------
# admission / creation
# ---------------------------------------------------------------------------


def validated_suite(suite_key: str) -> dict:
    doc = load_suite(suite_key)
    try:
        from simulate.certification.manifest import REPO_ROOT

        return validate_manifest(doc, repo_root=REPO_ROOT)
    except CertificationManifestError as exc:
        raise CertificationError(exc.code, exc.message, status_code=422) from exc


def _materialized_agent(spec: dict, organization) -> dict:
    from simulate.serializers.harness_job import HarnessAgentSerializer
    from simulate.services.certification_credentials import (
        credential_set_secret_refs,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    executable = spec["interactions"][0]["agent_config"]
    try:
        secret_refs = credential_set_secret_refs(
            organization, spec["agent"]["secret_ref_set"]
        )
    except HostedHarnessError as exc:
        raise CertificationError(
            exc.code, f"case {spec['case_key']}: {exc.message}", status_code=422
        ) from exc
    value = {
        "connector": spec["agent"].get("connector", "auto"),
        **({"mode": executable["mode"]} if executable.get("mode") else {}),
        **(
            {"call_direction": executable["call_direction"]}
            if executable.get("call_direction")
            else {}
        ),
        "config": executable.get("config") or {},
        "secret_refs": secret_refs,
    }
    serializer = HarnessAgentSerializer(data=value)
    if not serializer.is_valid():
        raise CertificationError(
            "case_payload_invalid",
            f"case {spec['case_key']}: invalid agent configuration: {serializer.errors}",
            status_code=422,
        )
    return dict(serializer.validated_data)


def create_campaign(
    organization,
    workspace,
    *,
    deployment_id: str,
    deployment_identity: dict,
    suite_key: str,
    tier: str = "full",
    requested_by: str = "",
):
    """Idempotent campaign admission. Returns (campaign, created)."""
    from simulate.models import CertificationCampaign, CertificationCase
    from simulate.temporal.client import start_certification_workflow

    normalized = validated_suite(suite_key)
    normalized = {
        **normalized,
        "defaults": {**normalized["defaults"], "certification_tier": tier},
        "cases": [
            case for case in normalized["cases"] if tier in case.get("tiers", ["full"])
        ],
    }
    try:
        require_admission_ready(normalized)
    except CertificationManifestError as exc:
        raise CertificationError(exc.code, exc.message, status_code=422) from exc

    digest = suite_digest(normalized)
    idem_key = campaign_idempotency_key(deployment_id, digest)
    case_specs = expand_enabled_cases(normalized, tier=tier)
    current_specs = {spec["case_key"]: spec for spec in case_specs}
    prior_links = {}
    compatibility_count = (
        int(normalized["defaults"].get("compatibility_case_count", 0))
        if tier == "full"
        else 0
    )
    if compatibility_count:
        previous_candidates = (
            CertificationCampaign.no_workspace_objects.filter(
                organization=organization,
                suite_key=suite_key,
                state__in=(
                    CertificationCampaign.State.COMPLETED,
                    CertificationCampaign.State.COMPLETED_WITH_FAILURES,
                ),
            )
            .exclude(deployment_id=deployment_id)
            .order_by("-finished_at", "-created_at")
        )
        previous = next(
            (
                candidate
                for candidate in previous_candidates
                if (candidate.normalized_suite.get("defaults") or {}).get(
                    "certification_tier", "full"
                )
                == tier
            ),
            None,
        )
        if previous is not None:
            prior_cases = (
                CertificationCase.no_workspace_objects.filter(
                    campaign=previous,
                    state=CertificationCase.State.COMPLETED,
                    hosted_harness_job__state="completed",
                )
                .select_related("hosted_harness_job")
                .order_by("sequence")
            )
            for prior in prior_cases:
                if prior.spec.get("reuse_environment"):
                    continue
                current = current_specs.get(prior.case_key)
                if current is None or current["target"] != prior.spec.get("target"):
                    continue
                spec = copy.deepcopy(current)
                spec["case_key"] = f"{prior.case_key}__previous_environment"
                spec["interactions"] = spec["interactions"][:1]
                spec["scenario_count"] = 1
                spec["reuse_environment"] = True
                spec["source_campaign_id"] = str(previous.id)
                case_specs.append(spec)
                prior_links[spec["case_key"]] = prior.hosted_harness_job
                if len(prior_links) == compatibility_count:
                    break
    for spec in case_specs:
        _materialized_agent(spec, organization)

    try:
        with transaction.atomic():
            active = (
                CertificationCampaign.no_workspace_objects.select_for_update()
                .filter(
                    organization=organization,
                    state__in=(
                        CertificationCampaign.State.PENDING,
                        CertificationCampaign.State.RUNNING,
                        CertificationCampaign.State.CANCELING,
                    ),
                )
                .exclude(deployment_id=deployment_id, suite_digest=digest)
                .first()
            )
            if active is not None:
                raise CertificationError(
                    "campaign_active",
                    f"campaign {active.id} is already active for this organization",
                    status_code=409,
                )
            campaign, created = (
                CertificationCampaign.no_workspace_objects.get_or_create(
                    organization=organization,
                    deployment_id=deployment_id,
                    suite_digest=digest,
                    defaults={
                        "workspace": workspace,
                        "suite_key": suite_key,
                        "deployment_identity": deployment_identity,
                        "normalized_suite": normalized,
                        "idempotency_key": idem_key,
                        "cases_total": len(case_specs),
                        "requested_by": requested_by,
                    },
                )
            )
            if created:
                for i, spec in enumerate(case_specs):
                    CertificationCase.no_workspace_objects.create(
                        campaign=campaign,
                        case_key=spec["case_key"],
                        sequence=i,
                        idempotency_key=case_idempotency_key(
                            deployment_id, digest, spec["case_key"]
                        ),
                        spec=spec,
                        hosted_harness_job=prior_links.get(spec["case_key"]),
                    )
                enqueue_notification(
                    campaign,
                    None,
                    "campaign_started",
                    {
                        "suite_key": suite_key,
                        "suite_digest": digest,
                        "deployment_id": deployment_id,
                        "cases_total": len(case_specs),
                        "enabled_cases": [s["case_key"] for s in case_specs],
                        "pending": pending_summary(normalized)["disabled"],
                    },
                )
    except IntegrityError as exc:
        existing = CertificationCampaign.no_workspace_objects.filter(
            organization=organization,
            deployment_id=deployment_id,
            suite_digest=digest,
        ).first()
        if existing is None:
            active = CertificationCampaign.no_workspace_objects.filter(
                organization=organization,
                state__in=(
                    CertificationCampaign.State.PENDING,
                    CertificationCampaign.State.RUNNING,
                    CertificationCampaign.State.CANCELING,
                ),
            ).first()
            if active is None:
                raise
            raise CertificationError(
                "campaign_active",
                f"campaign {active.id} is already active for this organization",
                status_code=409,
            ) from exc
        campaign = existing
        # Concurrent admission of the same deployment and suite returns the
        # first writer's campaign.
        created = False

    if campaign.deployment_identity != deployment_identity:
        raise CertificationError(
            "deployment_identity_conflict",
            "an existing campaign for this release and suite has a different deployment identity",
            status_code=409,
        )
    terminal_states = {
        CertificationCampaign.State.COMPLETED,
        CertificationCampaign.State.COMPLETED_WITH_FAILURES,
        CertificationCampaign.State.CANCELED,
        CertificationCampaign.State.FAILED,
    }
    if campaign.state not in terminal_states:
        try:
            start_certification_workflow(str(campaign.id))
        except Exception as exc:
            raise CertificationError(
                "workflow_unavailable",
                "the certification workflow could not be started; retry this request",
                status_code=503,
            ) from exc
    if created:
        logger.info(
            "certification_campaign_total",
            state="created",
            campaign_id=str(campaign.id),
            suite_key=suite_key,
        )
    return campaign, created


def request_campaign_cancel(campaign) -> None:
    from simulate.models import CertificationCampaign
    from simulate.temporal.client import (
        cancel_certification_workflow,
        start_certification_workflow,
    )

    requested_at = timezone.now()
    updated = CertificationCampaign.no_workspace_objects.filter(
        id=campaign.id,
        state__in=(
            CertificationCampaign.State.PENDING,
            CertificationCampaign.State.RUNNING,
            CertificationCampaign.State.CANCELING,
        ),
    ).update(
        cancel_requested_at=requested_at,
        state=CertificationCampaign.State.CANCELING,
        updated_at=requested_at,
    )
    if not updated:
        campaign.refresh_from_db(fields=["state"])
        raise CertificationError(
            "campaign_already_terminal",
            f"campaign is already {campaign.state}",
            status_code=409,
        )
    try:
        start_certification_workflow(str(campaign.id))
        cancel_certification_workflow(str(campaign.id))
    except Exception as exc:
        raise CertificationError(
            "workflow_unavailable",
            "the certification workflow could not be signaled; retry this request",
            status_code=503,
        ) from exc


# ---------------------------------------------------------------------------
# case job payload
# ---------------------------------------------------------------------------


def build_case_job_payload(case, campaign) -> dict:
    """Materialize a HostedHarnessJob payload from the expanded case spec.

    The payload passes through the same create serializer the public API uses,
    so certification jobs are indistinguishable from hand-submitted ones.
    Certification provenance rides in ``metadata.certification`` (the ALK
    contract requires preserving it end-to-end).
    """
    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    spec = case.spec
    agent = spec["agent"]
    target = spec["target"]
    interactions = spec["interactions"]

    source = agent.get("source") or {}
    if source.get("repository"):
        repo = source["repository"]
        for prefix in ("https://github.com/", "git@github.com:"):
            if repo.startswith(prefix):
                repo = repo[len(prefix) :]
        repo = repo.removesuffix(".git")
        src = {
            "kind": "github",
            "repository": repo,
            "ref": source["commit_sha"],
            "commit_sha": source["commit_sha"],
            "visibility": "public",
        }
        if source.get("path"):
            src["subfolder"] = source["path"]
    else:
        src = {"kind": "remote", "endpoint": target["ref"]}

    defaults = campaign.normalized_suite.get("defaults") or {}
    payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": src,
        "agent": _materialized_agent(spec, campaign.organization),
        "scenario_count": spec.get("scenario_count", len(interactions)),
        "seed": interactions[0].get("seed"),
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": defaults.get("max_duration_seconds", 7200),
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": [],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 5,
            "max_backoff_seconds": 60,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {
            "level": (defaults.get("artifacts") or {}).get("level", "full"),
            "retention_days": 30,
            "allow_bundle_download": True,
            "max_artifact_bytes": 0,
        },
        "metadata": {"certification": case_certification_metadata(case, campaign)},
    }
    serializer = HarnessJobCreateSerializer(data=payload)
    if not serializer.is_valid():
        raise CertificationError(
            "case_payload_invalid",
            f"case {case.case_key}: manifest materialized an invalid job "
            f"payload: {serializer.errors}",
            status_code=422,
        )
    return dict(serializer.validated_data)


def case_certification_metadata(case, campaign) -> dict:
    spec = case.spec
    return {
        "campaign_id": str(campaign.id),
        "case_key": case.case_key,
        "suite_key": campaign.suite_key,
        "suite_digest": campaign.suite_digest,
        "deployment_id": campaign.deployment_id,
        "run_test_id": spec["run_test_id"],
        "production_call_authorization": spec["authorization"],
        "interactions": spec["interactions"],
    }


# ---------------------------------------------------------------------------
# reconciliation — job state alone is never success
# ---------------------------------------------------------------------------


def reconcile_case(case, *, expected_terminal: str = "completed") -> dict:
    """Verify the evidence checklist for a terminal case.

    Returns {ok, checks: {name: {ok, detail}}, missing: [...], failure_class}.
    """
    from simulate.models import (
        HostedHarnessArtifact,
        HostedHarnessCleanupReceipt,
        HostedHarnessEvent,
        HostedHarnessExecution,
        HostedHarnessManifest,
        HostedHarnessReceipt,
        HostedHarnessScenario,
    )

    job = case.run_job or case.hosted_harness_job
    spec = case.spec
    interactions = spec.get("interactions") or []
    expected_executions = int(spec.get("scenario_count") or len(interactions))
    voice = spec.get("run_test_id") in _VOICE_RUN_TESTS

    checks: dict[str, dict] = {}
    if job is None:
        return {
            "ok": False,
            "checks": {"job_submitted": {"ok": False, "detail": "no job linked"}},
            "missing": ["job_submitted"],
            "failure_class": "environment",
        }

    def _record(name, ok, detail=""):
        checks[name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            logger.info(
                "certification_artifact_missing_total",
                kind=name,
                case_key=case.case_key,
            )

    _record("job_terminal", job.state == expected_terminal, f"job state {job.state}")

    attempt = job.attempts.filter(attempt_number=job.current_attempt_number).first()
    snapshot = (case.campaign.deployment_identity or {}).get("alk_snapshot") or {}
    pre_launch_cancel = (
        expected_terminal == "canceled"
        and job.state == "canceled"
        and attempt is None
        and not job.attempts.exists()
    )
    if pre_launch_cancel:
        # Canceled while queued before any attempt or sandbox was created.
        pass
    elif attempt is None:
        _record("current_attempt", False, "no current attempt recorded")
        _record("snapshot_identity", False, "no current attempt recorded")
        if expected_terminal == "completed":
            _record("terminal_event", False, "no current attempt recorded")
            _record("manifest", False, "no current attempt recorded")
    else:
        _record(
            "current_attempt",
            attempt.state == expected_terminal,
            f"attempt {attempt.attempt_number} state {attempt.state}",
        )
        snapshot_ok = bool(snapshot.get("name") and snapshot.get("digest")) and (
            attempt.snapshot_name == snapshot["name"]
            and attempt.snapshot_digest == snapshot["digest"]
        )
        _record(
            "snapshot_identity",
            snapshot_ok,
            f"attempt {attempt.snapshot_name}/{attempt.snapshot_digest}",
        )
        if expected_terminal == "completed":
            _record(
                "terminal_event",
                attempt.terminal_event_received
                and attempt.terminal_stage == expected_terminal,
                f"received={attempt.terminal_event_received} stage={attempt.terminal_stage}",
            )
            terminal_event = (
                HostedHarnessEvent.no_workspace_objects.filter(
                    attempt=attempt,
                    event_type="terminal",
                    accepted=True,
                )
                .order_by("-sequence")
                .first()
            )
            expected_certification = ((job.payload or {}).get("metadata") or {}).get(
                "certification"
            )
            echoed_certification = (
                (terminal_event.payload or {}).get("certification")
                if terminal_event is not None
                else None
            )
            _record(
                "terminal_provenance",
                bool(expected_certification)
                and echoed_certification == expected_certification,
                "terminal certification metadata must match the submitted job",
            )
            _record(
                "manifest", attempt.manifest_acked, f"acked={attempt.manifest_acked}"
            )

    manifest = (
        HostedHarnessManifest.no_workspace_objects.filter(attempt=attempt)
        .order_by("-created_at")
        .first()
        if attempt is not None
        else None
    )
    manifest_entries = (manifest.body or {}).get("entries", []) if manifest else []
    manifest_ids = {
        entry.get("artifact_id", "").removeprefix("sha256:")
        for entry in manifest_entries
    }

    if expected_terminal == "completed":
        from simulate.services.hosted_harness import execution_manifest_for_job

        execution_manifest = execution_manifest_for_job(job)
        _record(
            "execution_manifest",
            not case.run_job_id or len(execution_manifest) == expected_executions,
            f"entries={len(execution_manifest)} expected={expected_executions}",
        )
        evidence_targets = execution_manifest or [
            {"scenario_key": item["scenario_key"]} for item in interactions
        ]
        for index, target in enumerate(evidence_targets):
            interaction = interactions[index] if index < len(interactions) else {}
            scenario_key = target["scenario_key"]
            execution_key = target.get("execution_key")
            prefix = f"scenario:{scenario_key}"
            if execution_key:
                execution = (
                    HostedHarnessExecution.no_workspace_objects.filter(
                        job=job,
                        execution_key=execution_key,
                        source_scenario__scenario_key=scenario_key,
                    )
                    .select_related("source_scenario", "call_execution")
                    .first()
                )
                scenario = execution.source_scenario if execution else None
            else:
                scenario = HostedHarnessScenario.no_workspace_objects.filter(
                    job=job, scenario_key=scenario_key
                ).first()
                execution = (
                    scenario.executions.filter(job=job)
                    .select_related("call_execution")
                    .first()
                    if scenario is not None
                    else None
                )
            _record(f"{prefix}:registration", scenario is not None)
            _record(
                f"{prefix}:execution",
                execution is not None and execution.call_execution_id is not None,
            )
            receipt = (
                HostedHarnessReceipt.no_workspace_objects.filter(
                    job=job,
                    attempt=attempt,
                    scenario=scenario,
                    execution=execution,
                ).first()
                if attempt is not None
                and scenario is not None
                and execution is not None
                else None
            )
            _record(
                f"{prefix}:receipt",
                receipt is not None and receipt.status in {"passed", "failed"},
                f"status={receipt.status if receipt else 'absent'}",
            )
            call = (receipt.body or {}).get("call") if receipt else None
            transcript_id = (
                (call or {}).get("transcript_artifact", "").removeprefix("sha256:")
            )
            artifact_keys = {
                scenario_key,
                execution.execution_key if execution is not None else None,
            }
            transcript = HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256=transcript_id,
                kind="transcript",
                size__gt=0,
                scenario_key__in=artifact_keys,
            ).first()
            _record(
                f"{prefix}:transcript",
                transcript is not None and transcript_id in manifest_ids,
            )
            if voice:
                recording_ids = {
                    item.removeprefix("sha256:")
                    for item in (call or {}).get("recording_artifacts", [])
                }
                recording_count = HostedHarnessArtifact.no_workspace_objects.filter(
                    job=job,
                    sha256__in=recording_ids & manifest_ids,
                    kind__in=_RECORDING_KINDS,
                    size__gt=0,
                    scenario_key__in=artifact_keys,
                ).count()
                _record(f"{prefix}:recording", recording_count > 0)
            if interaction.get("expected_tools"):
                tool_count = HostedHarnessArtifact.no_workspace_objects.filter(
                    job=job,
                    sha256__in=manifest_ids,
                    kind="tool_trace",
                    size__gt=0,
                    scenario_key__in=artifact_keys,
                ).count()
                _record(f"{prefix}:tool_evidence", tool_count > 0)
            if interaction.get("expected_state"):
                result_count = HostedHarnessArtifact.no_workspace_objects.filter(
                    job=job,
                    sha256__in=manifest_ids,
                    kind="result",
                    size__gt=0,
                    scenario_key__in=artifact_keys,
                ).count()
                _record(f"{prefix}:state_evidence", result_count > 0)

    if not pre_launch_cancel:
        cleanup = (
            HostedHarnessCleanupReceipt.no_workspace_objects.filter(
                attempt=attempt
            ).first()
            if attempt is not None
            else None
        )
        _record(
            "cleanup_receipt",
            cleanup is not None and cleanup.verified_absent,
            "verified_absent=%s" % (cleanup.verified_absent if cleanup else "absent"),
        )

    missing = [name for name, c in checks.items() if not c["ok"]]
    ok = not missing
    failure_class = None
    if not ok:
        if "cleanup_receipt" in missing:
            failure_class = "cleanup"
        elif "snapshot_identity" in missing:
            failure_class = "environment"
        elif "job_terminal" in missing:
            failure_class = classify_job_failure(job)
        else:
            failure_class = "evidence"
    return {
        "ok": ok,
        "checks": checks,
        "missing": missing,
        "failure_class": failure_class,
    }


def classify_job_failure(job) -> str:
    """Map a failed job's terminal domain onto the plan's failure classes."""
    attempt = job.attempts.order_by("-attempt_number").first()
    domain = (
        (attempt.terminal_failure or {}).get("domain") if attempt is not None else None
    )
    return _TERMINAL_DOMAIN_CLASS.get(
        domain if isinstance(domain, str) else "", "target"
    )


def _failed_receipt_sub_goals(case) -> list[dict]:
    from simulate.models import HostedHarnessReceipt

    job = case.run_job or case.hosted_harness_job
    if job is None:
        return []
    attempt = job.attempts.filter(attempt_number=job.current_attempt_number).first()
    if attempt is None:
        return []
    failures = []
    for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, attempt=attempt
    ).select_related("scenario"):
        for sub_goal in (receipt.body or {}).get("sub_goals") or []:
            if sub_goal.get("held") is False and sub_goal.get("name"):
                failures.append(
                    {
                        "scenario_key": (
                            receipt.scenario.scenario_key
                            if receipt.scenario_id
                            else None
                        ),
                        "receipt_id": str(receipt.id),
                        "evaluation": sub_goal["name"],
                        "status": "failed",
                    }
                )
    return failures


def detect_stable_behavior_failures(case) -> list[dict]:
    """Return failed sub-goals explicitly frozen as stable assertions."""
    stable = {
        name
        for interaction in (case.spec or {}).get("interactions", [])
        for name in interaction.get("stable_assertions", [])
    }
    return [
        failure
        for failure in _failed_receipt_sub_goals(case)
        if failure["evaluation"] in stable
    ]


def detect_exploratory_failures(case) -> list[dict]:
    """Return failed sub-goals not frozen as stable assertions."""
    stable = {
        name
        for interaction in (case.spec or {}).get("interactions", [])
        for name in interaction.get("stable_assertions", [])
    }
    return [
        {
            "receipt_id": failure["receipt_id"],
            "evaluation": failure["evaluation"],
            "status": failure["status"],
        }
        for failure in _failed_receipt_sub_goals(case)
        if failure["evaluation"] not in stable
    ]


# ---------------------------------------------------------------------------
# notification outbox
# ---------------------------------------------------------------------------


def enqueue_notification(campaign, case, event_kind: str, payload: dict):
    """Insert an outbox row exactly once; returns (notification, created)."""
    from simulate.models import CertificationNotification

    digest = canonical_digest(payload)
    try:
        notification, created = (
            CertificationNotification.no_workspace_objects.get_or_create(
                campaign=campaign,
                case=case,
                event_kind=event_kind,
                payload_digest=digest,
                defaults={"payload": payload},
            )
        )
    except IntegrityError:
        notification = CertificationNotification.no_workspace_objects.get(
            campaign=campaign,
            case=case,
            event_kind=event_kind,
            payload_digest=digest,
        )
        created = False
    return notification, created


def _slack_webhook_url() -> str:
    from django.conf import settings

    return str(
        getattr(settings, "PRODUCTION_CERTIFICATION_SLACK_WEBHOOK", "") or ""
    ).strip()


def _format_notification_text(campaign, case, event_kind, payload) -> str:
    base = f"[certification] {event_kind} campaign={campaign.id}"
    if case is not None:
        base += f" case={case.case_key}"
    extras = []
    for key in ("failure_class", "suite_key", "deployment_id", "state"):
        if payload.get(key):
            extras.append(f"{key}={payload[key]}")
    return " ".join([base, *extras])[:1500]


def deliver_pending_notifications(campaign) -> dict:
    """Attempt delivery of every pending outbox row once.

    Uses the dedicated PRODUCTION_CERTIFICATION_SLACK_WEBHOOK (never the
    critical-error webhook). A delivery failure is recorded on the row and
    reported in the return value — it never changes campaign results.
    """
    from slack_sdk import WebhookClient

    from simulate.models import CertificationNotification

    url = _slack_webhook_url()
    counts = {"delivered": 0, "failed": 0, "skipped": 0}
    pending = CertificationNotification.no_workspace_objects.filter(
        campaign=campaign,
        state__in=(
            CertificationNotification.State.PENDING,
            CertificationNotification.State.FAILED,
        ),
        attempts__lt=3,
    ).select_related("case")
    if not url:
        for row in pending:
            row.state = CertificationNotification.State.FAILED
            row.last_error = "PRODUCTION_CERTIFICATION_SLACK_WEBHOOK unset"
            row.attempts += 1
            row.save(update_fields=["state", "last_error", "attempts", "updated_at"])
            counts["failed"] += 1
        return counts

    client = WebhookClient(url, timeout=10)
    for row in pending:
        try:
            response = client.send(
                text=_format_notification_text(
                    row.campaign, row.case, row.event_kind, row.payload
                )
            )
            if response.status_code == 200:
                row.state = CertificationNotification.State.DELIVERED
                row.delivered_at = timezone.now()
                counts["delivered"] += 1
            else:
                row.state = CertificationNotification.State.FAILED
                row.last_error = f"webhook status {response.status_code}"
                counts["failed"] += 1
        except Exception as exc:  # noqa: BLE001 — delivery must not change results
            row.state = CertificationNotification.State.FAILED
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            row.last_error = f"{type(exc).__name__} status={status_code}"
            counts["failed"] += 1
        row.attempts += 1
        row.save(
            update_fields=[
                "state",
                "delivered_at",
                "last_error",
                "attempts",
                "updated_at",
            ]
        )
    return counts
