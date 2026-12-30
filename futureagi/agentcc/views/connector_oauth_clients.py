"""Organization-managed OAuth client endpoints under /agentcc/connectors/oauth-clients/.

Every method (reads and writes) requires an org Owner or Admin
(``IsOrgGatewayAdmin``) and a resolved ``request.organization``. Writes also
refuse a session started by support (``RefusesSupportSession``). Client secrets
are write-only, sealed at serializer validation time, encrypted at rest with
Fernet in the vault, and never echoed in responses, logs, or errors.
"""

from __future__ import annotations

import structlog
from rest_framework import serializers
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.status import HTTP_201_CREATED, HTTP_404_NOT_FOUND
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import mcp_credentials as vault
from agentcc.services.connector_oauth_discovery import ConnectRefused
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination

logger = structlog.get_logger(__name__)

_ERRORS = {
    400: AgentccErrorResponseSerializer,
    403: AgentccErrorResponseSerializer,
    404: AgentccErrorResponseSerializer,
    409: AgentccErrorResponseSerializer,
}
_NOT_FOUND = "OAuth client not found."


class SealedSecretField(serializers.Field):
    """Wrap an incoming secret in ``vault.SealedSecret`` at validation time."""

    default_error_messages = {
        "invalid": "Must be a non-empty string.",
        "max_length": f"Must be at most {vault.MAX_SECRET_CHARS} characters.",
    }

    def __init__(self, *, required: bool = True, write_only: bool = True) -> None:
        super().__init__(required=required, write_only=write_only)

    def to_internal_value(self, data: object) -> vault.SealedSecret:
        if not isinstance(data, str) or not data:
            self.fail("invalid")
        if len(data) > vault.MAX_SECRET_CHARS:
            self.fail("max_length")
        return vault.SealedSecret(data)

    def to_representation(self, value: object) -> None:
        del value
        return None


class OAuthClientCreateRequestSerializer(serializers.Serializer):
    client_group = serializers.CharField(max_length=40, required=False)
    server_id = serializers.CharField(max_length=64, required=False)
    client_id = serializers.CharField(
        max_length=vault.URL_MAX_LENGTH, trim_whitespace=False
    )
    client_secret = SealedSecretField()
    label = serializers.CharField(  # type: ignore[assignment]  # DRF serializer field shadows Field.label
        max_length=255, required=False, allow_blank=True, default=""
    )

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        if ("client_group" in attrs) == ("server_id" in attrs):
            raise serializers.ValidationError("Send one of client_group and server_id.")
        return attrs


class OAuthClientRotateRequestSerializer(serializers.Serializer):
    client_secret = SealedSecretField()


class OAuthClientListQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, required=False)
    limit = serializers.IntegerField(min_value=1, max_value=200, required=False)


class OAuthClientSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    client_group = serializers.CharField(allow_null=True)
    server_id = serializers.CharField(allow_null=True)
    client_id = serializers.CharField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # DRF serializer field shadows Field.label
    status = serializers.CharField()
    version = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    rotated_at = serializers.DateTimeField(allow_null=True)
    has_secret = serializers.BooleanField()


class OAuthClientResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OAuthClientSerializer()


class OAuthClientListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = OAuthClientSerializer(many=True)


class _ClientPagination(ExtendedPageNumberPagination):
    page_size = 50
    max_page_size = 200


class _OAuthClientView(APIView):
    """Base view enforcing org admin auth and strict org scoping."""

    permission_classes = [IsAuthenticated, IsOrgGatewayAdmin]
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def _client(self, request, credential_id):
        org = getattr(request, "organization", None)
        if org is None:
            return None
        return vault.oauth_client_for_org(org, credential_id)

    def _refused(self, error: Exception):
        if isinstance(error, ConnectRefused):
            return self._gm.custom_error_response(
                error.status, str(error), code=error.code
            )
        if isinstance(error, vault.MCPServerNotFound):
            return self._gm.custom_error_response(
                HTTP_404_NOT_FOUND, str(error), code=error.code
            )
        if isinstance(error, vault.OrgOAuthClientExists):
            return self._gm.custom_error_response(409, str(error), code=error.code)
        code = getattr(error, "code", "invalid_connector_oauth_client")
        return self._gm.custom_error_response(400, str(error), code=code)

    def _described(self, row, status: int | None = None):
        result = vault.describe_oauth_client(row)
        if status is None:
            response = self._gm.success_response(result)
        else:
            response = self._gm.success_response(result, status=status)
        response["Cache-Control"] = "no-store"
        return response


class OAuthClientListView(_OAuthClientView):
    @validated_request(
        query_serializer=OAuthClientListQuerySerializer,
        responses={200: OAuthClientListResponseSerializer, **_ERRORS},
        request_methods=["GET"],
        reject_unknown_fields=True,
    )
    def get(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        paginator = _ClientPagination()
        rows = vault.oauth_clients_queryset_for_org(org)
        page = paginator.paginate_queryset(rows, request, view=self)
        response = paginator.get_paginated_response(
            [vault.describe_oauth_client(row) for row in (page or [])]
        )
        response["Cache-Control"] = "no-store"
        return response

    @validated_request(
        request_serializer=OAuthClientCreateRequestSerializer,
        responses={201: OAuthClientResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        data = request.validated_data
        try:
            row = vault.create_oauth_client(
                org,
                client_group=data.get("client_group"),
                server_id=data.get("server_id"),
                client_id=data["client_id"],
                client_secret=data["client_secret"],
                actor=request.user,
                label=data.get("label", ""),
            )
        except (vault.MCPCredentialError, ConnectRefused) as exc:
            return self._refused(exc)
        return self._described(row, status=HTTP_201_CREATED)


class OAuthClientDetailView(_OAuthClientView):
    @validated_request(
        responses={200: OAuthClientResponseSerializer, **_ERRORS},
        request_methods=["GET"],
    )
    def get(self, request, credential_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        row = self._client(request, credential_id)
        if row is None:
            return self._gm.not_found(_NOT_FOUND)
        return self._described(row)

    @validated_request(
        responses={200: OAuthClientResponseSerializer, **_ERRORS},
        request_methods=["DELETE"],
    )
    def delete(self, request, credential_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        row = self._client(request, credential_id)
        if row is None:
            return self._gm.not_found(_NOT_FOUND)
        try:
            revoked = vault.revoke_oauth_client(row, request.user)
        except (vault.MCPCredentialError, ConnectRefused) as exc:
            return self._refused(exc)
        return self._described(revoked)


class OAuthClientRotateView(_OAuthClientView):
    @validated_request(
        request_serializer=OAuthClientRotateRequestSerializer,
        responses={200: OAuthClientResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, credential_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        row = self._client(request, credential_id)
        if row is None:
            return self._gm.not_found(_NOT_FOUND)
        try:
            rotated = vault.rotate_oauth_client(
                row, request.validated_data["client_secret"], request.user
            )
        except (vault.MCPCredentialError, ConnectRefused) as exc:
            return self._refused(exc)
        return self._described(rotated)
