"""Org-scoped MCP registry management. No gateway calls or remote probes."""

import re
from functools import wraps

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from drf_yasg import openapi
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.status import (
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_403_FORBIDDEN,
    HTTP_409_CONFLICT,
)
from rest_framework.views import APIView

from agentcc.models.mcp_registry import AgentccMCPRegistryEntry as RegistryEntry
from agentcc.permissions import IsOrgGatewayAdmin, RefusesSupportWritesMixin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.mcp_registry import (
    DEFAULT_TRANSPORT,
    STANDALONE_TRANSPORT,
    MCPRegistryCreateRequestSerializer,
    MCPRegistryDeleteResponseSerializer,
    MCPRegistryEntrySerializer,
    MCPRegistryListQuerySerializer,
    MCPRegistryListResponseSerializer,
    MCPRegistryPatchRequestSerializer,
    MCPRegistryResponseSerializer,
    manifest_remotes,
    manifest_transport,
)
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode, build_error_envelope
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination

_ERRORS = dict.fromkeys([400, 401, 403, 404], AgentccErrorResponseSerializer)
_WRITE_ERRORS = {**_ERRORS, 409: AgentccErrorResponseSerializer}
_ENTRY_ID = openapi.Parameter(
    "entry_id", openapi.IN_PATH, type=openapi.TYPE_INTEGER, required=True
)
_NOT_FOUND = "MCP registry entry not found."
_DETAIL_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_MANIFEST_FIELDS = {"name", "version", "description", "remote_url", "transport"}


class _OrganizationRequired(APIException):
    status_code = HTTP_400_BAD_REQUEST
    default_detail = "Organization context is required"


class _RegistryPagination(ExtendedPageNumberPagination):
    page_size = 50

    def get_page_size(self, request):
        return request.validated_query_data.get(
            self.page_size_query_param, self.page_size
        )

    def get_page_number(self, request, paginator):
        return request.validated_query_data.get(self.page_query_param, 1)


def _validation_error(errors):
    details = {
        key: messages
        for key, messages in errors.items()
        if _DETAIL_FIELD.fullmatch(key)
    }
    if len(details) != len(errors):
        details["unknown_fields"] = ["Unknown field."]
    body = build_error_envelope(
        "Invalid MCP registry request.", code=ApiErrorCode.INVALID, details=details
    )
    body.pop("attr", None)
    return Response(body, status=HTTP_400_BAD_REQUEST)


def _merge_manifest(server_json, data):
    fields = _MANIFEST_FIELDS & data.keys()
    if not fields:
        return server_json
    manifest = dict(server_json) if isinstance(server_json, dict) else {}
    for field in fields & {"name", "version", "description"}:
        if data[field]:
            manifest[field] = data[field]
        else:
            manifest.pop(field, None)
    if not fields & {"remote_url", "transport"}:
        return manifest

    remotes = list(manifest_remotes(manifest))
    remote = dict(remotes[0]) if remotes and isinstance(remotes[0], dict) else {}
    transport = data.get("transport", manifest_transport(manifest, remote))
    if "transport" in fields:
        remote["type"] = transport
    if "remote_url" in fields:
        if data["remote_url"]:
            remote["url"] = data["remote_url"]
            remote.setdefault("type", transport)
        else:
            remote.pop("url", None)

    manifest.pop(STANDALONE_TRANSPORT, None)
    # Store a transport preference without inventing an endpoint. Keep the
    # first slot if it still has other metadata or subsequent remotes exist.
    if len(remotes) <= 1 and not (remote.keys() - {"type"}):
        manifest.pop("remotes", None)
        if transport != DEFAULT_TRANSPORT:
            manifest[STANDALONE_TRANSPORT] = transport
    else:
        remotes[:1] = [remote]
        manifest["remotes"] = remotes
    return manifest


def _record_review(entry, status, actor):
    entry.review_status = status
    if status == RegistryEntry.ReviewStatus.PENDING:
        entry.reviewed_by = entry.reviewed_at = None
    else:
        entry.reviewed_by = actor
        entry.reviewed_at = timezone.now()


def _with_editable_entry(action):
    """Lock the org row and enforce visibility before checking the write body."""

    @wraps(action)
    def wrapped(view, request, entry_id):
        with transaction.atomic():
            entry = (
                RegistryEntry.objects.select_for_update()
                .filter(pk=entry_id, deleted=False, organization=request.organization)
                .first()
            )
            if entry is not None:
                return action(view, request, entry_id, entry=entry)
            if (
                view.visible_entries(request)
                .filter(pk=entry_id, organization__isnull=True)
                .exists()
            ):
                return view.gm.custom_error_response(
                    HTTP_403_FORBIDDEN,
                    "Mirror registry entries are read-only.",
                    code="mcp_registry_entry_read_only",
                )
            return view.gm.not_found(_NOT_FOUND)

    return wrapped


class _RegistryView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]
    write_methods = frozenset({"POST", "PATCH", "DELETE"})
    gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if (
            self.request.method in self.write_methods
            and getattr(self.request, "organization", None) is not None
        ):
            permissions.append(IsOrgGatewayAdmin())
        return permissions

    def check_permissions(self, request):
        super().check_permissions(request)
        organization = getattr(request, "organization", None)
        if organization is None:
            raise _OrganizationRequired()
        if request.method in self.write_methods:
            self.gateway_admin = (
                True  # IsOrgGatewayAdmin already admitted this request.
            )
        else:
            level = request.user.get_membership_level(organization)
            if level is None or level < Level.VIEWER:
                raise PermissionDenied("Organization membership is required.")
            self.gateway_admin = level >= Level.ADMIN

    def handle_exception(self, exc):
        if isinstance(exc, _OrganizationRequired):
            return self.gm.bad_request(str(exc.detail))
        return super().handle_exception(exc)

    def visible_entries(self, request):
        own = Q(organization=request.organization)
        approved = Q(review_status=RegistryEntry.ReviewStatus.APPROVED)
        if not self.gateway_admin:
            own &= approved
        return RegistryEntry.objects.filter(
            own | (Q(organization__isnull=True) & approved), deleted=False
        )

    def serialize(self, instance, *, many=False):
        return MCPRegistryEntrySerializer(
            instance, many=many, context={"gateway_admin": self.gateway_admin}
        ).data

    def conflict(self, name, version):
        return self.gm.custom_error_response(
            HTTP_409_CONFLICT,
            f"MCP registry entry {name}@{version} already exists.",
            code="mcp_registry_entry_exists",
        )


class MCPRegistryListView(_RegistryView):
    @validated_request(
        query_serializer=MCPRegistryListQuerySerializer,
        responses={200: MCPRegistryListResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
        validation_error_response=_validation_error,
    )
    def get(self, request):
        paginator = _RegistryPagination()
        entries = self.visible_entries(request).order_by("name", "version", "pk")
        page = paginator.paginate_queryset(entries, request, view=self)
        return paginator.get_paginated_response(self.serialize(page, many=True))

    @validated_request(
        request_serializer=MCPRegistryCreateRequestSerializer,
        responses={201: MCPRegistryResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        validation_error_response=_validation_error,
    )
    def post(self, request):
        data = request.validated_data
        key = {"name": data["name"], "version": data["version"]}
        try:
            with transaction.atomic():
                entry = (
                    RegistryEntry.objects.select_for_update()
                    .filter(organization=request.organization, **key)
                    .first()
                )
                if entry is None:
                    entry = RegistryEntry(organization=request.organization, **key)
                elif not entry.deleted:
                    return self.conflict(**key)
                entry.deleted = False
                entry.source = RegistryEntry.Source.ORG
                entry.probe = entry.upstream_updated_at = None
                entry.server_json = _merge_manifest({}, data)
                _record_review(entry, data["review_status"], request.user)
                entry.save()
        except IntegrityError:
            return self.conflict(**key)
        return self.gm.success_response(self.serialize(entry), status=HTTP_201_CREATED)


class MCPRegistryDetailView(_RegistryView):
    @validated_request(
        responses={200: MCPRegistryResponseSerializer, **_ERRORS},
        manual_parameters=[_ENTRY_ID],
    )
    def get(self, request, entry_id):
        entry = self.visible_entries(request).filter(pk=entry_id).first()
        if entry is None:
            return self.gm.not_found(_NOT_FOUND)
        return self.gm.success_response(self.serialize(entry))

    @_with_editable_entry
    @validated_request(
        request_serializer=MCPRegistryPatchRequestSerializer,
        responses={200: MCPRegistryResponseSerializer, **_WRITE_ERRORS},
        manual_parameters=[_ENTRY_ID],
        reject_unknown_fields=True,
        validation_error_response=_validation_error,
    )
    def patch(self, request, entry_id, *, entry):
        data = request.validated_data
        entry.name = data.get("name", entry.name)
        entry.version = data.get("version", entry.version)
        entry.server_json = _merge_manifest(entry.server_json, data)
        review_status = data.get("review_status", entry.review_status)
        if review_status != entry.review_status:
            _record_review(entry, review_status, request.user)
        try:
            # Roll back a uniqueness race to a savepoint before the outer
            # transaction releases its row lock.
            with transaction.atomic():
                entry.save()
        except IntegrityError:
            return self.conflict(entry.name, entry.version)
        return self.gm.success_response(self.serialize(entry))

    @_with_editable_entry
    @validated_request(
        responses={200: MCPRegistryDeleteResponseSerializer, **_ERRORS},
        manual_parameters=[_ENTRY_ID],
    )
    def delete(self, request, entry_id, *, entry):
        entry.deleted = True
        entry.save(update_fields=["deleted", "updated_at"])
        return self.gm.success_response({"deleted": True, "id": entry_id})
