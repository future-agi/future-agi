"""Lightweight scale-testing Omega investigator poller for Journey 4.

Claims due investigations via the real Postgres poll-and-lease path, exercises
the local gateway/mock-llm endpoint, publishes canonical investigation reports,
and drains grouping feature/publish work so Journey 4 finishes cleanly at $0.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("scale.omega_investigator")


@dataclass(frozen=True)
class InvestigatorConfig:
    worker_id: str = "scale-omega-investigator"
    engine_version: str = "omega-v1"
    poll_interval_seconds: float = 0.5
    batch_limit: int = 10
    llm_base_url: str = "http://agentcc-gateway:8080"
    llm_api_key: str = "scale-internal-key"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 15.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> InvestigatorConfig:
        src = os.environ if env is None else env
        return cls(
            worker_id=src.get("SCALE_OMEGA_WORKER_ID", "scale-omega-investigator"),
            engine_version=src.get("SCALE_OMEGA_ENGINE_VERSION", "omega-v1"),
            poll_interval_seconds=float(
                src.get("SCALE_OMEGA_POLL_INTERVAL_SECONDS", "0.5")
            ),
            batch_limit=min(10, max(1, int(src.get("SCALE_OMEGA_BATCH_LIMIT", "10")))),
            llm_base_url=(
                src.get("AGENTCC_INTERNAL_URL")
                or src.get("OPENAI_BASE_URL")
                or "http://agentcc-gateway:8080"
            ).rstrip("/"),
            llm_api_key=src.get("AGENTCC_INTERNAL_API_KEY", "scale-internal-key"),
            llm_model=src.get("SCALE_OMEGA_LLM_MODEL", "gpt-4o-mini"),
            llm_timeout_seconds=float(
                src.get("SCALE_OMEGA_LLM_TIMEOUT_SECONDS", "15.0")
            ),
        )


@dataclass(frozen=True)
class InvestigatorDeps:
    claim_due_investigations: Callable[..., dict[str, Any]]
    publish_investigation: Callable[..., dict[str, Any]]
    canonical_wire_result_digest: Callable[[Mapping[str, Any]], str]
    call_local_llm: Callable[[Mapping[str, Any]], tuple[str, int, int]]
    claim_feature_jobs: Callable[..., dict[str, Any]] | None = None
    complete_feature_job: Callable[..., Any] | None = None
    build_feature_rows: Callable[[Mapping[str, Any]], list[dict[str, Any]]] | None = (
        None
    )
    claim_grouping_work: Callable[..., dict[str, Any]] | None = None
    drain_grouping_claim: Callable[[Mapping[str, Any]], Any] | None = None
    close_old_connections: Callable[[], None] | None = None


@dataclass(frozen=True)
class PollSummary:
    investigations_claimed: int = 0
    investigations_published: int = 0
    investigations_failed: int = 0
    features_completed: int = 0
    groupings_published: int = 0


def call_local_gateway(
    config: InvestigatorConfig,
    claim: Mapping[str, Any],
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[str, int, int]:
    """Call local agentcc-gateway or mock-llm; returns (summary_text, input_tokens, output_tokens)."""
    base = config.llm_base_url.rstrip("/")
    url = (
        f"{base}/chat/completions"
        if base.endswith("/v1")
        else f"{base}/v1/chat/completions"
    )
    payload = {
        "model": config.llm_model,
        "messages": [
            {"role": "system", "content": "Analyze trace failures concisely."},
            {
                "role": "user",
                "content": f"Investigate attempt {claim['attempt_id']} for job {claim['job_id']}",
            },
        ],
        "max_tokens": 64,
        "temperature": 0.0,
    }
    headers = {"Content-Type": "application/json"}
    if config.llm_api_key:
        headers["Authorization"] = f"Bearer {config.llm_api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with opener(req, timeout=config.llm_timeout_seconds) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    choices = data.get("choices") or []
    text = (
        str(choices[0].get("message", {}).get("content") or "synthetic investigation")
        if choices
        else "synthetic investigation"
    )
    usage = data.get("usage") or {}
    return (
        text,
        int(usage.get("prompt_tokens") or 0),
        int(usage.get("completion_tokens") or 0),
    )


def _classify_llm_error(exc: Exception) -> tuple[str, str]:
    """Map an upstream LLM exception to a retryable trace-investigation failure code."""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 429:
            return "gateway_rate_limited", f"http_{exc.code}"
        return "gateway_upstream_error", f"http_{exc.code}"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
        return "gateway_transport_failed", type(exc).__name__
    return "gateway_upstream_error", type(exc).__name__


def _synthetic_span_id(trace_id: str) -> str:
    return hashlib.sha256(f"scale-span:{trace_id}".encode()).hexdigest()[:16]


def build_failed_investigation_result(
    claim: Mapping[str, Any],
    *,
    error_code: str,
    error_detail: str,
    digest_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    """Build a failed investigation report so a failed LLM call releases its claim immediately."""
    workload_type = str(claim.get("workload_type") or "trace")
    memory = claim.get("memory") or {}
    is_sim = workload_type == "simulation_test_execution"
    result: dict[str, Any] = {
        "contract_version": claim["contract_version"],
        "organization_id": claim["organization_id"],
        "workspace_id": claim["workspace_id"],
        "project_id": claim["project_id"],
        "job_id": claim["job_id"],
        "generation": claim["generation"],
        "attempt_id": claim["attempt_id"],
        "engine_version": claim["engine_version"],
        "read_cutoff": claim["read_cutoff"],
        "memory_snapshot_id": memory.get("snapshot_id", ""),
        "memory_digest": memory.get("digest", ""),
        "evidence_digest": "sha256:"
        + hashlib.sha256(
            f"failed:{claim['attempt_id']}:{error_code}".encode()
        ).hexdigest(),
        "execution_status": "failed",
        "outcome": "unknown",
        "error_message": f"{error_code}:{error_detail}",
        "findings": [],
        "requirement_checks": [],
        "evidence_receipts": [],
        "verification_receipts": [],
        "coverage": (
            {
                "scope": "simulation run at read cutoff",
                "observed_call_count": 0,
                "read_complete": False,
                "future_arrivals_known": False,
            }
            if is_sim
            else {
                "scope": "collector trace at read cutoff",
                "observed_span_count": 0,
                "read_complete": False,
                "future_arrivals_known": False,
            }
        ),
        "usage": {
            "model_calls": 1,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": "0",
            "cost_status": "priced",
        },
        "gateway_accounting": [],
    }
    if is_sim:
        result["workload_type"] = workload_type
        result["test_execution_id"] = claim["test_execution_id"]
    else:
        result["trace_id"] = claim["trace_id"]
    result["result_digest"] = digest_fn(result)
    return result


def build_investigation_result(
    claim: Mapping[str, Any],
    *,
    summary_text: str,
    input_tokens: int,
    output_tokens: int,
    digest_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    """Build a canonical investigation report matching tracer.services.trace_investigation."""
    workload_type = str(claim.get("workload_type") or "trace")
    memory = claim.get("memory") or {}
    is_sim = workload_type == "simulation_test_execution"
    if is_sim:
        outcome = "success"
        findings: list[dict[str, Any]] = []
        requirement_checks: list[dict[str, Any]] = []
        evidence_receipts: list[dict[str, Any]] = []
    else:
        span_id = _synthetic_span_id(str(claim["trace_id"]))
        statement = (summary_text or "Synthetic scale trace finding").strip()[:240]
        outcome = "failure"
        evidence_receipts = [
            {
                "evidence_id": "scale-evidence-1",
                "span_id": span_id,
                "parent_span_id": None,
                "excerpt": statement,
            }
        ]
        requirement_checks = [
            {
                "requirement_id": "scale-req-1",
                "requirement": "Scale trace check",
                "status": "violated",
                "evidence_ids": ["scale-evidence-1"],
            }
        ]
        findings = [
            {
                "finding_id": "scale-finding-1",
                "kind": "outcome",
                "statement": statement,
                "requirement_id": "scale-req-1",
                "evidence_ids": ["scale-evidence-1"],
                "recovery": "not_observed",
                "attribution": {
                    role: {
                        "status": "supported" if role != "origin" else "unknown",
                        "span_id": None if role == "origin" else span_id,
                        "evidence_ids": (
                            [] if role == "origin" else ["scale-evidence-1"]
                        ),
                    }
                    for role in ("origin", "decisive", "symptom")
                },
            }
        ]
    result: dict[str, Any] = {
        "contract_version": claim["contract_version"],
        "organization_id": claim["organization_id"],
        "workspace_id": claim["workspace_id"],
        "project_id": claim["project_id"],
        "job_id": claim["job_id"],
        "generation": claim["generation"],
        "attempt_id": claim["attempt_id"],
        "engine_version": claim["engine_version"],
        "read_cutoff": claim["read_cutoff"],
        "memory_snapshot_id": memory.get("snapshot_id", ""),
        "memory_digest": memory.get("digest", ""),
        "evidence_digest": "sha256:"
        + hashlib.sha256(f"{claim['attempt_id']}:{summary_text}".encode()).hexdigest(),
        "execution_status": "completed",
        "outcome": outcome,
        "findings": findings,
        "requirement_checks": requirement_checks,
        "evidence_receipts": evidence_receipts,
        "verification_receipts": [],
        "coverage": (
            {
                "scope": "simulation run at read cutoff",
                "observed_call_count": 0,
                "read_complete": False,
                "future_arrivals_known": False,
            }
            if is_sim
            else {
                "scope": "collector trace at read cutoff",
                "observed_span_count": 1,
                "read_complete": True,
                "future_arrivals_known": False,
            }
        ),
        "usage": {
            "model_calls": 1,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": "0",
            "cost_status": "priced",
        },
        "gateway_accounting": [],
    }
    if is_sim:
        result["workload_type"] = workload_type
        result["test_execution_id"] = claim["test_execution_id"]
    else:
        result["trace_id"] = claim["trace_id"]
    result["result_digest"] = digest_fn(result)
    return result


def build_scale_grouping_commands(claim: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build valid bounded ``defer`` commands covering every pending occurrence in ``claim``."""
    raw_ids = list(claim.get("pending_ids") or [])
    if not raw_ids:
        for snap in claim.get("pending_snapshots") or []:
            if isinstance(snap, Mapping):
                for occ in snap.get("occurrences") or []:
                    if isinstance(occ, Mapping) and occ.get("occurrence_id"):
                        raw_ids.append(str(occ["occurrence_id"]))
    unique_ids = list(dict.fromkeys(str(item) for item in raw_ids if item))
    if not unique_ids:
        return []
    return [
        {
            "type": "defer",
            "occurrence_ids": unique_ids[i : i + 100],
            "reason": "scale_fixture",
        }
        for i in range(0, len(unique_ids), 100)
    ]


def poll_once(config: InvestigatorConfig, deps: InvestigatorDeps) -> PollSummary:
    """Run one claim -> local LLM -> publish -> grouping drain pass."""
    if deps.close_old_connections is not None:
        deps.close_old_connections()

    grouping_limit = min(10, max(1, config.batch_limit))
    claimed_resp = deps.claim_due_investigations(
        worker_id=config.worker_id,
        engine_version=config.engine_version,
        limit=config.batch_limit,
    )
    claims = list(claimed_resp.get("claims") or [])
    published = 0
    failed = 0
    for claim in claims:
        try:
            summary_text, in_tok, out_tok = deps.call_local_llm(claim)
        except Exception as exc:
            failed += 1
            logger.exception(
                "scale_investigation_llm_failed attempt_id=%s",
                claim.get("attempt_id"),
            )
            error_code, error_detail = _classify_llm_error(exc)
            try:
                failed_result = build_failed_investigation_result(
                    claim,
                    error_code=error_code,
                    error_detail=error_detail,
                    digest_fn=deps.canonical_wire_result_digest,
                )
                deps.publish_investigation(
                    idempotency_key=f"scale:{claim['attempt_id']}:failed",
                    lease_token=claim["lease_token"],
                    result=failed_result,
                    wire_result_digest=deps.canonical_wire_result_digest(failed_result),
                )
            except Exception:
                logger.exception(
                    "scale_investigation_failure_publish_failed attempt_id=%s",
                    claim.get("attempt_id"),
                )
            continue
        try:
            result = build_investigation_result(
                claim,
                summary_text=summary_text,
                input_tokens=in_tok,
                output_tokens=out_tok,
                digest_fn=deps.canonical_wire_result_digest,
            )
            deps.publish_investigation(
                idempotency_key=f"scale:{claim['attempt_id']}",
                lease_token=claim["lease_token"],
                result=result,
                wire_result_digest=deps.canonical_wire_result_digest(result),
            )
            published += 1
        except Exception:
            failed += 1
            logger.exception(
                "scale_investigation_publish_failed attempt_id=%s",
                claim.get("attempt_id"),
            )

    features_completed = 0
    if (
        deps.claim_feature_jobs is not None
        and deps.complete_feature_job is not None
        and deps.build_feature_rows is not None
    ):
        feature_claims = list(
            (
                deps.claim_feature_jobs(
                    worker_id=config.worker_id, limit=grouping_limit
                )
                or {}
            ).get("claims")
            or []
        )
        for fclaim in feature_claims:
            try:
                rows = deps.build_feature_rows(fclaim["snapshot"])
                deps.complete_feature_job(
                    feature_job_id=uuid.UUID(str(fclaim["feature_job_id"])),
                    lease_token=fclaim["lease_token"],
                    status="ready",
                    features=rows,
                )
                features_completed += 1
            except Exception:
                logger.exception(
                    "scale_feature_job_failed feature_job_id=%s",
                    fclaim.get("feature_job_id"),
                )

    groupings_published = 0
    if deps.claim_grouping_work is not None and deps.drain_grouping_claim is not None:
        grouping_claims = list(
            (
                deps.claim_grouping_work(
                    worker_id=config.worker_id, limit=grouping_limit
                )
                or {}
            ).get("claims")
            or []
        )
        for gclaim in grouping_claims:
            try:
                deps.drain_grouping_claim(gclaim)
                groupings_published += 1
            except Exception:
                logger.exception(
                    "scale_grouping_claim_failed attempt_id=%s",
                    gclaim.get("attempt_id"),
                )

    return PollSummary(
        investigations_claimed=len(claims),
        investigations_published=published,
        investigations_failed=failed,
        features_completed=features_completed,
        groupings_published=groupings_published,
    )


def _load_django_deps(config: InvestigatorConfig) -> InvestigatorDeps:
    if "/app/backend" not in sys.path:
        sys.path.insert(0, "/app/backend")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
    import django

    django.setup()
    from django.db import close_old_connections
    from tracer.queries.grouping import canonical_grouping_source_digest
    from tracer.services.grouping.accounting import reserve_call, settle_call
    from tracer.services.grouping.control import (
        checkpoint_attempt,
        claim_feature_jobs,
        claim_grouping_work,
    )
    from tracer.services.grouping.feature_completion import (
        _text_digest,
        _view_texts,
        complete_feature_job,
    )
    from tracer.services.grouping.publish import publish_grouping
    from tracer.services.trace_investigation import (
        canonical_wire_result_digest,
        claim_due_investigations,
        publish_investigation,
    )

    def build_feature_rows(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
        source = canonical_grouping_source_digest(snapshot)
        return [
            {
                "occurrence_id": occurrence,
                "view": view,
                "source_digest": source,
                "evidence_revision": snapshot["report"]["evidence_digest"],
                "text_digest": _text_digest(text),
                "feature_digest": hashlib.sha256(
                    f"{occurrence}:{view}".encode()
                ).hexdigest(),
                "model": "all-MiniLM-L6-v2",
                "model_revision": None,
                "serving_release": "scale-fixture",
                "dimension": 384,
                "vector": [1.0] * 384,
                "index_buckets": [
                    {"table": index, "signature": index} for index in range(8)
                ],
            }
            for (occurrence, view), text in _view_texts(snapshot).items()
        ]

    def drain_grouping_claim(claim: Mapping[str, Any]) -> Any:
        commands = build_scale_grouping_commands(claim)
        if not commands:
            logger.warning(
                "scale_grouping_claim_empty attempt_id=%s", claim.get("attempt_id")
            )
            return None
        attempt_uuid = uuid.UUID(str(claim["attempt_id"]))
        raw = {"groups": []}
        req = {
            "attempt_id": attempt_uuid,
            "lease_token": claim["lease_token"],
            "request_key": f"scale:{claim['attempt_id']}",
            "request_digest": "sha256:"
            + hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest(),
        }
        reserve_call(**req, max_cost_usd="0.001")
        settled = settle_call(
            **req,
            status="settled",
            result=raw,
            model_used=config.llm_model,
            cost_usd="0",
            input_tokens=0,
            output_tokens=0,
        )
        checkpoint_attempt(
            attempt_id=attempt_uuid,
            lease_token=claim["lease_token"],
            expected_revision=claim["checkpoint_revision"],
            checkpoint={"scale_commands": commands},
        )
        return publish_grouping(
            attempt_id=attempt_uuid,
            lease_token=claim["lease_token"],
            idempotency_key=f"scale:{claim['attempt_id']}",
            snapshot_digest=claim["snapshot_digest"],
            registry_revision=claim["registry_revision"],
            commands=commands,
            receipt_ids=[settled["receipt_id"]],
        )

    return InvestigatorDeps(
        claim_due_investigations=claim_due_investigations,
        publish_investigation=publish_investigation,
        canonical_wire_result_digest=canonical_wire_result_digest,
        call_local_llm=lambda claim: call_local_gateway(config, claim),
        claim_feature_jobs=claim_feature_jobs,
        complete_feature_job=complete_feature_job,
        build_feature_rows=build_feature_rows,
        claim_grouping_work=claim_grouping_work,
        drain_grouping_claim=drain_grouping_claim,
        close_old_connections=close_old_connections,
    )


def run_poll_loop(
    config: InvestigatorConfig,
    deps: InvestigatorDeps,
    *,
    should_stop: Callable[[], bool],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Continuously poll until ``should_stop()`` returns True, surviving transient DB errors."""
    while not should_stop():
        try:
            summary = poll_once(config, deps)
        except Exception:
            logger.exception("scale_omega_poll_once_failed")
            sleep_fn(config.poll_interval_seconds)
            continue
        if (
            summary.investigations_claimed == 0
            and summary.features_completed == 0
            and summary.groupings_published == 0
        ):
            sleep_fn(config.poll_interval_seconds)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    config = InvestigatorConfig.from_env()
    deps = _load_django_deps(config)
    stop = False

    def _stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    logger.info(
        "scale_omega_investigator_started worker_id=%s engine_version=%s",
        config.worker_id,
        config.engine_version,
    )
    run_poll_loop(config, deps, should_stop=lambda: stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
