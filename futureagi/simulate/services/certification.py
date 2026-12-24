"""Production certification campaign service layer.

Owns campaign admission/creation, capacity clamping, case ordering, selection,
cancellation, previous-campaign lookup, failure/behavior inspection, and
notification outbox persistence/delivery.

Case payload construction, submission, advancement, and evidence reconciliation
live in ``simulate.services.certification_runners``; Slack alert planning lives
in ``simulate.services.certification_alerts``.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from typing import Any

import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone

from simulate.certification.manifest import (
    MANIFEST_SETTINGS,
    CertificationManifestError,
    campaign_idempotency_key,
    canonical_digest,
    case_idempotency_key,
    expand_enabled_cases,
    expiring_authorizations,
    load_suite,
    pending_summary,
    require_admission_ready,
    suite_digest,
    validate_manifest,
)
from simulate.services.certification_runners import (
    build_case_job_payload,
    classify_job_failure,
    runner_for,
)

logger = structlog.get_logger(__name__)

POLL_INTERVAL_SECONDS = 30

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


class CertificationError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra

    def as_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.extra:
            body.update(self.extra)
        return body


def _campaign_active_error(active: Any, tier: str) -> CertificationError:
    """Build a 409 campaign_active error carrying active campaign timing metadata."""
    if active is None:
        return CertificationError(
            "campaign_active",
            f"a tier {tier!r} campaign is already active for this organization",
            status_code=409,
        )
    return CertificationError(
        "campaign_active",
        f"tier {tier!r} campaign {active.id} is already active for this organization",
        status_code=409,
        extra={
            "active_campaign": {
                "id": str(active.id),
                "tier": active.tier,
                "state": active.state,
                "deployment_id": active.deployment_id,
                "created_at": active.created_at.isoformat(),
                "started_at": (
                    active.started_at.isoformat() if active.started_at else None
                ),
            }
        },
    )


# ---------------------------------------------------------------------------
# selectors & helpers
# ---------------------------------------------------------------------------


def is_org_allowlisted(organization: Any) -> bool:
    """Return True when ``organization`` is listed in ``PRODUCTION_CERTIFICATION_ORG_ALLOWLIST``."""
    from django.conf import settings

    raw = str(
        getattr(settings, "PRODUCTION_CERTIFICATION_ORG_ALLOWLIST", "") or ""
    ).strip()
    if not raw:
        return False
    allowed = {item.strip() for item in raw.split(",") if item.strip()}
    return organization is not None and str(organization.id) in allowed


def compute_release_digest(stable_identity: Mapping[str, Any]) -> str:
    """Compute the lowercase sha256 release digest over an immutable release identity."""
    return hashlib.sha256(
        json.dumps(stable_identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def build_deployment_id(identity: Mapping[str, Any]) -> str:
    """Derive the canonical GKE release deployment_id from a validated deployment_identity."""
    expected = (
        f"gke-release:{identity['release_digest'][:16]}:"
        f"{identity['alk_snapshot']['digest']}"
    )
    if "schedule_period" in identity:
        expected += f":{identity['schedule_period']}"
    return expected


def manifest_settings() -> dict[str, str]:
    """Return the allowlisted backend settings available for suite placeholders."""
    from django.conf import settings

    return {
        name: str(getattr(settings, name, "") or "").strip().rstrip("/")
        for name in MANIFEST_SETTINGS
    }


def validated_suite(suite_key: str) -> dict[str, Any]:
    doc = load_suite(suite_key)
    try:
        return validate_manifest(doc, manifest_settings=manifest_settings())
    except CertificationManifestError as exc:
        raise CertificationError(exc.code, exc.message, status_code=422) from exc


def previous_completed_campaign(
    organization: Any,
    suite_key: str,
    tier: str,
    *,
    exclude_deployment_id: str | None = None,
    exclude_campaign_id: Any = None,
):
    """Return the most recent completed campaign for ``(organization, suite_key, tier)``."""
    from simulate.models import CertificationCampaign

    qs = CertificationCampaign.no_workspace_objects.filter(
        organization=organization,
        suite_key=suite_key,
        tier=tier,
        state__in=(
            CertificationCampaign.State.COMPLETED,
            CertificationCampaign.State.COMPLETED_WITH_FAILURES,
        ),
    )
    if exclude_deployment_id:
        qs = qs.exclude(deployment_id=exclude_deployment_id)
    if exclude_campaign_id is not None:
        qs = qs.exclude(id=exclude_campaign_id)
    return qs.order_by("-finished_at", "-created_at").first()


def _estimated_duration_seconds(spec: dict[str, Any]) -> int:
    """Deterministic duration heuristic for longest-first case scheduling."""
    runner = str(spec.get("runner") or "hosted_job")
    verify = str(spec.get("verify") or "build")
    expect = (spec.get("expect") or {}).get("outcome", "completed")
    if expect == "refused" or verify == "preflight" or runner == "catalog":
        return 60
    if runner == "hosted_agent":
        return 300
    if verify == "simulate":
        sim_cfg = spec.get("simulate") or {}
        req = set(sim_cfg.get("require") or [])
        run_test = sim_cfg.get("run_test_id") or spec.get("run_test_id")
        if "recording" in req or run_test == "l2_audio_room_speak_l2":
            return 3600
        return 2400
    if runner in {"image_world", "design", "customize"}:
        return 1800
    if spec.get("max_duration_seconds"):
        return int(spec["max_duration_seconds"])
    return 1200


def case_certification_metadata(case: Any, campaign: Any) -> dict[str, Any]:
    spec = case.spec
    run_test_id = (spec.get("simulate") or {}).get("run_test_id") or spec.get(
        "run_test_id"
    )
    return {
        "campaign_id": str(campaign.id),
        "case_key": case.case_key,
        "suite_key": campaign.suite_key,
        "suite_digest": campaign.suite_digest,
        "deployment_id": campaign.deployment_id,
        **({"run_test_id": run_test_id} if run_test_id else {}),
        "production_call_authorization": spec["authorization"],
    }


def reconcile_case(
    case: Any, *, expected_terminal: str = "completed"
) -> dict[str, Any]:
    """Delegate reconciliation to the case's registered runner."""
    return runner_for(case.spec).reconcile(case, expected_terminal)


# ---------------------------------------------------------------------------
# admission / creation
# ---------------------------------------------------------------------------


def _select_and_validate_cases(
    normalized: dict[str, Any],
    *,
    tier: str,
    lanes: list[str] | None,
    case_keys: list[str] | None,
) -> dict[str, Any]:
    suite_lanes = set(normalized.get("lanes") or [])
    all_case_keys = {case["case_key"] for case in normalized["cases"]}

    selected_lanes: list[str] = []
    if lanes:
        unknown_lanes = sorted(set(lanes) - suite_lanes)
        if unknown_lanes:
            raise CertificationError(
                "unknown_lane",
                f"unknown lane(s) for suite {normalized['suite_key']}: {', '.join(unknown_lanes)}",
                status_code=422,
            )
        selected_lanes = list(dict.fromkeys(lanes))

    selected_keys: list[str] = []
    if case_keys:
        unknown_keys = sorted(set(case_keys) - all_case_keys)
        if unknown_keys:
            raise CertificationError(
                "unknown_case_key",
                f"unknown case_key(s) for suite {normalized['suite_key']}: {', '.join(unknown_keys)}",
                status_code=422,
            )
        selected_keys = list(dict.fromkeys(case_keys))

    cases = [
        case for case in normalized["cases"] if tier in case.get("tiers", ["full"])
    ]
    if selected_lanes:
        lane_set = set(selected_lanes)
        cases = [case for case in cases if case.get("lane") in lane_set]
    if selected_keys:
        key_set = set(selected_keys)
        cases = [case for case in cases if case["case_key"] in key_set]

    defaults = {**normalized["defaults"], "certification_tier": tier}
    if selected_lanes or selected_keys:
        defaults["selection"] = {
            **({"lanes": selected_lanes} if selected_lanes else {}),
            **({"case_keys": selected_keys} if selected_keys else {}),
        }
    return {**normalized, "defaults": defaults, "cases": cases}


def _resolve_campaign_concurrency(
    organization: Any, defaults: dict[str, Any], tier: str
) -> int:
    from simulate.services.sandbox_limits import (
        OrgSandboxLimitDisabled,
        resolve_org_hosted_job_limit,
    )

    try:
        org_limit = int(resolve_org_hosted_job_limit(organization.id))
    except OrgSandboxLimitDisabled as exc:
        raise CertificationError(
            "certification_capacity_disabled",
            f"hosted harness capacity is disabled for organization {organization.id}",
            status_code=422,
        ) from exc
    mc = defaults.get("max_concurrent")
    if isinstance(mc, dict) and "quick" in mc and "full" in mc:
        quick_c = int(mc["quick"])
        full_c = int(mc["full"])
        if quick_c + full_c > org_limit:
            raise CertificationError(
                "certification_capacity_insufficient",
                f"organization hosted-job limit ({org_limit}) is below combined "
                f"quick ({quick_c}) + full ({full_c}) concurrency",
                status_code=422,
            )
        desired = int(mc.get(tier, 2))
    elif isinstance(mc, dict):
        desired = int(mc.get(tier, 2))
    else:
        desired = 2
    return max(1, min(desired, org_limit))


def create_campaign(
    organization,
    workspace,
    *,
    deployment_id: str,
    deployment_identity: dict,
    suite_key: str,
    tier: str = "full",
    lanes: list[str] | None = None,
    case_keys: list[str] | None = None,
    requested_by: str = "",
    request_key: str = "",
):
    """Idempotent campaign admission with attempt-based re-runs after failure.

    Returns ``(campaign, created)``. Retrying with the same ``request_key``
    (or requesting a release whose latest attempt is active or ``completed``)
    returns the existing campaign. A new ``request_key`` for a release whose
    latest attempt ended ``completed_with_failures``, ``failed``, or ``canceled``
    admits ``attempt + 1``.
    """
    from simulate.models import CertificationCampaign, CertificationCase
    from simulate.temporal.client import start_certification_workflow

    normalized = validated_suite(suite_key)
    normalized = _select_and_validate_cases(
        normalized, tier=tier, lanes=lanes, case_keys=case_keys
    )
    try:
        require_admission_ready(normalized)
    except CertificationManifestError as exc:
        raise CertificationError(exc.code, exc.message, status_code=422) from exc

    max_active_cases = _resolve_campaign_concurrency(
        organization, normalized["defaults"], tier
    )

    digest = suite_digest(normalized)
    case_specs = expand_enabled_cases(normalized, tier=tier)
    current_specs = {spec["case_key"]: spec for spec in case_specs}
    prior_links: dict[str, Any] = {}
    compatibility_count = (
        int(normalized["defaults"].get("compatibility_case_count", 0))
        if tier == "full" and not lanes and not case_keys
        else 0
    )
    if compatibility_count:
        previous = previous_completed_campaign(
            organization,
            suite_key,
            tier,
            exclude_deployment_id=deployment_id,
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
                if current is None or (
                    current.get("runner", "hosted_job") != "hosted_job"
                    or current.get("verify") != "simulate"
                    or current.get("source") != prior.spec.get("source")
                ):
                    continue
                spec = copy.deepcopy(current)
                spec["case_key"] = f"{prior.case_key}__previous_environment"
                spec["scenario_count"] = 1
                spec["reuse_environment"] = True
                spec["source_campaign_id"] = str(previous.id)
                case_specs.append(spec)
                prior_links[spec["case_key"]] = prior.hosted_harness_job
                if len(prior_links) == compatibility_count:
                    break

    # Deterministic longest-first ordering to minimize campaign wall time.
    case_specs.sort(
        key=lambda spec: (
            -_estimated_duration_seconds(spec),
            str(spec.get("lane") or ""),
            str(spec["case_key"]),
        )
    )

    for spec in case_specs:
        runner_for(spec).check_admission(spec, organization)

    rerunnable_states = {
        CertificationCampaign.State.COMPLETED_WITH_FAILURES,
        CertificationCampaign.State.FAILED,
        CertificationCampaign.State.CANCELED,
    }
    try:
        with transaction.atomic():
            prior_by_key = (
                CertificationCampaign.no_workspace_objects.select_for_update()
                .filter(
                    organization=organization,
                    request_idempotency_key=request_key,
                )
                .order_by("-attempt")
                .first()
                if request_key
                else None
            )
            if prior_by_key is not None and (
                prior_by_key.deployment_id != deployment_id
                or prior_by_key.suite_digest != digest
            ):
                raise CertificationError(
                    "idempotency_key_reused",
                    "Idempotency-Key was already used for a different deployment, tier, or selection",
                    status_code=422,
                )
            latest = (
                CertificationCampaign.no_workspace_objects.select_for_update()
                .filter(
                    organization=organization,
                    deployment_id=deployment_id,
                    suite_digest=digest,
                )
                .order_by("-attempt")
                .first()
            )
            if prior_by_key is not None:
                campaign = prior_by_key
                created = False
            elif latest is not None and (
                latest.state not in rerunnable_states or not request_key
            ):
                campaign = latest
                created = False
            else:
                active = (
                    CertificationCampaign.no_workspace_objects.select_for_update()
                    .filter(
                        organization=organization,
                        tier=tier,
                        state__in=(
                            CertificationCampaign.State.PENDING,
                            CertificationCampaign.State.RUNNING,
                            CertificationCampaign.State.CANCELING,
                        ),
                    )
                    .first()
                )
                if active is not None:
                    raise _campaign_active_error(active, tier)
                attempt = (latest.attempt + 1) if latest is not None else 1
                idem_key = campaign_idempotency_key(
                    deployment_id, digest, attempt=attempt
                )
                campaign = CertificationCampaign.no_workspace_objects.create(
                    organization=organization,
                    deployment_id=deployment_id,
                    suite_digest=digest,
                    attempt=attempt,
                    request_idempotency_key=request_key,
                    workspace=workspace,
                    suite_key=suite_key,
                    tier=tier,
                    deployment_identity=deployment_identity,
                    normalized_suite=normalized,
                    idempotency_key=idem_key,
                    max_active_cases=max_active_cases,
                    cases_total=len(case_specs),
                    requested_by=requested_by,
                )
                created = True
                for i, spec in enumerate(case_specs):
                    CertificationCase.no_workspace_objects.create(
                        campaign=campaign,
                        case_key=spec["case_key"],
                        sequence=i,
                        idempotency_key=case_idempotency_key(
                            deployment_id, digest, spec["case_key"], attempt=attempt
                        ),
                        spec=spec,
                        quarantined=bool(spec.get("known_issue")),
                        hosted_harness_job=prior_links.get(spec["case_key"]),
                    )
                enqueue_notification(
                    campaign,
                    None,
                    "campaign_started",
                    {
                        "suite_key": suite_key,
                        "suite_digest": digest,
                        "tier": tier,
                        "attempt": campaign.attempt,
                        "deployment_id": deployment_id,
                        "cases_total": len(case_specs),
                        "enabled_cases": [s["case_key"] for s in case_specs],
                        "selection": normalized["defaults"].get("selection") or {},
                        "pending": pending_summary(normalized)["disabled"],
                    },
                )
    except IntegrityError as exc:
        existing = (
            CertificationCampaign.no_workspace_objects.filter(
                organization=organization,
                deployment_id=deployment_id,
                suite_digest=digest,
            )
            .order_by("-attempt")
            .first()
        )
        if existing is None or (
            existing.state in rerunnable_states
            and request_key
            and existing.request_idempotency_key != request_key
        ):
            active = CertificationCampaign.no_workspace_objects.filter(
                organization=organization,
                tier=tier,
                state__in=(
                    CertificationCampaign.State.PENDING,
                    CertificationCampaign.State.RUNNING,
                    CertificationCampaign.State.CANCELING,
                ),
            ).first()
            if active is None:
                if "uniq_active_cert_campaign_org_tier" in str(exc):
                    raise _campaign_active_error(None, tier) from exc
                raise
            raise _campaign_active_error(active, tier) from exc
        campaign = existing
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
            tier=tier,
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
# behavior evaluation helpers
# ---------------------------------------------------------------------------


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


def _stable_assertion_names(spec: dict[str, Any] | None) -> set[str]:
    spec = spec or {}
    return set((spec.get("simulate") or {}).get("stable_assertions") or [])


def detect_stable_behavior_failures(case) -> list[dict]:
    """Return failed sub-goals explicitly frozen as stable assertions."""
    stable = _stable_assertion_names(case.spec)
    return [
        failure
        for failure in _failed_receipt_sub_goals(case)
        if failure["evaluation"] in stable
    ]


def detect_exploratory_failures(case) -> list[dict]:
    """Return failed sub-goals not frozen as stable assertions."""
    stable = _stable_assertion_names(case.spec)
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
# notification outbox + smart digest delivery
# ---------------------------------------------------------------------------


def enqueue_notification(campaign, case, event_kind: str, payload: dict):
    """Deduplicate and insert an outbox row; returns (notification, created).

    Outbox persistence is deduplicated by payload digest, while HTTP webhook
    delivery is at-least-once (retried up to 3 attempts on transient errors).
    """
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


def _campaign_alert_context(campaign) -> tuple[Any, dict[str, str], Any]:
    from simulate.models import CertificationCase, CertificationNotification
    from simulate.services.certification_alerts import AlertConfig, CampaignStats

    all_cases = list(
        CertificationCase.no_workspace_objects.filter(campaign=campaign).only(
            "case_key", "state", "spec", "quarantined"
        )
    )
    case_outcomes = {
        c.case_key: {
            "state": c.state,
            "lane": (c.spec or {}).get("lane") or "default",
            "quarantined": bool(c.quarantined),
        }
        for c in all_cases
    }
    cases_canceled = sum(
        1 for c in all_cases if c.state == CertificationCase.State.CANCELED
    )
    non_quarantined_failed = sum(
        1
        for c in all_cases
        if c.state == CertificationCase.State.FAILED and not c.quarantined
    )

    delivered = list(
        CertificationNotification.no_workspace_objects.filter(
            campaign=campaign,
            state=CertificationNotification.State.DELIVERED,
        ).only("event_kind", "delivered_at", "payload")
    )
    storm_sent = any(
        (r.payload or {}).get("_delivery_kind") == "storm" for r in delivered
    )
    first_failure_sent = any(
        (r.payload or {}).get("_delivery_kind")
        in ("first_failure", "failure_digest", "storm")
        for r in delivered
    )
    digest_times = [
        r.delivered_at
        for r in delivered
        if r.delivered_at is not None
        and (r.payload or {}).get("_delivery_kind")
        in ("first_failure", "failure_digest", "exploratory_digest")
    ]
    last_digest_at = max(digest_times) if digest_times else None

    stats = CampaignStats(
        campaign_id=str(campaign.id),
        suite_key=campaign.suite_key,
        tier=campaign.tier,
        deployment_id=campaign.deployment_id,
        cases_total=campaign.cases_total,
        cases_completed=campaign.cases_completed,
        cases_failed=non_quarantined_failed,
        cases_canceled=cases_canceled,
        storm_already_sent=storm_sent,
        first_failure_already_sent=first_failure_sent,
        case_outcomes=case_outcomes,
    )

    previous_outcomes: dict[str, str] = {}
    prev = previous_completed_campaign(
        campaign.organization,
        campaign.suite_key,
        campaign.tier,
        exclude_campaign_id=campaign.id,
    )
    if prev is not None:
        previous_outcomes = dict(
            CertificationCase.no_workspace_objects.filter(campaign=prev).values_list(
                "case_key", "state"
            )
        )

    config = AlertConfig.from_suite_defaults(
        (campaign.normalized_suite or {}).get("defaults")
    )
    return (stats, last_digest_at, config), previous_outcomes, delivered


def deliver_pending_notifications(campaign) -> dict[str, int]:
    """Plan and deliver pending outbox rows through ``certification_alerts.plan_delivery``.

    Uses the dedicated ``PRODUCTION_CERTIFICATION_SLACK_WEBHOOK`` (never the
    critical-error webhook). A delivery failure is recorded on the outbox rows
    and never alters campaign results.
    """
    from slack_sdk import WebhookClient

    from simulate.models import CertificationNotification
    from simulate.services.certification_alerts import PendingRow, plan_delivery

    url = _slack_webhook_url()
    counts = {"delivered": 0, "failed": 0, "skipped": 0, "retryable_failed": 0}
    pending = list(
        CertificationNotification.no_workspace_objects.filter(
            campaign=campaign,
            state__in=(
                CertificationNotification.State.PENDING,
                CertificationNotification.State.FAILED,
            ),
            attempts__lt=3,
        )
        .select_related("case")
        .order_by("created_at", "id")
    )
    if not pending:
        return counts

    (stats, last_digest_at, config), previous_outcomes, _ = _campaign_alert_context(
        campaign
    )
    row_by_id = {str(row.id): row for row in pending}
    pending_items = [
        PendingRow(
            row_id=str(row.id),
            event_kind=row.event_kind,
            case_key=row.case.case_key if row.case is not None else None,
            lane=(row.case.spec or {}).get("lane") if row.case is not None else None,
            created_at=row.created_at,
            payload=row.payload or {},
            quarantined=(bool(row.case.quarantined) if row.case is not None else False),
        )
        for row in pending
    ]

    now = timezone.now()
    messages, silent_ack_ids = plan_delivery(
        pending_items,
        stats,
        previous_outcomes,
        last_digest_at,
        now,
        config=config,
    )

    for row_id in silent_ack_ids:
        row = row_by_id[row_id]
        row.state = CertificationNotification.State.DELIVERED
        row.delivered_at = now
        row.payload = {**(row.payload or {}), "_delivery_kind": "suppressed"}
        row.save(update_fields=["state", "delivered_at", "payload", "updated_at"])
        counts["skipped"] += 1

    if not messages:
        return counts

    if not url:
        for msg in messages:
            for row_id in msg.acknowledge_row_ids:
                row = row_by_id[row_id]
                row.state = CertificationNotification.State.FAILED
                row.last_error = "PRODUCTION_CERTIFICATION_SLACK_WEBHOOK unset"
                row.attempts += 1
                row.save(
                    update_fields=["state", "last_error", "attempts", "updated_at"]
                )
                counts["failed"] += 1
        return counts

    client = WebhookClient(url, timeout=10)
    for msg in messages:
        ok = False
        err_msg = ""
        try:
            response = client.send(text=msg.text)
            if response.status_code == 200:
                ok = True
            else:
                err_msg = f"webhook status {response.status_code}"
        except Exception as exc:  # noqa: BLE001 — delivery must not change results
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            err_msg = f"{type(exc).__name__} status={status_code}"

        for row_id in msg.acknowledge_row_ids:
            row = row_by_id[row_id]
            if ok:
                row.state = CertificationNotification.State.DELIVERED
                row.delivered_at = timezone.now()
                row.payload = {**(row.payload or {}), "_delivery_kind": msg.kind}
                counts["delivered"] += 1
            else:
                row.state = CertificationNotification.State.FAILED
                row.last_error = err_msg
                counts["failed"] += 1
            row.attempts += 1
            if not ok and row.attempts < 3:
                counts["retryable_failed"] += 1
            row.save(
                update_fields=[
                    "state",
                    "delivered_at",
                    "payload",
                    "last_error",
                    "attempts",
                    "updated_at",
                ]
            )
    return counts


# ---------------------------------------------------------------------------
# workflow-delegated execution & lifecycle services (§03: activities route only)
# ---------------------------------------------------------------------------

INTERACTIVE_RUNNERS = frozenset({"design", "customize"})


def load_campaign_cases(campaign_id: str) -> dict[str, Any]:
    """Snapshot a campaign's pending and active cases and mark it running (idempotent)."""
    from simulate.models import CertificationCampaign, CertificationCase

    campaign = CertificationCampaign.no_workspace_objects.get(id=campaign_id)
    if campaign.state in (
        CertificationCampaign.State.PENDING,
        CertificationCampaign.State.RUNNING,
    ):
        update = ["state", "updated_at"]
        campaign.state = CertificationCampaign.State.RUNNING
        if campaign.started_at is None:
            campaign.started_at = timezone.now()
            update.append("started_at")
        campaign.save(update_fields=update)
    cases = CertificationCase.no_workspace_objects.filter(
        campaign=campaign,
        state__in=(
            CertificationCase.State.PENDING,
            CertificationCase.State.DISPATCHED,
            CertificationCase.State.RUNNING,
            CertificationCase.State.RECONCILING,
        ),
    ).order_by("sequence")
    default_max_duration = int(
        (campaign.normalized_suite.get("defaults") or {}).get(
            "max_duration_seconds", 7200
        )
    )

    def _descriptor(case) -> dict[str, Any]:
        spec = case.spec or {}
        return {
            "case_id": str(case.id),
            "max_duration_seconds": int(
                spec.get("max_duration_seconds") or default_max_duration
            ),
            "allow_advance": str(spec.get("runner") or "hosted_job")
            in INTERACTIVE_RUNNERS,
        }

    return {
        "pending_cases": [
            _descriptor(case)
            for case in cases
            if case.state == CertificationCase.State.PENDING
        ],
        "active_cases": [
            _descriptor(case)
            for case in cases
            if case.state != CertificationCase.State.PENDING
        ],
        "max_active_cases": campaign.max_active_cases,
        "cancel_requested": campaign.cancel_requested_at is not None,
    }


def submit_case(case_id: str) -> Any:
    """Submit or execute one certification case through its registered runner."""
    from simulate.models import CertificationCase

    case = CertificationCase.no_workspace_objects.select_related(
        "campaign__organization",
        "campaign__workspace",
        "hosted_harness_job",
    ).get(id=case_id)
    return runner_for(case.spec).submit(case, case.campaign)


def advance_case(case_id: str) -> bool:
    """Advance an interactive design or customization case when blocked on user input."""
    from simulate.models import CertificationCase

    case = CertificationCase.no_workspace_objects.select_related(
        "campaign__organization",
        "campaign__workspace",
        "hosted_harness_job",
    ).get(id=case_id)
    return bool(runner_for(case.spec).advance(case, case.campaign))


def poll_case_job(case_id: str) -> dict[str, Any]:
    """Observe the linked HostedHarnessJob's terminal or parked state (read-only)."""
    from simulate.models import CertificationCase, HostedHarnessJob

    case = CertificationCase.no_workspace_objects.select_related(
        "hosted_harness_job", "run_job"
    ).get(id=case_id)
    job = case.run_job or case.hosted_harness_job
    if job is None:
        return {"done": False, "job_state": "missing"}
    job.refresh_from_db(fields=["state"])
    done = job.state in {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
        HostedHarnessJob.State.PARKED,
    }
    return {"done": done, "job_state": str(job.state)}


def reconcile_and_persist_case(
    case_id: str, *, expected_terminal: str = "completed"
) -> dict[str, Any]:
    """Reconcile a case through ``reconcile_case`` and persist the checklist."""
    from simulate.models import CertificationCase

    case = CertificationCase.no_workspace_objects.select_related(
        "campaign", "hosted_harness_job", "run_job"
    ).get(id=case_id)
    result = reconcile_case(case, expected_terminal=expected_terminal)
    case.reconciliation = result
    case.state = CertificationCase.State.RECONCILING
    case.save(update_fields=["reconciliation", "state", "updated_at"])
    return result


def submit_case_run(case_id: str, *, attempt: int, max_attempts: int) -> Any:
    """Create and dispatch the child simulation run for an authored certification case."""
    from simulate.models import CertificationCase, HostedHarnessScenario
    from simulate.services.certification_runners import start_gateway_for_job
    from simulate.services.hosted_harness import (
        HostedHarnessError,
        create_selected_harness_run,
        fail_unscheduled_run,
    )

    with transaction.atomic():
        case = (
            CertificationCase.no_workspace_objects.select_for_update(of=("self",))
            .select_related("campaign", "hosted_harness_job", "run_job")
            .get(id=case_id)
        )
        environment = case.hosted_harness_job
        if environment is None:
            raise HostedHarnessError(
                "environment_missing",
                "certification case has no authored environment",
                status_code=409,
            )
        run = case.run_job
        if run is None:
            scenario_keys = list(
                HostedHarnessScenario.no_workspace_objects.filter(job=environment)
                .order_by("created_at", "id")
                .values_list("scenario_key", flat=True)
            )
            spec = case.spec or {}
            expected = int(
                spec.get("scenario_count")
                or (spec.get("simulate") or {}).get("scenario_count")
                or 1
            )
            reuse_environment = bool(spec.get("reuse_environment"))
            count_matches = (
                len(scenario_keys) >= expected
                if reuse_environment
                else len(scenario_keys) == expected
            )
            if not count_matches:
                raise HostedHarnessError(
                    "scenario_count_mismatch",
                    f"authored {len(scenario_keys)} scenarios; expected {expected}",
                    status_code=409,
                )
            scenario_keys = scenario_keys[:expected]
            seed = spec.get("seed")
            run, _created = create_selected_harness_run(
                environment,
                scenario_keys=scenario_keys,
                trials=1,
                idempotency_key=f"{case.idempotency_key}:run",
                seed=seed,
                extra_metadata={
                    "certification": case_certification_metadata(case, case.campaign)
                },
            )
            case.run_job = run
            case.save(update_fields=["run_job", "updated_at"])

    try:
        start_gateway_for_job(run)
    except Exception as exc:
        if attempt >= max_attempts or isinstance(
            exc, (HostedHarnessError, CertificationError)
        ):
            fail_unscheduled_run(run)
        raise
    return run


def record_case_result(
    case_id: str,
    *,
    outcome: str,
    failure_class: str | None = None,
    failure_detail: dict[str, Any] | None = None,
) -> None:
    """Apply one replay-safe terminal case transition, recount totals, and enqueue alerts."""
    from simulate.models import (
        CertificationCampaign,
        CertificationCase,
        CertificationNotification,
    )

    detail_in = dict(failure_detail or {})
    with transaction.atomic():
        case = (
            CertificationCase.no_workspace_objects.select_for_update()
            .select_related("campaign")
            .get(id=case_id)
        )
        campaign = CertificationCampaign.no_workspace_objects.select_for_update().get(
            id=case.campaign_id
        )
        if case.state in {
            CertificationCase.State.COMPLETED,
            CertificationCase.State.FAILED,
            CertificationCase.State.CANCELED,
        }:
            return
        stable_failures = (
            detect_stable_behavior_failures(case)
            if outcome == CertificationCase.State.COMPLETED
            else []
        )
        exploratory = detect_exploratory_failures(case)
        existing_detail = dict(case.failure_detail or {})
        if outcome == CertificationCase.State.COMPLETED and not stable_failures:
            case.state = CertificationCase.State.COMPLETED
            case.failure_class = None
            case.failure_detail = existing_detail if existing_detail else {}
        elif outcome == CertificationCase.State.CANCELED:
            case.state = CertificationCase.State.CANCELED
            case.failure_class = None
            case.failure_detail = {**existing_detail, **detail_in}
        else:
            case.state = CertificationCase.State.FAILED
            case.failure_class = (
                CertificationCase.FailureClass.STABLE_BEHAVIOR
                if stable_failures
                else failure_class or CertificationCase.FailureClass.EVIDENCE
            )
            case.failure_detail = {
                **existing_detail,
                **detail_in,
                "stable_failures": stable_failures,
            }
        case.finished_at = timezone.now()
        case.save(
            update_fields=[
                "state",
                "failure_class",
                "failure_detail",
                "finished_at",
                "updated_at",
            ]
        )

        campaign.cases_completed = CertificationCase.no_workspace_objects.filter(
            campaign=campaign, state=CertificationCase.State.COMPLETED
        ).count()
        campaign.cases_failed = CertificationCase.no_workspace_objects.filter(
            campaign=campaign,
            state=CertificationCase.State.FAILED,
            quarantined=False,
        ).count()
        campaign.save(update_fields=["cases_completed", "cases_failed", "updated_at"])
        quarantined = bool(case.quarantined)
        if case.state == CertificationCase.State.FAILED and not quarantined:
            code = (
                (case.failure_detail or {}).get("code")
                or ((case.failure_detail or {}).get("refusal") or {}).get("code")
                or ""
            )
            enqueue_notification(
                campaign,
                case,
                CertificationNotification.EventKind.BLOCKING_FAILURE,
                {
                    "failure_class": case.failure_class,
                    "case_key": case.case_key,
                    "lane": (case.spec or {}).get("lane") or "",
                    **({"code": code} if code else {}),
                    "missing": (case.reconciliation or {}).get("missing"),
                    "stable_failures": stable_failures,
                },
            )
        if case.state == CertificationCase.State.COMPLETED and not quarantined:
            for failure in exploratory:
                enqueue_notification(
                    campaign,
                    case,
                    CertificationNotification.EventKind.EXPLORATORY_EVALUATION_FAILURE,
                    {
                        "case_key": case.case_key,
                        "exploratory": True,
                        **failure,
                    },
                )
    logger.info(
        "certification_case_total",
        state=case.state,
        failure_class=case.failure_class or "",
        modality=(case.spec or {}).get("run_test_id", ""),
        case_key=case.case_key,
        campaign_id=str(campaign.id),
    )


def cancel_case_job(case_id: str) -> None:
    """Cancel a running or parked case's hosted job cleanly.

    Calls ``hosted_harness.request_cancellation`` first so PARKED and HELD jobs
    (whose gateway workflow has already exited) are settled to CANCELED and their
    open input requests are closed, then signals the gateway workflow only when
    the job is still non-terminal.
    """
    from simulate.models import CertificationCase, HostedHarnessJob
    from simulate.services import hosted_harness
    from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

    case = CertificationCase.no_workspace_objects.select_related(
        "hosted_harness_job", "run_job"
    ).get(id=case_id)
    job = case.run_job or case.hosted_harness_job
    if job is None:
        return
    terminal = {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
    job.refresh_from_db()
    if job.state in terminal:
        return
    updated = hosted_harness.request_cancellation(job, "user_canceled")
    if updated.state not in terminal:
        cancel_hosted_harness_gateway_workflow(str(updated.id))


def deliver_campaign_notifications(campaign_id: str) -> dict[str, int]:
    """Load campaign by id and deliver its pending notification outbox rows."""
    from simulate.models import CertificationCampaign

    campaign = CertificationCampaign.no_workspace_objects.get(id=campaign_id)
    return deliver_pending_notifications(campaign)


def finalize_campaign(campaign_id: str) -> dict[str, Any]:
    """Set terminal campaign state, summary result, spend, and final notification."""
    from simulate.models import (
        CertificationCampaign,
        CertificationCase,
        HostedHarnessJob,
    )

    with transaction.atomic():
        campaign = CertificationCampaign.no_workspace_objects.select_for_update().get(
            id=campaign_id
        )
        cases = CertificationCase.no_workspace_objects.select_for_update().filter(
            campaign=campaign
        )
        terminal = {
            CertificationCase.State.COMPLETED,
            CertificationCase.State.FAILED,
            CertificationCase.State.CANCELED,
        }
        incomplete = [
            {"id": str(row["id"]), "state": row["state"]}
            for row in cases.exclude(state__in=terminal).values("id", "state")
        ]
        if incomplete:
            now = timezone.now()
            for case in cases.exclude(state__in=terminal):
                previous_state = case.state
                case.state = CertificationCase.State.FAILED
                case.failure_class = CertificationCase.FailureClass.ENVIRONMENT
                case.failure_detail = {
                    "reason": "orchestration_incomplete_at_finalize",
                    "previous_state": previous_state,
                }
                case.finished_at = now
                case.save(
                    update_fields=[
                        "state",
                        "failure_class",
                        "failure_detail",
                        "finished_at",
                        "updated_at",
                    ]
                )
        cases_completed = CertificationCase.no_workspace_objects.filter(
            campaign=campaign, state=CertificationCase.State.COMPLETED
        ).count()
        blocking_failed = CertificationCase.no_workspace_objects.filter(
            campaign=campaign,
            state=CertificationCase.State.FAILED,
            quarantined=False,
        ).count()
        quarantined_failed = CertificationCase.no_workspace_objects.filter(
            campaign=campaign,
            state=CertificationCase.State.FAILED,
            quarantined=True,
        ).count()
        cases_canceled = CertificationCase.no_workspace_objects.filter(
            campaign=campaign, state=CertificationCase.State.CANCELED
        ).count()
        if incomplete:
            state = CertificationCampaign.State.FAILED
        elif blocking_failed > 0:
            state = CertificationCampaign.State.COMPLETED_WITH_FAILURES
        elif campaign.cancel_requested_at or cases_canceled > 0:
            state = CertificationCampaign.State.CANCELED
        else:
            state = CertificationCampaign.State.COMPLETED
        campaign.state = state
        campaign.finished_at = timezone.now()
        job_ids = set()
        for case in cases:
            if case.hosted_harness_job_id and not (case.spec or {}).get(
                "reuse_environment"
            ):
                job_ids.add(case.hosted_harness_job_id)
            if case.run_job_id:
                job_ids.add(case.run_job_id)
        spend_total = 0.0
        unpriced_turns = 0
        for payload in HostedHarnessJob.no_workspace_objects.filter(
            id__in=job_ids
        ).values_list("payload", flat=True):
            spend = ((payload or {}).get("metadata") or {}).get("harness_spend") or {}
            spend_total += float(spend.get("total_usd") or 0.0)
            unpriced_turns += int(spend.get("unpriced_turns") or 0)
        tier = campaign.tier or (campaign.normalized_suite.get("defaults") or {}).get(
            "certification_tier", "full"
        )
        expected_durations = (campaign.normalized_suite.get("defaults") or {}).get(
            "expected_duration_seconds", {}
        )
        duration_seconds = (
            int((campaign.finished_at - campaign.started_at).total_seconds())
            if campaign.started_at
            else None
        )
        cost_usd = round(spend_total, 6)
        campaign.result = {
            "cases_total": campaign.cases_total,
            "cases_completed": cases_completed,
            "cases_failed": blocking_failed,
            "cases_quarantined_failed": quarantined_failed,
            "cases_canceled": cases_canceled,
            "failure_classes": list(
                CertificationCase.no_workspace_objects.filter(
                    campaign=campaign,
                    quarantined=False,
                    failure_class__isnull=False,
                )
                .exclude(failure_class="")
                .values_list("failure_class", flat=True)
                .distinct()
            ),
            "report_url": f"/simulate/api/certification-campaigns/{campaign.id}/",
            "tier": tier,
            "expected_duration_seconds": expected_durations.get(tier),
            "duration_seconds": duration_seconds,
            "cost_usd": cost_usd,
            "unpriced_turns": unpriced_turns,
        }
        campaign.cases_completed = cases_completed
        campaign.cases_failed = blocking_failed
        campaign.failure_detail = {"incomplete_cases": incomplete} if incomplete else {}
        campaign.save(
            update_fields=[
                "state",
                "finished_at",
                "result",
                "cases_completed",
                "cases_failed",
                "failure_detail",
                "updated_at",
            ]
        )
        authorization_expiring = expiring_authorizations(
            campaign.normalized_suite or {}, now=campaign.finished_at
        )
        enqueue_notification(
            campaign,
            None,
            "campaign_completed",
            {
                "state": state,
                "cases_total": campaign.cases_total,
                "cases_failed": blocking_failed,
                "cases_quarantined_failed": quarantined_failed,
                "report_url": campaign.result["report_url"],
                "duration_seconds": duration_seconds,
                "harness_cost_usd": cost_usd,
                "unpriced_turns": unpriced_turns,
                **(
                    {"authorization_expiring": authorization_expiring}
                    if authorization_expiring
                    else {}
                ),
            },
        )
    logger.info(
        "certification_campaign_total",
        state=state,
        campaign_id=str(campaign.id),
    )
    return {
        "state": state,
        "cases_completed": cases_completed,
        "cases_failed": blocking_failed,
    }


__all__ = [
    "BLOCKING_FAILURE_CLASSES",
    "INTERACTIVE_RUNNERS",
    "POLL_INTERVAL_SECONDS",
    "CertificationError",
    "advance_case",
    "build_case_job_payload",
    "build_deployment_id",
    "cancel_case_job",
    "case_certification_metadata",
    "classify_job_failure",
    "compute_release_digest",
    "create_campaign",
    "deliver_campaign_notifications",
    "deliver_pending_notifications",
    "detect_exploratory_failures",
    "detect_stable_behavior_failures",
    "enqueue_notification",
    "finalize_campaign",
    "is_org_allowlisted",
    "load_campaign_cases",
    "poll_case_job",
    "previous_completed_campaign",
    "reconcile_and_persist_case",
    "reconcile_case",
    "record_case_result",
    "request_campaign_cancel",
    "submit_case",
    "submit_case_run",
    "validated_suite",
]
