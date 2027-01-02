"""Catalog MCP OAuth app configuration and SSRF-safe discovery endpoints."""

from __future__ import annotations

from rest_framework import serializers
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_mcp_oauth_app as apps
from agentcc.services import mcp_credentials as vault
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.connector_oauth_discovery import ConnectRefused
from agentcc.services.routing_key_rules import with_rejection_param
from agentcc.views.connector_oauth_clients import SealedSecretField
from agentcc.views.mcp_probe import MCPProbeOrgThrottle
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

ERRORS = {
    400: AgentccErrorResponseSerializer,
    403: AgentccErrorResponseSerializer,
    404: AgentccErrorResponseSerializer,
    409: AgentccErrorResponseSerializer,
    429: AgentccErrorResponseSerializer,
    502: AgentccErrorResponseSerializer,
    503: AgentccErrorResponseSerializer,
}


def _normalize_provider_alias(attrs: dict[str, object]) -> dict[str, object]:
    provider = attrs.pop("provider", None)
    provider_id = attrs.get("provider_id")
    if provider is not None:
        if provider_id is not None and provider_id != provider:
            raise serializers.ValidationError(
                {"provider": "Conflicting provider and provider_id values."}
            )
        attrs["provider_id"] = provider
    return attrs


class MCPOAuthDiscoveryRequestSerializer(serializers.Serializer):
    provider_id = serializers.CharField(max_length=64, required=False)
    provider = serializers.CharField(max_length=64, required=False)
    discovery_url = serializers.CharField(
        max_length=vault.URL_MAX_LENGTH, required=False, allow_blank=True
    )
    url_variables = serializers.DictField(
        child=serializers.CharField(max_length=128),
        required=False,
        default=dict,
    )

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        return _normalize_provider_alias(attrs)


class MCPOAuthAppRequestSerializer(serializers.Serializer):
    provider_id = serializers.CharField(max_length=64, required=False)
    provider = serializers.CharField(max_length=64, required=False)
    discovery_url = serializers.CharField(
        max_length=vault.URL_MAX_LENGTH, required=False, allow_blank=True
    )
    mode = serializers.ChoiceField(choices=["shared", "per_user"])
    registration = serializers.ChoiceField(choices=["dcr", "manual"])
    url_variables = serializers.DictField(
        child=serializers.CharField(max_length=128),
        required=False,
        default=dict,
    )
    client_id = serializers.CharField(
        max_length=vault.URL_MAX_LENGTH, trim_whitespace=False, required=False
    )
    client_secret = SealedSecretField(required=False)
    confirm_registration = serializers.BooleanField(required=False)
    registration_host = serializers.CharField(max_length=255, required=False)

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        attrs = _normalize_provider_alias(attrs)
        present = bool(attrs.get("client_id")) or bool(attrs.get("client_secret"))
        if attrs["registration"] == "manual" and not (
            attrs.get("client_id") and attrs.get("client_secret")
        ):
            raise serializers.ValidationError(
                "Manual registration requires both client_id and client_secret."
            )
        if attrs["registration"] == "dcr" and present:
            raise serializers.ValidationError(
                "Dynamic registration takes no manual client credentials."
            )
        if attrs["registration"] == "dcr" and (
            not attrs.get("registration_host")
            or attrs.get("confirm_registration") is False
        ):
            raise serializers.ValidationError(
                "Dynamic registration requires confirming registration_host."
            )
        return attrs


class MCPOAuthConfigurationSerializer(serializers.Serializer):
    configured = serializers.BooleanField()
    mode = serializers.ChoiceField(choices=["shared", "per_user"])
    registration = serializers.ChoiceField(choices=["dcr", "manual"])
    app_registration_off = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether vendors that would register Future AGI by themselves may "
            "not do so on this deployment, so that the app needs the "
            "organization's own OAuth app."
        ),
    )
    has_secret = serializers.BooleanField()
    discovery_url = serializers.CharField()
    redirect_uri = serializers.CharField()
    version = serializers.IntegerField(required=False)
    gateway_synced = serializers.BooleanField(required=False)
    mcp_enabled = serializers.BooleanField(required=False)
    mcp_turned_on = serializers.BooleanField(required=False)


class MCPOAuthConfigurationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = MCPOAuthConfigurationSerializer()


class MCPOAuthDiscoverySerializer(serializers.Serializer):
    issuer = serializers.CharField()
    dcr_supported = serializers.BooleanField()
    pkce_s256 = serializers.BooleanField()
    redirect_uri = serializers.CharField()
    registration_host = serializers.CharField(allow_null=True, required=False)


class MCPOAuthDiscoveryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = MCPOAuthDiscoverySerializer()


class _OAuthAppBaseView(APIView):
    permission_classes = [IsAuthenticated]
    gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method != "GET":
            permissions.append(IsOrgGatewayAdmin())
        # Configuring an app stores the organization's OAuth client, and
        # discovery calls out to the provider: neither is open to support.
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_throttles(self):
        return [MCPProbeOrgThrottle()] if self.request.method == "POST" else []

    def call(self, request, operation, *args, created: bool = False):
        org = getattr(request, "organization", None)
        if org is None:
            return self.gm.bad_request("Organization context is required")
        try:
            result = operation(*args)
        except ConnectRefused as error:
            return self.gm.custom_error_response(
                error.status, str(error), code=error.code
            )
        except catalog.ConnectorCatalogError as error:
            status_code = 400
            if isinstance(error, catalog.ConnectorNotFound):
                status_code = 404
            elif isinstance(error, catalog.ConnectorForbidden):
                status_code = 403
            elif isinstance(error, catalog.ConnectorConflict):
                status_code = 409
            elif isinstance(error, catalog.CatalogUnavailable):
                status_code = 503
            return with_rejection_param(
                self.gm.custom_error_response(status_code, str(error), code=error.code),
                error,
            )
        except (vault.MCPCredentialError, OrgConfigRejected):
            return self.gm.custom_error_response(
                400,
                "OAuth configuration was refused. Check the client and server settings.",
                code="oauth_configuration_refused",
            )
        response = self.gm.success_response(result, status=201 if created else 200)
        response["Cache-Control"] = "no-store"
        return response


class MCPOAuthAppView(_OAuthAppBaseView):
    @validated_request(
        responses={200: MCPOAuthConfigurationResponseSerializer, **ERRORS}
    )
    def get(self, request, app_id: str):
        return self.call(
            request,
            apps.configuration,
            getattr(request, "organization", None),
            app_id,
        )

    @validated_request(
        request_serializer=MCPOAuthAppRequestSerializer,
        responses={201: MCPOAuthConfigurationResponseSerializer, **ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, app_id: str):
        return self.call(
            request,
            apps.configure,
            getattr(request, "organization", None),
            app_id,
            request.validated_data,
            request.user,
            created=True,
        )


class MCPOAuthDiscoveryView(_OAuthAppBaseView):
    @validated_request(
        request_serializer=MCPOAuthDiscoveryRequestSerializer,
        responses={200: MCPOAuthDiscoveryResponseSerializer, **ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, app_id: str):
        return self.call(request, apps.test_discovery, app_id, request.validated_data)
