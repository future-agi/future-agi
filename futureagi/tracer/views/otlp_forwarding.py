from django.core.cache import cache
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from integrations.permissions import can_manage_integrations
from integrations.services.credentials import CredentialManager
from integrations.services.outbound import url_destination_key
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.general_methods import GeneralMethods
from tracer.models.otlp_forwarding import ProjectOtlpForwarding
from tracer.serializers.otlp_forwarding import (
    OtlpForwardingReadSerializer,
    OtlpForwardingTestResultSerializer,
    OtlpForwardingWriteSerializer,
)
from tracer.services.otlp_forwarding import (
    TEST_PING_LIMIT,
    TEST_PING_WINDOW_SECONDS,
    send_test_span,
)
from tracer.utils.workspace_scope import project_queryset_for_request

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404, 429), ApiErrorResponseSerializer)


def _project(request, project_id):
    return get_object_or_404(project_queryset_for_request(request), pk=project_id)


OTLP_ADMIN_MESSAGE = (
    "Only an organization Owner or Admin, or an Admin of this workspace, "
    "can change, remove or test where this project's spans are forwarded."
)

OTLP_DESTINATION_CHANGE_NEEDS_HEADERS_MESSAGE = (
    "Re-enter the headers, or clear the saved headers, to change the endpoint URL."
)


def _admin_project(request, project_id):
    """The project, and a 403 response unless the user may change where its
    spans go: the forwarding destination receives every future span."""
    project = _project(request, project_id)
    if not can_manage_integrations(
        request.user, project.organization, project.workspace
    ):
        return project, GeneralMethods().forbidden_response(OTLP_ADMIN_MESSAGE)
    return project, None


class CanManageOtlpForwarding(BasePermission):
    """Writes need an organization Owner or Admin, or an Admin of the project's
    workspace. DRF checks permissions before the view's request body is
    validated, so a refused user never triggers the destination's DNS
    resolution or learns the SSRF policy from a 400."""

    message = OTLP_ADMIN_MESSAGE

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        project = (
            project_queryset_for_request(request)
            .filter(pk=view.kwargs.get("project_id"))
            .select_related("organization", "workspace")
            .first()
        )
        if project is None:
            # Not found before the body is validated, so neither a 400 nor a
            # 403 tells a caller that a project exists outside its scope.
            raise Http404
        return can_manage_integrations(
            request.user, project.organization, project.workspace
        )


def _audit(request, project, change, config=None):
    """An audit row with the change kind and flags only: never the
    destination URL or any header name or value."""
    AuditLog.objects.create(
        organization_id=project.organization_id,
        actor=request.user if request.user.is_authenticated else None,
        action=AuditAction.OTLP_FORWARDING_CHANGED,
        scope=AuditScope.WORKSPACE,
        target_id=project.id,
        metadata={
            "change": change,
            "project_id": str(project.id),
            "workspace_id": (
                str(project.workspace_id) if project.workspace_id else None
            ),
            "enabled": bool(config.enabled) if config is not None else False,
            "has_headers": bool(config.headers_encrypted)
            if config is not None
            else False,
        },
    )


def _config(project):
    return ProjectOtlpForwarding.objects.filter(project=project).first()


def _read(config):
    if config is None:
        return {
            "endpoint_url": "",
            "enabled": False,
            "sampling_ratio": 1.0,
            "has_headers": False,
        }
    return {
        "endpoint_url": config.endpoint_url,
        "enabled": config.enabled,
        "sampling_ratio": config.sampling_ratio,
        "has_headers": bool(config.headers_encrypted),
    }


class ProjectOtlpForwardingView(APIView):
    permission_classes = [IsAuthenticated, CanManageOtlpForwarding]

    @validated_request(responses={200: OtlpForwardingReadSerializer, **ERROR_RESPONSES})
    def get(self, request, project_id):
        return Response(_read(_config(_project(request, project_id))))

    @validated_request(
        request_serializer=OtlpForwardingWriteSerializer,
        responses={200: OtlpForwardingReadSerializer, **ERROR_RESPONSES},
    )
    def put(self, request, project_id):
        project, denied = _admin_project(request, project_id)
        if denied is not None:
            return denied
        data = request.validated_data
        with transaction.atomic():
            config = (
                ProjectOtlpForwarding.all_objects.select_for_update()
                .filter(project=project)
                .first()
            )
            if config is None:
                config = ProjectOtlpForwarding(project=project)
            elif config.deleted:
                # GET never shows a soft-deleted row; do not revive its headers.
                config.headers_encrypted = None
            if (
                config.headers_encrypted
                and "headers" not in data
                and url_destination_key(config.endpoint_url)
                != url_destination_key(data["endpoint_url"])
            ):
                return GeneralMethods().bad_request(
                    OTLP_DESTINATION_CHANGE_NEEDS_HEADERS_MESSAGE
                )
            config.deleted = False
            config.deleted_at = None
            config.endpoint_url = data["endpoint_url"]
            config.enabled = data["enabled"]
            config.sampling_ratio = data["sampling_ratio"]
            if "headers" in data:
                config.headers_encrypted = (
                    CredentialManager.encrypt(dict(data["headers"]))
                    if data["headers"]
                    else None
                )
            config.save()
            _audit(request, project, "updated", config)
        return Response(_read(config))

    @validated_request(responses={204: None, **ERROR_RESPONSES})
    def delete(self, request, project_id):
        project, denied = _admin_project(request, project_id)
        if denied is not None:
            return denied
        # The collector reads the table directly, so remove the row outright.
        with transaction.atomic():
            ProjectOtlpForwarding.all_objects.filter(project=project).delete()
            _audit(request, project, "removed")
        return Response(status=204)


class ProjectOtlpForwardingTestView(APIView):
    permission_classes = [IsAuthenticated, CanManageOtlpForwarding]

    # The test ping takes no request body.
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: OtlpForwardingTestResultSerializer, **ERROR_RESPONSES},
    )
    def post(self, request, project_id):
        project, denied = _admin_project(request, project_id)
        if denied is not None:
            return denied
        config = _config(project)
        if config is None or not config.endpoint_url:
            return GeneralMethods().bad_request("No OTLP destination is configured.")
        # ``cache`` is caches["default"], the shared Redis cache other limits
        # also count in (accounts/omega_rate_window.py), so the window holds
        # across processes; a per-process cache would only apply in local dev.
        rate_key = f"otlp-forwarding-test-ping:{config.project_id}"
        cache.add(rate_key, 0, TEST_PING_WINDOW_SECONDS)
        try:
            count = cache.incr(rate_key)
        except ValueError:  # expired between add and incr
            cache.set(rate_key, 1, TEST_PING_WINDOW_SECONDS)
            count = 1
        if count > TEST_PING_LIMIT:
            return GeneralMethods().too_many_requests(
                "Too many test pings. Try again in a minute."
            )
        return Response(send_test_span(config))
