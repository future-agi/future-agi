import hmac
import os
import re
import uuid
from typing import Any

import structlog
from django.db.models import F
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from agentcc.models import AgentccAPIKey
from agentcc.models.shadow_experiment import AgentccShadowExperiment
from agentcc.models.shadow_result import AgentccShadowResult
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    ShadowResultsWebhookRequestSerializer,
    WebhookIngestResponseSerializer,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_UNSET = object()
AGENTCC_WEBHOOK_SECRET: Any = _UNSET


def _configured_webhook_secret() -> str:
    if AGENTCC_WEBHOOK_SECRET is not _UNSET:
        return str(AGENTCC_WEBHOOK_SECRET or "")
    return os.environ.get("AGENTCC_WEBHOOK_SECRET", "")


# Gateway key ids made from a per-process counter: config-file keys (key_N
# today, cfg_N once config keys get their own namespace) and keys minted by
# gateways before random ids.
COUNTER_KEY_ID = re.compile(r"(?:key|cfg)_[0-9]{1,12}")
_ORG_CLAIM_FIELDS = ("organization_id", "org_id", "key_org_id")
_KEY_ID_FIELDS = ("auth_key_id", "api_key_id")


def _normalize_org_claim(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    text = str(value).strip()
    if not text:
        return ""
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _parse_experiment_uuid(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return ""


def _entry_org_claims(entry: dict[str, Any]) -> set[str]:
    """Every organization id claimed on a shadow result entry."""
    claims: set[str] = set()
    for container in (entry, entry.get("metadata")):
        if not isinstance(container, dict):
            continue
        for field in _ORG_CLAIM_FIELDS:
            normalized = _normalize_org_claim(container.get(field))
            if normalized:
                claims.add(normalized)
    return claims


def _entry_key_ids(entry: dict[str, Any]) -> list[str]:
    """Distinct gateway key ids named on a shadow result entry, in order."""
    key_ids: list[str] = []
    seen: set[str] = set()
    for container in (entry, entry.get("metadata")):
        if not isinstance(container, dict):
            continue
        for field in _KEY_ID_FIELDS:
            value = container.get(field)
            if value is None or isinstance(value, bool):
                continue
            text = str(value).strip()
            if text and text not in seen:
                seen.add(text)
                key_ids.append(text)
    return key_ids


def _ownership_decision(
    exp_org_id: str,
    claims: set[str],
    entry_keys: list[str],
    key_orgs: dict[str, set[str]],
) -> tuple[str | None, bool]:
    """Verify the result entry belongs to ``exp_org_id``.

    Applies the same ownership rule as request-log ingestion: never attribute
    on a bare id when ownership is missing, ambiguous or mismatched. Returns
    ``(conflict_reason, key_only)`` where ``conflict_reason`` is ``None`` only
    when the entry is proven to belong to ``exp_org_id``.
    """
    if len(entry_keys) > 1:
        return "ambiguous_key", False
    if len(claims) > 1:
        return "conflicting_org_claims", False

    key_id = entry_keys[0] if entry_keys else ""
    if key_id:
        owners = key_orgs.get(key_id, set())
        if len(owners) > 1:
            return "ambiguous_key", False
        if owners and claims - owners:
            return "key_org_mismatch", False
        if owners and not claims and COUNTER_KEY_ID.fullmatch(key_id):
            return "key_only_counter_id", False
        if owners:
            if owners != {exp_org_id}:
                return "experiment_org_mismatch", False
            return None, not claims
        if not claims:
            return "missing_owner", False
        if claims != {exp_org_id}:
            return "experiment_org_mismatch", False
        return None, False

    if not claims:
        return "missing_owner", False
    if claims != {exp_org_id}:
        return "experiment_org_mismatch", False
    return None, False


class ShadowResultWebhookView(APIView):
    """
    Receives shadow result batches from the Agentcc Go gateway flusher.
    Auth via X-Webhook-Secret header.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=ShadowResultsWebhookRequestSerializer,
        responses={
            200: WebhookIngestResponseSerializer,
            400: AgentccErrorResponseSerializer,
            401: AgentccErrorResponseSerializer,
            500: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        expected_secret = _configured_webhook_secret()
        if not expected_secret:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Webhook secret not configured",
                code="webhook_not_configured",
            )
        provided = request.headers.get("X-Webhook-Secret", "")
        # Compared as bytes: compare_digest refuses non-ASCII str input.
        if not hmac.compare_digest(provided.encode(), expected_secret.encode()):
            return self._gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                "Invalid webhook secret",
                code="invalid_webhook_secret",
            )

        results = request.validated_data.get("results", [])
        if not results:
            return self._gm.success_response({"ingested": 0})

        try:
            count = self._ingest_shadow_results(results)
            return self._gm.success_response({"ingested": count})
        except Exception as e:
            logger.exception(
                "shadow_webhook_ingestion_error", error_type=type(e).__name__
            )
            return self._gm.internal_server_error_response(
                "Failed to ingest shadow results"
            )

    def _ingest_shadow_results(self, results):
        entries = [r for r in results if isinstance(r, dict)]
        valid_experiment_ids = {
            parsed
            for r in entries
            if (parsed := _parse_experiment_uuid(r.get("experiment_id")))
        }
        experiments: dict[str, AgentccShadowExperiment] = {}
        if valid_experiment_ids:
            for exp in AgentccShadowExperiment.no_workspace_objects.filter(
                id__in=valid_experiment_ids, deleted=False
            ).select_related("organization", "workspace"):
                experiments[str(exp.id)] = exp

        all_key_ids = {key_id for r in entries for key_id in _entry_key_ids(r)}
        key_orgs: dict[str, set[str]] = {}
        if all_key_ids:
            for api_key in AgentccAPIKey.no_workspace_objects.filter(
                gateway_key_id__in=all_key_ids
            ).select_related("organization"):
                if api_key.organization_id:
                    key_orgs.setdefault(api_key.gateway_key_id, set()).add(
                        str(api_key.organization_id)
                    )

        objects: list[AgentccShadowResult] = []
        skipped = len(results) - len(entries)
        quarantined = 0
        key_only = 0
        experiment_counts: dict[str, int] = {}
        for r in entries:
            raw_exp_id = r.get("experiment_id")
            exp_id = _parse_experiment_uuid(raw_exp_id)
            experiment = experiments.get(exp_id) if exp_id else None
            if experiment is None:
                skipped += 1
                logger.warning(
                    "shadow_result_skipped_no_experiment",
                    experiment_id=raw_exp_id,
                    request_id=r.get("request_id", ""),
                )
                continue

            entry_keys = _entry_key_ids(r)
            claims = _entry_org_claims(r)
            reason, attributed_key_only = _ownership_decision(
                str(experiment.organization_id),
                claims,
                entry_keys,
                key_orgs,
            )
            if reason is not None:
                quarantined += 1
                logger.warning(
                    "shadow_result_owner_conflict",
                    experiment_id=str(experiment.id),
                    request_id=str(r.get("request_id") or ""),
                    gateway_key_id=entry_keys[0] if entry_keys else "",
                    reason=reason,
                )
                continue
            if attributed_key_only:
                key_only += 1
                logger.warning(
                    "shadow_result_attributed_key_only",
                    experiment_id=str(experiment.id),
                    request_id=str(r.get("request_id") or ""),
                    gateway_key_id=entry_keys[0],
                )

            objects.append(
                AgentccShadowResult(
                    organization=experiment.organization,
                    workspace=experiment.workspace,
                    experiment=experiment,
                    request_id=r.get("request_id", ""),
                    source_model=r.get("source_model", ""),
                    shadow_model=r.get("shadow_model", ""),
                    source_response=r.get("source_response", ""),
                    shadow_response=r.get("shadow_response", ""),
                    source_latency_ms=r.get("source_latency_ms", 0),
                    shadow_latency_ms=r.get("shadow_latency_ms", 0),
                    source_tokens=r.get("source_tokens", 0),
                    shadow_tokens=r.get("shadow_tokens", 0),
                    source_status_code=r.get("source_status_code", 200),
                    shadow_status_code=r.get("shadow_status_code", 200),
                    shadow_error=r.get("shadow_error", ""),
                    prompt_hash=r.get("prompt_hash", ""),
                )
            )
            experiment_counts[str(experiment.id)] = (
                experiment_counts.get(str(experiment.id), 0) + 1
            )

        if objects:
            AgentccShadowResult.no_workspace_objects.bulk_create(
                objects, batch_size=500
            )

        for exp_id, count in experiment_counts.items():
            AgentccShadowExperiment.no_workspace_objects.filter(id=exp_id).update(
                total_comparisons=F("total_comparisons") + count
            )

        logger.info(
            "shadow_results_ingested",
            count=len(objects),
            skipped=skipped,
            quarantined=quarantined,
            key_only=key_only,
            experiments=len(experiment_counts),
        )
        return len(objects)
