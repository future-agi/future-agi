"""``POST /agentcc/mcp/probe/``: test an upstream MCP URL through the gateway.

Organization Owners and Admins only, for their own organization (from the
session, never the body), at most ``PROBE_RATE`` probes per organization.
The URL's host is checked here by the MCP egress guard's own rules
(``mcp_safe_fetch.check_destination``, the gateway's netguard classes and
``AGENTCC_MCP_EGRESS_PRIVATE_ALLOW`` matched entry by entry) before the
gateway is asked; the gateway then dials it through its own egress guard,
connects, lists the tools and stores nothing. A host that does not resolve
here, and plaintext http to an address the list does not match, are left to
the gateway, which reports them in the probe's result. A typed ``auth`` is
sent for this probe only and is never stored or logged. Stored credentials
are not available here, so ``credential_id`` is refused.
"""

from urllib.parse import urlsplit

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.mcp_gateway_admin import (
    AgentccMCPProbeRequestSerializer,
    AgentccMCPProbeResponseSerializer,
)
from agentcc.services.gateway_client import (
    GatewayClientError,
    gateway_error_code,
    get_gateway_client,
)
from agentcc.services.mcp_safe_fetch import (
    PRIVATE_ALLOW_ENV,
    EgressRefused,
    check_destination,
)
from agentcc.services.settings_errors import log_failure
from agentcc.services.url_safety import BLOCKED_PORTS
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

PROBE_RATE = "10/min"

CREDENTIAL_ID_REFUSED = (
    "Stored credentials are not available here. Send the credential inline "
    "as auth."
)
PROBE_URL_REFUSED = (
    "The MCP URL must be an http(s) URL. Link-local and cloud metadata "
    "addresses and database or cache ports are never allowed. Loopback and private "
    "network addresses are allowed only when the deployment lists them in "
    f"{PRIVATE_ALLOW_ENV}."
)
PROBE_REFUSED = "The gateway refused the probe request."
PROBE_UNAVAILABLE = "The gateway could not run the probe. Retry shortly."

_ERRORS = dict.fromkeys((400, 401, 403, 404, 429, 502), AgentccErrorResponseSerializer)
# Forwarded to the gateway as sent; credential_id never is.
_PROBE_FIELDS = ("url", "transport", "auth", "catalog_ref", "part_values")


class MCPProbeOrgThrottle(SimpleRateThrottle):
    """``PROBE_RATE`` probes per organization, whoever in it sends them.

    The same class-level rate pattern as the alert test endpoint's throttle
    (``tracer/views/alerts.py``), counted per organization instead of per user.
    """

    scope = "agentcc_mcp_probe"
    rate = PROBE_RATE

    def get_cache_key(self, request, view):
        organization = getattr(request, "organization", None)
        if organization is None:
            return None
        return self.cache_format % {"scope": self.scope, "ident": organization.pk}


def _url_refused(url):
    """Whether the probe may not be sent to ``url``.

    The egress guard's rules decide, as the gateway's guard does when it
    dials: metadata hosts and never-reachable addresses are refused whatever
    the operator listed, and loopback and private addresses unless an entry
    of the list matches them. A host that does not resolve here is the
    gateway's to report. ``BLOCKED_PORTS`` is refused as well, a rule of this
    backend's URL checks that the gateway's guard does not have; it applies to
    the URL as sent, and redirects the gateway follows are held to the
    gateway's egress guard, which has no port rule.
    """
    try:
        check_destination(url)
    except EgressRefused as refused:
        if refused.reason != "unresolvable":
            return True
    return urlsplit(url).port in BLOCKED_PORTS


class MCPProbeView(APIView):
    permission_classes = [IsAuthenticated, IsOrgGatewayAdmin]
    throttle_classes = [MCPProbeOrgThrottle]
    _gm = GeneralMethods()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    @validated_request(
        request_serializer=AgentccMCPProbeRequestSerializer,
        responses={200: AgentccMCPProbeResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
    )
    def post(self, request):
        data = request.validated_data
        if "credential_id" in data:
            return self._gm.custom_error_response(
                400, CREDENTIAL_ID_REFUSED, code="mcp_credential_unavailable"
            )
        if _url_refused(data["url"]):
            return self._gm.custom_error_response(
                400, PROBE_URL_REFUSED, code="mcp_probe_url_refused"
            )
        probe = {field: data[field] for field in _PROBE_FIELDS if field in data}
        organization_id = str(request.organization.id)
        try:
            status, body = get_gateway_client().mcp_probe(organization_id, probe)
        except GatewayClientError as e:
            log_failure(logger, "mcp_probe_gateway_error", e)
            return self._gm.custom_error_response(
                502, PROBE_UNAVAILABLE, code="gateway_unavailable"
            )
        code = gateway_error_code(body)
        if status == 200 and isinstance(body, dict) and "ok" in body:
            logger.info(
                "mcp_probe",
                org_id=organization_id,
                ok=body.get("ok"),
                error=body.get("error"),
            )
            return self._gm.success_response(body)
        if status == 400 and code == "invalid_probe_request":
            # The gateway's own wording can be a decoder's error text, so
            # only its code is passed on.
            return self._gm.custom_error_response(400, PROBE_REFUSED, code=code)
        logger.warning(
            "mcp_probe_gateway_refused", gateway_status=status, gateway_code=code
        )
        return self._gm.custom_error_response(
            502, PROBE_UNAVAILABLE, code="gateway_unavailable"
        )
