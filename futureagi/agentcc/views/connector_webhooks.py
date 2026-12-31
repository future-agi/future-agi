"""Webhook setup of a connected app, under
/agentcc/connectors/servers/{server_id}/webhooks/.

- ``GET`` lists the webhook events of the connection with the address and the
  kind of signing secret of each. It never carries a secret.
- ``POST reveal/`` and ``POST rotate/`` answer with the generated secret.
- ``PUT vendor-secret/`` stores the secret the vendor issued, ``DELETE`` clears
  it.

Every member may look at the organization's connection; only an Owner or Admin
changes it or sees a secret. A member's own account is that member's alone. No
answer is cached, and a session started by support changes and reveals nothing.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentcc.mcp_personal_auth import IsIndividualPrincipal, is_individual_member
from agentcc.permissions import RefusesSupportWritesMixin, is_gateway_admin
from agentcc.serializers.connector_webhooks import (
    ConnectorWebhookEventRequestSerializer,
    ConnectorWebhookSecretResponseSerializer,
    ConnectorWebhookSetupResponseSerializer,
    ConnectorWebhookVendorSecretRequestSerializer,
)
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_webhooks as webhooks
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_ERRORS = dict.fromkeys((400, 403, 404, 409, 503), AgentccErrorResponseSerializer)


class _WebhookSetupView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response

    def _answer(self, request, server_id, action, *args):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        member = request.user.get_membership_level(org) is not None
        person = (
            request.user
            if IsIndividualPrincipal().has_permission(request, self)
            and is_individual_member(
                request.user,
                org,
                allow_legacy=getattr(request, "org_api_key", None) is None,
            )
            else None
        )
        try:
            if not member:
                raise webhooks.WebhookSetupRefused(
                    403, "not_member", "You aren't a member of this organization."
                )
            target = webhooks.connection(
                org, server_id, person=person, admin=is_gateway_admin(request)
            )
            result = action(target, *args)
        except webhooks.WebhookSetupRefused as refused:
            return self._gm.custom_error_response(
                refused.status, str(refused), code=refused.code
            )
        return self._gm.success_response(result)


class ConnectorWebhooksView(_WebhookSetupView):
    @validated_request(
        responses={200: ConnectorWebhookSetupResponseSerializer, **_ERRORS},
        request_methods=["GET"],
        reject_unknown_fields=True,
    )
    def get(self, request, server_id):
        return self._answer(request, server_id, webhooks.read)


class ConnectorWebhookRevealView(_WebhookSetupView):
    @validated_request(
        request_serializer=ConnectorWebhookEventRequestSerializer,
        responses={200: ConnectorWebhookSecretResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, server_id):
        event = request.validated_data["event"]
        return self._answer(request, server_id, webhooks.reveal, event)


class ConnectorWebhookRotateView(_WebhookSetupView):
    @validated_request(
        request_serializer=ConnectorWebhookEventRequestSerializer,
        responses={200: ConnectorWebhookSecretResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, server_id):
        event = request.validated_data["event"]
        return self._answer(request, server_id, webhooks.rotate, event)


class ConnectorWebhookVendorSecretView(_WebhookSetupView):
    @validated_request(
        request_serializer=ConnectorWebhookVendorSecretRequestSerializer,
        responses={200: ConnectorWebhookSetupResponseSerializer, **_ERRORS},
        request_methods=["PUT"],
        reject_unknown_fields=True,
    )
    def put(self, request, server_id):
        data = request.validated_data
        return self._answer(
            request,
            server_id,
            webhooks.set_vendor_secret,
            data["event"],
            data["secret"],
        )

    @validated_request(
        query_serializer=ConnectorWebhookEventRequestSerializer,
        responses={200: ConnectorWebhookSetupResponseSerializer, **_ERRORS},
        request_methods=["DELETE"],
        reject_unknown_fields=True,
    )
    def delete(self, request, server_id):
        event = request.validated_query_data["event"]
        return self._answer(request, server_id, webhooks.clear_vendor_secret, event)
