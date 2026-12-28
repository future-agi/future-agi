"""``POST /tracer/omega/deployments/<deployment_id>/run-events/``: the B8 run-notice intake.

The Omega control plane forwards one notice per finished deployment run. This view checks that the caller owns the
deployment's Observe link, validates the raw notice (``webhooks.core.b8intake``), and queues
``deployment.run.completed`` or ``deployment.run.failed`` through ``webhooks.publish``. Organization, workspace and
project come only from the link; the notice cannot name them. Delivery goes only to the organization's configured
webhook endpoints: a URL inside the notice is data and is never requested.

``run.webhook`` = ``whep_...`` targets that endpoint only when it is live, an HTTP endpoint (the only kind fan-out
delivers to), opted in to run targeting, and in the link's organization and the event's fan-out scope (the link's
workspace, or org-wide). Any other value is ignored, and the answer is the same as for a notice without one: no
existence or organization oracle.

A repeated notice answers from the stored event, not from today's endpoints: ``targeted`` when it has a target or its
fan-out made deliveries, else ``unmatched``. Only while it still waits for fan-out does the word come from today's
subscriptions.

The body is raw bytes, capped at ``MAX_NOTICE_BYTES`` before it is parsed; the contract states no limit, so the cap is
64 KiB. Logs carry the deployment id, notice id, event id, the answer and the webhook word, never the body, the
notice's webhook URL or context, or any header value but the deployment id.
"""

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db import transaction
from django.db.models import Q
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.response import Response

from tracer.models.omega_deployment_link import (
    ObserveLinkKind,
    OmegaDeploymentObserveLink,
)
from tracer.views.omega_deployments import (
    DEPLOYMENT_ID_PATTERN,
    DeploymentsRolloutWall,
    OmegaRunEventsThrottle,
)
from webhooks import publish as webhooks_publish
from webhooks.api_samples import _base
from webhooks.core import fanout, ids
from webhooks.core.b8intake import IntakeError, store_refusal, validate_notice
from webhooks.core.runevent import (
    InvalidHeader,
    build_deployment_run,
    decode_deployment_name,
)
from webhooks.models import Delivery, Endpoint, Event

logger = structlog.get_logger(__name__)

MAX_NOTICE_BYTES = 65_536
PRODUCER = "omega.run-events"
# The event's subject column; the path allows longer ids (DEPLOYMENT_ID_PATTERN).
MAX_STORED_DEPLOYMENT_ID: int | None = Event._meta.get_field("subject_id").max_length
_UUID_V7 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_RUN_TARGET = re.compile(r"whep_[A-Za-z0-9]+")

# The API document's request body. Documentation only: drf-yasg never parses with it. The body is read raw, after
# the ownership 404 and the byte cap, and validated by ``webhooks.core.b8intake`` against
# ``webhooks/core/conformance/schemas/b8/notice.v1.schema.json``; a DRF request serializer would parse it first.
RUN_NOTICE_REQUEST_SCHEMA = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    description=(
        "A raw B8 run notice (omega-deploy-run-event/v1), validated byte for byte "
        "against conformance/schemas/b8/notice.v1.schema.json after the ownership "
        "check and the 64 KiB cap. It names no organization, workspace or project."
    ),
    required=["protocol", "notice_id", "event", "run", "usage"],
    properties={
        "protocol": openapi.Schema(
            type=openapi.TYPE_STRING, enum=["omega-deploy-run-event/v1"]
        ),
        "notice_id": openapi.Schema(
            type=openapi.TYPE_STRING,
            format=openapi.FORMAT_UUID,
            description="A UUIDv7, equal to the Idempotency-Key header.",
        ),
        "event": openapi.Schema(
            type=openapi.TYPE_STRING, enum=["run.completed", "run.failed"]
        ),
        "run": openapi.Schema(
            type=openapi.TYPE_OBJECT,
            description="The finished run, as notice.v1.schema.json defines it.",
        ),
        "usage": openapi.Schema(
            type=openapi.TYPE_OBJECT,
            description="Token counts the runtime reported, or null.",
        ),
    },
)

H_DEPLOYMENT_ID = "X-Omega-Deployment-Id"
H_DEPLOYMENT_NAME = "X-Omega-Deployment-Name"
H_DEPLOYMENT_URL = "X-Omega-Deployment-Url"
H_IDEMPOTENCY = "Idempotency-Key"
H_EXPECTED = (
    ("X-FI-Expected-Organization-Id", "organization_id"),
    ("X-FI-Expected-Workspace-Id", "workspace_id"),
    ("X-FI-Expected-Project-Id", "project_id"),
)


def _error(code: str, message: str, http_status: int, field: str | None = None):
    body = {"code": code, "message": message}
    if field is not None:
        body["field"] = field
    return Response({"error": body}, status=http_status)


def _refuse(refusal: IntakeError):
    return _error(refusal.code, refusal.message, refusal.status, refusal.field)


def _invalid_header(name: str):
    return _error("invalid_header", "A request header is not valid.", 400, name)


def read_body(request, limit: int = MAX_NOTICE_BYTES) -> bytes | None:
    """The raw body, or None when it is longer than ``limit``. Reads at most ``limit + 1`` bytes."""
    declared = request.META.get("CONTENT_LENGTH") or ""
    if declared.isdigit() and int(declared) > limit:
        return None
    raw = request._request.read(limit + 1)
    return None if len(raw) > limit else raw


def _same_id(sent: str, actual) -> bool:
    try:
        return uuid.UUID(sent.strip()) == uuid.UUID(str(actual))
    except ValueError:
        return False


def _run_api_header(value: str | None) -> str | None:
    """The deployment's base URL as EE sends it: ``-`` for none, else an https URL with no userinfo, query or
    fragment. None when it is neither."""
    if value is None or value == "-":
        return "-"
    try:
        parts = urlsplit(value)
        ok = (
            parts.scheme == "https"
            and bool(parts.hostname)
            and "@" not in parts.netloc
            and not parts.query
            and not parts.fragment
            and all("!" <= c <= "~" for c in value)
        )
    except ValueError:
        ok = False
    return value.rstrip("/") if ok else None


def _live_link(request, deployment_id: str):
    workspace = getattr(request, "workspace", None)
    organization = getattr(request, "organization", None)
    if workspace is None or organization is None:
        return None
    if not DEPLOYMENT_ID_PATTERN.match(deployment_id):
        return None
    return OmegaDeploymentObserveLink.no_workspace_objects.filter(
        kind=ObserveLinkKind.DEPLOYMENT,
        ee_deployment_id=deployment_id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        deleted=False,
        project__deleted=False,
    ).first()


def _run_target(link, webhook) -> str | None:
    """The id of the endpoint ``run.webhook`` targets, else None. Only ``whep_...`` is looked up, and only among
    the link's organization's live, opted-in HTTP endpoints in the event's fan-out scope (the link's workspace or
    org-wide), the only kind fan-out delivers to. A URL is data and is never looked up or requested."""
    if not isinstance(webhook, str) or not _RUN_TARGET.fullmatch(webhook):
        return None
    return (
        Endpoint.objects.filter(
            Q(workspace_id=link.workspace_id) | Q(workspace__isnull=True),
            id=webhook,
            organization_id=link.organization_id,
            deleted=False,
            kind="http",
            accepts_run_targeting=True,
        )
        .values_list("id", flat=True)
        .first()
    )


def _webhook_word(
    link, event_type: str, data: dict, event_id: str | None, targeted: str | None
) -> str:
    """``none``: no live endpoint took the event (no row). ``targeted``: it targets an opted-in endpoint, or at
    least one live HTTP endpoint's subscriptions match it. ``unmatched``: it was queued but no HTTP endpoint
    subscribes to it (fan-out delivers to no other kind)."""
    if event_id is None:
        return "none"
    if targeted is not None:
        return "targeted"
    endpoints = Endpoint.objects.filter(
        organization_id=link.organization_id, deleted=False, kind="http"
    ).prefetch_related("subscriptions")
    ev = {
        "type": event_type,
        "workspace_id": str(link.workspace_id),
        "targeted_endpoint_id": None,
        **fanout.facts_from_data(event_type, data),
    }
    for endpoint in endpoints:
        view = {
            "id": endpoint.id,
            "workspace_id": None
            if endpoint.workspace_id is None
            else str(endpoint.workspace_id),
            "subscriptions": [
                {"event_type": s.event_type, "filters": s.filters}
                for s in endpoint.subscriptions.all()
            ],
        }
        if fanout.match(view, ev).deliver:
            return "targeted"
    return "unmatched"


def _stored_word(link, event_type: str, data: dict, event_id: str) -> str:
    """The word for a repeated notice, from the stored event: ``targeted`` when it has a target, or when its
    fan-out made at least one delivery; else ``unmatched``. While it still waits for fan-out (or is gone), the
    word comes from today's subscriptions, with no target: the stored event has none, so fan-out will aim at none."""
    stored: Mapping[str, Any] | None = (
        Event.objects.filter(id=event_id, organization_id=link.organization_id)
        .values("targeted_endpoint_id", "fanout_state")
        .first()
    )
    if stored is None:
        return _webhook_word(link, event_type, data, event_id, None)
    if stored.get("targeted_endpoint_id") is not None:
        return "targeted"
    if stored.get("fanout_state") == "pending":
        return _webhook_word(link, event_type, data, event_id, None)
    if Delivery.objects.filter(event_id=event_id).exists():
        return "targeted"
    return "unmatched"


class OmegaRunEventsView(DeploymentsRolloutWall):
    """Accept one run notice for a deployment the caller's workspace has linked."""

    # Signed in and the Deployments rollout wall: the observe route's own check.
    throttle_classes = [OmegaRunEventsThrottle]

    @swagger_auto_schema(
        request_body=RUN_NOTICE_REQUEST_SCHEMA,
        # The raw notice is validated at runtime by webhooks.core.b8intake.
        runtime_request_validation=True,
    )
    def post(self, request, deployment_id):
        answer, notice_id, event_id, word = self._accept(request, deployment_id)
        logger.info(
            "omega_run_events_answered",
            deployment_id=deployment_id[:255],
            notice_id=notice_id,
            event_id=event_id,
            status=answer.status_code,
            code=(answer.data.get("error") or {}).get("code")
            if isinstance(answer.data, dict)
            else None,
            webhook=word,
        )
        return answer

    def _accept(self, request, deployment_id):
        link = _live_link(request, deployment_id)
        if link is None:
            return _error("not_found", "Deployment not found.", 404), None, None, None
        if (
            MAX_STORED_DEPLOYMENT_ID is not None
            and len(deployment_id) > MAX_STORED_DEPLOYMENT_ID
        ):
            return (
                _error(
                    "invalid_field",
                    "The deployment id is longer than run notices can store.",
                    400,
                    "deployment_id",
                ),
                None,
                None,
                None,
            )
        refusal, raw_name, run_api, notice_id = self._headers(
            request, deployment_id, link
        )
        if refusal is not None:
            return refusal, None, None, None

        raw = read_body(request)
        if raw is None:
            return (
                _error("payload_too_large", "The notice is too large.", 413),
                notice_id,
                None,
                None,
            )
        notice, intake_error = validate_notice(raw)
        if intake_error is None and notice is not None:
            intake_error = store_refusal(notice)
        if intake_error is not None or notice is None:
            return (
                _refuse(
                    intake_error
                    if intake_error is not None
                    else IntakeError(400, "invalid")
                ),
                notice_id,
                None,
                None,
            )
        if notice["notice_id"] != notice_id:
            return (
                _error(
                    "invalid_field",
                    "notice_id does not match the Idempotency-Key header.",
                    400,
                    "notice_id",
                ),
                notice_id,
                None,
                None,
            )
        return self._publish(deployment_id, link, notice, raw, raw_name, run_api)

    def _headers(self, request, deployment_id, link):
        """(refusal, raw_name, run_api, notice_id): the first refusal, else the header values to use."""
        sent = request.headers.get(H_DEPLOYMENT_ID)
        if sent is not None and sent != deployment_id:
            return _invalid_header(H_DEPLOYMENT_ID), None, None, None
        raw_name = request.headers.get(H_DEPLOYMENT_NAME)
        if raw_name is None:
            return _invalid_header(H_DEPLOYMENT_NAME), None, None, None
        try:
            name = decode_deployment_name(raw_name)
        except InvalidHeader as bad:
            return _invalid_header(str(bad)), None, None, None
        if "\x00" in name:
            # Postgres jsonb cannot hold U+0000.
            return _invalid_header(H_DEPLOYMENT_NAME), None, None, None
        run_api = _run_api_header(request.headers.get(H_DEPLOYMENT_URL))
        if run_api is None:
            return _invalid_header(H_DEPLOYMENT_URL), None, None, None
        notice_id = request.headers.get(H_IDEMPOTENCY)
        if notice_id is None or not _UUID_V7.fullmatch(notice_id):
            return _invalid_header(H_IDEMPOTENCY), None, None, None
        for header, attr in H_EXPECTED:
            value = request.headers.get(header)
            if value is not None and not _same_id(value, getattr(link, attr)):
                return (
                    _error(
                        "identity_mismatch",
                        "The deployment belongs to a different scope.",
                        409,
                        header,
                    ),
                    None,
                    None,
                    notice_id,
                )
        return None, raw_name, run_api, notice_id

    def _publish(self, deployment_id, link, notice, raw, raw_name, run_api):
        notice_id = notice["notice_id"]
        occurred_at = datetime.fromtimestamp(
            ids.parse_iso_ms(notice["run"]["ended_at"]) / 1000, UTC
        )
        event_id = ids.new_id("evt", ids.datetime_ms(occurred_at))
        app = _base("FRONTEND_BASE_URL")
        trace_id = notice["run"]["trace_id"]
        fa = {
            "event_id": event_id,
            "organization_id": str(link.organization_id),
            "workspace_id": str(link.workspace_id),
            "project_id": str(link.project_id),
            # Nothing here has been checked against a trace, and nothing is priced:
            # the container cannot assert spend.
            "verified_by_trace": False,
            "observe_usage": None,
            "cost": None,
            "links": {
                "deployment": f"{app}/dashboard/deployments/{deployment_id}",
                "trace": None
                if trace_id is None
                else f"{app}/dashboard/observe/{link.project_id}/trace/{trace_id}",
            },
        }
        headers = {H_DEPLOYMENT_NAME: raw_name, H_DEPLOYMENT_URL: run_api}
        event_type = "deployment." + notice["event"]
        # The builder returns the whole envelope; the outbox stores its ``data`` and wraps it again on delivery.
        data = build_deployment_run(notice, headers, fa, deployment_id)["data"]
        targeted = _run_target(link, notice["run"]["webhook"])
        try:
            with transaction.atomic():
                result = webhooks_publish.publish(
                    type=event_type,
                    organization_id=link.organization_id,
                    workspace_id=link.workspace_id,
                    data=data,
                    source_key=f"b8:{deployment_id}:{notice_id}",
                    source_hash=webhooks_publish.source_hash_of(raw),
                    producer=PRODUCER,
                    occurred_at=occurred_at,
                    subject_kind="deployment",
                    subject_id=deployment_id,
                    targeted_endpoint_id=targeted,
                    event_id=event_id,
                )
        except webhooks_publish.SourceKeyConflict:
            return (
                _error(
                    "notice_conflict",
                    "A different notice was already accepted under this id.",
                    409,
                ),
                notice_id,
                None,
                None,
            )
        event_key = result.event_id or event_id
        if result.duplicate:
            word = _stored_word(link, event_type, data, event_key)
        else:
            word = _webhook_word(link, event_type, data, result.event_id, targeted)
        body = {
            "event_id": event_key,
            "duplicate": result.duplicate,
            "webhook": word,
        }
        return (
            Response(body, status=status.HTTP_202_ACCEPTED),
            notice_id,
            body["event_id"],
            word,
        )
