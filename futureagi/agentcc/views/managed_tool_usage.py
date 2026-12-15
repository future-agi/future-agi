"""The EE Console's managed-tools service routes (T9): usage and settings.

Both are EE service routes (``_ServiceView``): only EE's per-org service
credential reaches them, behind the provisioning availability boundary. A
person's token gets 403, no credential 401, and a workspace of another org
404. The settings write also needs the host assertion of EE's signed-in admin.
"""

from rest_framework import serializers
from rest_framework.response import Response

from agentcc.services import ee_host_assertion as assertion
from agentcc.services import managed_tool_usage as usage
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.views.mcp_service_provisioning import _error, _ok, _ServiceView
from tfc.utils.api_contracts import validated_request


def _workspace(request):
    return provisioning.workspace_of(
        request.auth.organization, request.query_params.get("workspace")
    )


def _invalid(exc: usage.UsageQueryError) -> Response:
    return _error(provisioning.ProvisioningError(400, "invalid", exc.message, exc.attr))


class ManagedToolUsageView(_ServiceView):
    """GET managed-tools/usage/?workspace=&from=&to=&cursor=&limit=."""

    http_method_names = ["get", "head", "options"]

    def get(self, request):
        params = request.query_params
        try:
            workspace = _workspace(request)
            limit = usage.parse_limit(params.get("limit"))
            start = usage.parse_time("from", params.get("from"))
            end = usage.parse_time("to", params.get("to"))
            page = usage.usage_page(
                request.auth.organization,
                workspace,
                start=start,
                end=end,
                cursor=params.get("cursor"),
                limit=limit,
            )
        except provisioning.ProvisioningError as exc:
            return _error(exc)
        except usage.UsageQueryError as exc:
            return _invalid(exc)
        return _ok({"results": page.rows, "next_cursor": page.next_cursor})


class ManagedToolSettingsUpdateRequestSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(required=False)
    workspace_override = serializers.BooleanField(required=False, allow_null=True)


class ManagedToolSettingsView(_ServiceView):
    """GET managed-tools/settings/?workspace=, and PUT, the admin's write.

    The PUT needs a person: EE forwards the FA host assertion of its signed-in
    person in ``X-Host-Assertion`` (``services/ee_host_assertion``). FA
    verifies it and that the person is a live Owner or Admin of the credential's
    org; the write is then applied and audited value-free. Service-only, or a
    person who may not, is 403; an assertion that is forged, expired, reused,
    for another org or of an ended session is 401."""

    def get(self, request):
        try:
            workspace = _workspace(request)
        except provisioning.ProvisioningError as exc:
            return _error(exc)
        return _ok(usage.settings_for(request.auth.organization, workspace))

    @validated_request(
        ManagedToolSettingsUpdateRequestSerializer,
        strict_request_validation=False,
    )
    def put(self, request):
        try:
            workspace = _workspace(request)
        except provisioning.ProvisioningError as exc:
            return _error(exc)
        token = request.headers.get(assertion.HEADER)
        if not token:
            return _error(
                provisioning.ProvisioningError(
                    403,
                    "admin_attestation_required",
                    "Changing the managed-tools switch needs the host assertion "
                    "of a signed-in organization Owner or Admin.",
                )
            )
        try:
            change = usage.parse_settings_change(request.data)
        except usage.UsageQueryError as exc:
            return _invalid(exc)
        org = request.auth.organization
        try:
            attested = assertion.verify(token, org)
        except assertion.AssertionRefused as exc:
            return _error(
                provisioning.ProvisioningError(exc.status, exc.code, exc.message)
            )
        usage.apply_settings_change(org, workspace, change, attested.user, request.auth)
        return _ok(usage.settings_for(org, workspace))
