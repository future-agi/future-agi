"""GET /agentcc/console-models/: the Console's model list for the request's org."""

from uuid import UUID

import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services.console_models import (
    ConsoleModelsUnavailable,
    list_console_models,
)
from agentcc.services.console_models_attestation import (
    AttestationUnavailable,
    issue_attestation,
)
from agentcc.services.console_session import signed_in_for_console
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

UNAVAILABLE_MESSAGE = "The model list is temporarily unavailable. Please retry."


def _selected(request, header, actual):
    value = request.headers.get(header)
    if value is None:
        return True
    try:
        return UUID(value) == UUID(str(actual))
    except (TypeError, ValueError, AttributeError):
        return False


def _attestation(request, organization, workspace, models):
    if workspace is None or not signed_in_for_console(request):
        return None
    # The app asks the same before the permission to run one of them, which is a POST.
    if not request.user.can_write_to_workspace(workspace):
        return None
    if not (
        _selected(request, "X-Organization-Id", organization.pk)
        and _selected(request, "X-Workspace-Id", workspace.pk)
    ):
        return None
    try:
        return issue_attestation(
            models,
            subject=str(request.user.pk),
            organization_id=str(organization.pk),
            workspace_id=str(workspace.pk),
        )
    except AttestationUnavailable:
        logger.warning(
            "console_models_attestation_unavailable", org_id=str(organization.pk)
        )
        return None


class _ConsoleModelsResultSerializer(serializers.Serializer):
    sources = serializers.DictField()
    models = serializers.ListField(child=serializers.JSONField())
    total = serializers.IntegerField()
    truncated = serializers.BooleanField()
    attestation = serializers.JSONField(allow_null=True)


class ConsoleModelsResponseSerializer(serializers.Serializer):
    """The success_response() envelope this view answers (HTTP 200)."""

    status = serializers.BooleanField(default=True)
    result = _ConsoleModelsResultSerializer()


class ConsoleModelsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        operation_description="The org's Console model list.",
        responses={
            200: ConsoleModelsResponseSerializer,
            400: AgentccErrorResponseSerializer,
            502: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
    )
    def get(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            response = self._gm.bad_request("No organization on the request")
        else:
            workspace = getattr(request, "workspace", None)
            try:
                result = dict(list_console_models(org, workspace, user=request.user))
                result["attestation"] = _attestation(
                    request, org, workspace, result["models"]
                )
                response = self._gm.success_response(result)
            except ConsoleModelsUnavailable as error:
                response = self._gm.custom_error_response(
                    error.status, UNAVAILABLE_MESSAGE, code="console_models_unavailable"
                )
        response["Cache-Control"] = "no-store"
        return response
