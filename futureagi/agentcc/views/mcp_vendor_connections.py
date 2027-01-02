"""Member-scoped partner connections, opt-in and hidden (404) while disabled."""

from __future__ import annotations

from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseNotFound,
    HttpResponseRedirect,
)
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.mcp_personal_auth import IsIndividualPrincipal, is_individual_member
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_vendor import AgentccMCPVendorBinding as Binding
from agentcc.models.mcp_vendor import AgentccMCPVendorConnection as Connection
from agentcc.permissions import RefusesSupportWritesMixin, is_gateway_admin
from agentcc.serializers.contracts import AgentccEmptyRequestSerializer
from agentcc.serializers.mcp_vendor import (
    VendorBindingDisabledResponse,
    VendorBindingDisableRequest,
    VendorBindingRequest,
    VendorBindingResponse,
    VendorConnectionResponse,
    VendorConnectionSelector,
    VendorConnectionsListResponse,
    VendorConnectRequest,
    VendorConnectResponse,
    VendorErrorResponse,
)
from agentcc.services import mcp_vendor_connections as lifecycle
from agentcc.services.mcp_vendor_credentials import EndUserIdentity, enabled
from agentcc.services.mcp_vendor_http import VendorUnavailable
from tfc.utils.api_contracts import validated_request

_VENDOR_ERRORS = {
    400: VendorErrorResponse,
    403: VendorErrorResponse,
    404: VendorErrorResponse,
    409: VendorErrorResponse,
    503: VendorErrorResponse,
}


class VendorView(RefusesSupportWritesMixin, APIView):
    """Base view enforcing opt-in feature flag, active org membership, and no-store headers."""

    permission_classes = [IsAuthenticated, IsIndividualPrincipal]

    def initial(self, request: Request, *args: object, **kwargs: object) -> None:
        if not enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)
        if not is_individual_member(
            request.user, getattr(request, "organization", None), allow_legacy=False
        ):
            raise PermissionDenied("An active organization membership is required.")

    def finalize_response(
        self, request: Request, response: Response, *args: object, **kwargs: object
    ) -> Response:
        final = super().finalize_response(request, response, *args, **kwargs)
        final["Cache-Control"] = "no-store"
        final["Referrer-Policy"] = "no-referrer"
        return final


class VendorBindingsView(VendorView):
    @validated_request(
        request_serializer=VendorBindingRequest,
        responses={201: VendorBindingResponse, **_VENDOR_ERRORS},
        reject_unknown_fields=True,
        operation_description="Create an MCP partner vendor binding for an org server.",
    )
    def post(self, request: Request) -> Response:
        if not is_gateway_admin(request):
            raise PermissionDenied()
        org = getattr(request, "organization", None)
        if org is None:
            raise PermissionDenied()
        data = dict(request.validated_data)
        entry = lifecycle.server_entry(org.pk, str(data["server_id"])) or {}
        config = entry.get("credential")
        if not isinstance(config, dict) or (
            config.get("mode") != "vendor_end_user"
            or config.get("vendor") != data["vendor"]
        ):
            return Response({"error": "vendor_server_required"}, status=409)
        credential = AgentccMCPCredential.objects.filter(
            pk=data.pop("credential_id"),
            organization=org,
            server_id=data["server_id"],
            scope="shared",
            status="active",
        ).first()
        if credential is None:
            raise NotFound()
        try:
            with transaction.atomic():
                row = Binding.objects.create(
                    organization=org, credential=credential, **data
                )
        except (ValidationError, IntegrityError):
            return Response({"error": "binding_conflict"}, status=409)
        return Response(
            {
                "id": str(row.pk),
                "server_id": row.server_id,
                "vendor": row.vendor,
                "enabled": row.enabled,
            },
            status=201,
        )


class VendorBindingDetailView(VendorView):
    def _row(self, request: Request, binding_id: UUID) -> Binding:
        if not is_gateway_admin(request):
            raise PermissionDenied()
        org = getattr(request, "organization", None)
        if org is None:
            raise NotFound()
        row = Binding.objects.filter(pk=binding_id, organization=org).first()
        if row is None:
            raise NotFound()
        return row

    @validated_request(
        request_serializer=VendorBindingDisableRequest,
        responses={200: VendorBindingDisabledResponse, **_VENDOR_ERRORS},
        reject_unknown_fields=True,
        validation_error_response=lambda errors: Response(
            {"error": "disable_only"}, status=400
        ),
        operation_description="Disable an MCP partner vendor binding.",
    )
    def patch(self, request: Request, binding_id: UUID) -> Response:
        row = self._row(request, binding_id)
        if request.validated_data != {"enabled": False}:
            return Response({"error": "disable_only"}, status=400)
        lifecycle.disable_binding(row.pk)
        return Response({"id": str(row.pk), "enabled": False})

    @validated_request(
        responses={204: AgentccEmptyRequestSerializer, **_VENDOR_ERRORS},
        operation_description="Disable and delete a cleaned-up MCP partner vendor binding.",
    )
    def delete(self, request: Request, binding_id: UUID) -> Response:
        row = self._row(request, binding_id)
        try:
            lifecycle.disable_binding(row.pk, delete=True)
        except lifecycle.ConnectionRefused as error:
            return Response({"error": error.code}, status=error.status)
        return Response(status=204)


class VendorConnectionsView(VendorView):
    def _rows(self, request: Request) -> list[Connection]:
        org = getattr(request, "organization", None)
        if org is None:
            return []
        data = dict(getattr(request, "validated_query_data", {}))
        rows = Connection.objects.select_related("binding").filter(
            binding__organization=org
        )
        if not is_gateway_admin(request):
            if data.get("user_id") and data["user_id"] != request.user.pk:
                raise PermissionDenied()
            if request.user.pk is None:
                return []
            rows = rows.filter(user_id=request.user.pk, source="member")
        elif data.get("user_id"):
            rows = rows.filter(user_id=data["user_id"])
        if data.get("server_id"):
            rows = rows.filter(binding__server_id=data["server_id"])
        if data.get("connection_id"):
            rows = rows.filter(id=data["connection_id"])
        return list(rows.order_by("created_at")[:200])

    @validated_request(
        query_serializer=VendorConnectionSelector,
        responses={200: VendorConnectionsListResponse, **_VENDOR_ERRORS},
        operation_description="List partner vendor connections scoped to the caller or org.",
    )
    def get(self, request: Request) -> Response:
        return Response(
            {
                "connections": VendorConnectionResponse(
                    self._rows(request), many=True
                ).data
            }
        )

    @validated_request(
        query_serializer=VendorConnectionSelector,
        responses={200: VendorConnectionsListResponse, **_VENDOR_ERRORS},
        operation_description="Disconnect matching partner vendor connections.",
    )
    def delete(self, request: Request) -> Response:
        query = getattr(request, "validated_query_data", {})
        if not query.get("server_id") and not query.get("connection_id"):
            return Response({"error": "connection_selector_required"}, status=400)
        rows = [lifecycle.disconnect(row.pk) for row in self._rows(request)]
        return Response({"connections": VendorConnectionResponse(rows, many=True).data})


class VendorConnectView(VendorView):
    @validated_request(
        request_serializer=VendorConnectRequest,
        responses={200: VendorConnectResponse, **_VENDOR_ERRORS},
        reject_unknown_fields=True,
        operation_description="Start a partner vendor connect flow for an org server.",
    )
    def post(self, request: Request, server_id: str) -> Response:
        org = getattr(request, "organization", None)
        if org is None:
            raise PermissionDenied()
        data = dict(request.validated_data)
        binding = Binding.objects.filter(organization=org, server_id=server_id).first()
        if binding is None:
            raise NotFound()
        identity: EndUserIdentity = {"source": "member", "id": str(request.user.pk)}
        if data.get("asserted_id"):
            if not is_gateway_admin(request):
                raise PermissionDenied()
            identity = {"source": "asserted", "id": str(data["asserted_id"])}
        if data.get("binding"):
            opened = lifecycle.open_binding(str(data["binding"]))
            if identity["source"] != "member" or opened != {
                "org_id": str(org.pk),
                "server_id": server_id,
                "user_id": str(request.user.pk),
            }:
                raise PermissionDenied(
                    "The connect binding belongs to another identity."
                )
        try:
            url = lifecycle.start(binding.pk, identity)
        except lifecycle.ConnectionRefused as error:
            return Response({"error": error.code}, status=error.status)
        except VendorUnavailable:
            return Response({"error": "vendor_unavailable"}, status=503)
        return Response({"connect_url": url})


def vendor_connect_page(request: HttpRequest, server_id: str) -> HttpResponse:
    """Redirect browser connect entrypoints to the Console; returns 404 when disabled."""
    if not enabled():
        return HttpResponseNotFound()
    binding = request.GET.get("binding", "")
    response = HttpResponseRedirect(
        lifecycle.console_connect_url(
            server_id, binding if len(binding) <= 4096 else ""
        )
    )
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response
