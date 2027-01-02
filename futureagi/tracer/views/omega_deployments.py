"""Future AGI endpoints of the Omega Deployments tab (SPEC 5.3).

``POST /tracer/omega/deployments/<id>/observe/`` gets or creates the deployment's
Observe project ``deploy/<name>`` in the caller's workspace, links it, and sets up
the two default monitors once. The work is in
``tracer.services.omega_deployments.ensure``; this module routes, checks the
Deployments rollout wall, and (de)serializes. When the plan has no room for the
monitors, the answer is still 200 with the project: ``alerts`` is empty and
``alertsDeferred`` says why, for the Deployments tab to show.
"""

import hmac
import math
import os
import re
import uuid

import structlog
from django.urls import path
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

import tracer.serializers.monitor as _monitor_serializers
from accounts.permissions import refuse_support_session
from accounts.utils import resolve_org_role
from omega_rollout import products as rollout_products
from omega_rollout.enforce import require_product
from tfc.constants.roles import OrganizationRoles
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer, StrictInputSerializer
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.omega_deployment_link import (
    ObserveLinkKind,
    OmegaDeploymentObserveLink,
)
from tracer.services.deployment_ownership import (
    DeploymentOwnershipError,
    verify_deployment_workspace_ownership,
)
from tracer.services.omega_deployments.ensure import (
    DAILY_TOKENS,
    ERRORS_SPIKE,
    AlertsDeferred,
    DeploymentNotInWorkspace,
    ObserveTarget,
    ProjectNameTaken,
    ensure_observe_link,
)
from tracer.services.omega_deployments.ensure.expected_org import (
    EXPECTED_ORGANIZATION_HEADER,
    expected_organization_matches,
)
from tracer.services.omega_deployments.run_event_outcomes import (
    MAX_NOTICES,
    run_event_outcomes,
)
from tracer.views.public_query import PublicQueryThrottle

logger = structlog.get_logger(__name__)

# EE's own rules: ``dep-`` and 16 hex digits today, so any short printable id is
# accepted and nothing else; names are EE's ``DEPLOYMENT_NAME_PATTERN``.
DEPLOYMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,254}$")
DEPLOYMENT_NAME_PATTERN = r"^[a-z][a-z0-9-]{0,39}$"

_INVALID_NAME = get_error_message("OMEGA_DEPLOYMENT_OBSERVE_INVALID_NAME")

RUN_EVENTS_ORG_RATE_SETTING = "TRACER_OMEGA_RUN_EVENTS_ORG_THROTTLE_RATE"
RUN_EVENTS_KEY_RATE_SETTING = "TRACER_OMEGA_RUN_EVENTS_KEY_THROTTLE_RATE"


class OmegaRunEventsThrottle(PublicQueryThrottle):
    """The run-notice intake: one window per organization and one per API key, of their own."""

    scope_name = "tracer_omega_run_events"
    org_rate = (RUN_EVENTS_ORG_RATE_SETTING, "600/min")
    key_rate = (RUN_EVENTS_KEY_RATE_SETTING, "300/min")


class OmegaRunEventOutcomesThrottle(OmegaRunEventsThrottle):
    """The outcome read: the intake's rates, in windows of its own, so reads never use up the intake's."""

    scope_name = "tracer_omega_run_event_outcomes"


class OmegaDeploymentObserveRequestSerializer(StrictInputSerializer):
    name = serializers.RegexField(
        regex=DEPLOYMENT_NAME_PATTERN,
        max_length=40,
        error_messages={
            "invalid": _INVALID_NAME,
            "max_length": _INVALID_NAME,
            "blank": _INVALID_NAME,
            "required": _INVALID_NAME,
            "null": _INVALID_NAME,
        },
    )


class OmegaDeploymentObserveAlertSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=[ERRORS_SPIKE, DAILY_TOKENS])
    name = serializers.CharField()
    metricType = serializers.CharField()
    thresholdType = serializers.CharField()
    # Null when the level is unset, or when it is not a finite number; then the
    # answer adds <level>ThresholdLabel with its words (``_thresholds``). That key
    # is not declared, so the generated clients and a finite alert stay the same.
    criticalThreshold = serializers.FloatField(allow_null=True)
    warningThreshold = serializers.FloatField(allow_null=True)
    alertFrequencyMinutes = serializers.IntegerField(min_value=1)
    isMuted = serializers.BooleanField()


class OmegaDeploymentObserveUpgradeCtaSerializer(serializers.Serializer):
    text = serializers.CharField()
    plan = serializers.CharField()


class OmegaDeploymentObserveAlertsDeferredSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    needed = serializers.IntegerField(min_value=1)
    limit = serializers.IntegerField(allow_null=True)
    currentUsage = serializers.IntegerField(min_value=0)
    upgradeCta = OmegaDeploymentObserveUpgradeCtaSerializer(allow_null=True)


class OmegaDeploymentObserveResultSerializer(serializers.Serializer):
    projectId = serializers.UUIDField()
    projectName = serializers.CharField(max_length=255)
    alerts = OmegaDeploymentObserveAlertSerializer(many=True)
    # Null once the defaults exist (or were set up and later removed by the user).
    alertsDeferred = OmegaDeploymentObserveAlertsDeferredSerializer(allow_null=True)


class OmegaDeploymentObserveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = OmegaDeploymentObserveResultSerializer()


def _deferred(deferred: AlertsDeferred | None) -> dict | None:
    if deferred is None:
        return None
    cta = deferred.upgrade_cta
    return {
        "code": deferred.code,
        "message": deferred.message,
        "needed": deferred.needed,
        "limit": deferred.limit,
        "currentUsage": deferred.current_usage,
        "upgradeCta": (
            {"text": cta.get("text"), "plan": cta.get("plan")} if cta else None
        ),
    }


def _threshold_words(value) -> str | None:
    fn = getattr(_monitor_serializers, "threshold_words", None)
    if fn is not None:
        result = fn(value)
        return str(result) if result is not None else None
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "-Infinity" if value < 0 else "Infinity"
    return None


def _thresholds(monitor) -> dict:
    """The alert's critical and warning levels. Strict JSON has no token for
    Infinity or NaN, so such a level is sent as null with its words in
    ``<level>ThresholdLabel``, as the alert answers do; a finite one is unchanged."""
    answer = {}
    for key, value in (
        ("criticalThreshold", monitor.critical_threshold_value),
        ("warningThreshold", monitor.warning_threshold_value),
    ):
        words = _threshold_words(value)
        answer[key] = value if words is None else None
        if words is not None:
            answer[f"{key}Label"] = words
    return answer


def _result(target: ObserveTarget) -> dict:
    return {
        "projectId": str(target.project.id),
        "projectName": target.project.name,
        "alerts": [
            {
                "id": str(monitor.id),
                "kind": kind,
                "name": monitor.name,
                "metricType": monitor.metric_type,
                "thresholdType": monitor.threshold_type,
                **_thresholds(monitor),
                "alertFrequencyMinutes": monitor.alert_frequency,
                "isMuted": monitor.is_mute,
            }
            for kind, monitor in target.alerts
        ],
        "alertsDeferred": _deferred(target.alerts_deferred),
    }


class DeploymentsRolloutWall(APIView):
    """Signed in first; then the Deployments rollout wall (404 for an org not admitted).

    Base class for every route of the Deployments tab, so they share one check."""

    permission_classes = (IsAuthenticated,)

    def check_permissions(self, request):
        super().check_permissions(request)
        require_product(rollout_products.DEPLOYMENTS, request)


_ADMIN_OBSERVE_LINK_ROLES = frozenset(
    {OrganizationRoles.OWNER, OrganizationRoles.ADMIN}
)


def _is_ee_service_request(request) -> bool:
    """Return True when the request carries Omega EE's internal service token and expected-org header."""
    from django.conf import settings as django_settings

    configured_token = (
        getattr(django_settings, "OMEGA_EE_INTERNAL_TOKEN", "")
        if getattr(django_settings, "configured", False)
        else ""
    )
    expected_token = (
        os.getenv("OMEGA_EE_INTERNAL_TOKEN") or configured_token or ""
    ).strip()
    if not expected_token:
        return False
    provided = (
        request.headers.get("X-Omega-Service-Token")
        or request.headers.get("X-FI-Service-Token")
        or ""
    ).strip()
    if not provided or not hmac.compare_digest(provided, expected_token):
        return False
    return bool((request.headers.get(EXPECTED_ORGANIZATION_HEADER) or "").strip())


class OmegaDeploymentObserveView(DeploymentsRolloutWall):
    """Get or create the Observe project and default monitors for one workspace deployment."""

    _gm = GeneralMethods()

    @validated_request(
        OmegaDeploymentObserveRequestSerializer,
        responses={
            200: OmegaDeploymentObserveResponseSerializer,
            400: ApiErrorResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            409: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
        operation_id="tracer_omega_deployments_observe_create",
        operation_description=(
            "Get or create the Observe project and default monitors for one "
            "workspace deployment."
        ),
    )
    def post(self, request, deployment_id):
        refuse_support_session(request)
        if not DEPLOYMENT_ID_PATTERN.match(deployment_id):
            return self._gm.bad_request(
                get_error_message("OMEGA_DEPLOYMENT_OBSERVE_INVALID_ID")
            )
        workspace = getattr(request, "workspace", None)
        if workspace is None:
            return self._gm.bad_request(
                get_error_message("OMEGA_DEPLOYMENT_OBSERVE_WORKSPACE_REQUIRED")
            )
        if not expected_organization_matches(request, workspace):
            logger.info(
                "omega_deployment_observe_refused",
                reason="organization_mismatch",
                ee_deployment_id=deployment_id,
                workspace_id=str(workspace.id),
            )
            return self._gm.not_found(get_error_message(DeploymentNotInWorkspace.code))
        if not _is_ee_service_request(request):
            org_role = resolve_org_role(request.user, workspace.organization)
            if org_role not in _ADMIN_OBSERVE_LINK_ROLES:
                logger.info(
                    "omega_deployment_observe_refused",
                    reason="admin_role_required",
                    ee_deployment_id=deployment_id,
                    workspace_id=str(workspace.id),
                )
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )
            try:
                verify_deployment_workspace_ownership(
                    deployment_id=deployment_id,
                    organization_id=str(workspace.organization_id),
                    workspace_id=str(workspace.id),
                )
            except DeploymentOwnershipError as refusal:
                logger.info(
                    "omega_deployment_observe_refused",
                    reason=refusal.code,
                    ee_deployment_id=deployment_id,
                    workspace_id=str(workspace.id),
                )
                if refusal.status_code in (403, 404):
                    return self._gm.not_found(
                        get_error_message(DeploymentNotInWorkspace.code)
                    )
                if refusal.status_code == 400:
                    return self._gm.bad_request(str(refusal))
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE, str(refusal)
                )
        try:
            target = ensure_observe_link(
                organization=workspace.organization,
                workspace=workspace,
                user=request.user,
                ee_deployment_id=deployment_id,
                deployment_name=request.validated_data["name"],
            )
        except DeploymentNotInWorkspace as refusal:
            logger.info(
                "omega_deployment_observe_refused",
                reason="linked_in_another_workspace",
                ee_deployment_id=deployment_id,
                workspace_id=str(workspace.id),
            )
            return self._gm.not_found(refusal.message)
        except ProjectNameTaken as refusal:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, refusal.message
            )
        except Exception:
            # Fail closed with the reason logged: nothing was committed (one transaction).
            logger.exception(
                "omega_deployment_observe_failed", ee_deployment_id=deployment_id
            )
            return self._gm.internal_server_error_response(
                get_error_message("OMEGA_DEPLOYMENT_OBSERVE_FAILED")
            )
        return self._gm.success_response(_result(target))


def _notice_ids(request) -> list[str] | None:
    """The distinct, canonical UUIDv7 ``notice_id`` values (1 to 50), else None."""
    raw = request.query_params.getlist("notice_id")
    ids: list[str] = []
    for value in raw:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError, TypeError):
            return None
        if parsed.version != 7 or parsed.variant != uuid.RFC_4122:
            return None
        canonical = str(parsed)
        if canonical not in ids:
            ids.append(canonical)
    if not ids or len(ids) > MAX_NOTICES:
        return None
    return ids


class OmegaRunEventOutcomesView(DeploymentsRolloutWall):
    """Webhook delivery outcome of each run notice of one linked deployment."""

    throttle_classes = [OmegaRunEventOutcomesThrottle]
    _gm = GeneralMethods()

    def get(self, request, deployment_id):
        workspace = getattr(request, "workspace", None)
        if workspace is None or not DEPLOYMENT_ID_PATTERN.match(deployment_id):
            return self._gm.not_found("Deployment not found.")
        link = OmegaDeploymentObserveLink.no_workspace_objects.filter(
            organization=workspace.organization,
            workspace=workspace,
            kind=ObserveLinkKind.DEPLOYMENT,
            ee_deployment_id=deployment_id,
            deleted=False,
        ).first()
        if link is None:
            return self._gm.not_found("Deployment not found.")
        notice_ids = _notice_ids(request)
        if notice_ids is None:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                f"notice_id must be 1 to {MAX_NOTICES} distinct UUIDv7 values.",
                code="invalid_field",
            )
        logger.info(
            "omega_run_event_outcomes",
            ee_deployment_id=deployment_id,
            notice_count=len(notice_ids),
        )
        return Response(
            {
                "results": run_event_outcomes(
                    link.organization_id, link.workspace_id, deployment_id, notice_ids
                )
            }
        )


urlpatterns = [
    path(
        "omega/deployments/<str:deployment_id>/run-events/outcomes/",
        OmegaRunEventOutcomesView.as_view(),
        name="omega-deployment-run-event-outcomes",
    ),
    path(
        "omega/deployments/<str:deployment_id>/observe/",
        OmegaDeploymentObserveView.as_view(),
        name="omega-deployment-observe",
    ),
]
