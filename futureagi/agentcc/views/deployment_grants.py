"""FA-1: per-deployment gateway grants, minted from EE's deployment start.

``POST|GET agent-keys/<parent_id>/grants/`` and ``DELETE
agent-keys/<parent_id>/grants/<grant_id>/``, separate from the key routes.
Only EE's per-org service credential (``X-Api-Key`` and ``X-Secret-Key``)
authenticates: a person's session, the gateway admin token and the platform's
own API keys are refused, and the routes sit behind the same fail-closed
provisioning boundary as the rest of EE's API.
"""

from rest_framework import serializers
from rest_framework.response import Response

from accounts.omega_session import PURPOSE_DEPLOYMENT_GRANTS_MINT
from agentcc.services import deployment_grants as grants
from agentcc.services import ee_host_assertion as assertion
from agentcc.services import ee_provisioning_availability as availability
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.views.mcp_service_provisioning import (
    _AdminView,
    _error,
    _ok,
    _ServiceView,
    enforce_body_size_limit,
)
from tfc.utils.api_contracts import validated_request


def _refusal(exc: grants.GrantError) -> Response:
    return _error(
        provisioning.ProvisioningError(
            exc.status, exc.code, exc.message, exc.attr, extra=exc.extra
        )
    )


class DeploymentGrantCreateRequestSerializer(serializers.Serializer):
    deployment = serializers.CharField()
    revision = serializers.IntegerField(required=False, allow_null=True)
    spend_cap_micros = serializers.IntegerField(required=False, allow_null=True)
    ttl_seconds = serializers.IntegerField(required=False, allow_null=True)
    workspace = serializers.CharField(required=False, allow_null=True)
    gateway_scopes = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class AdoptParentKeyRequestSerializer(serializers.Serializer):
    pass


class AdoptParentKeyResponseSerializer(serializers.Serializer):
    agent_key_id = serializers.CharField()
    owner = serializers.CharField()


class DeploymentGrantsView(_ServiceView):
    """POST mints (the key, once); GET lists the parent's grants, or only those of
    one deployment (``?deployment=``) or of one exchange
    (``?exchange_idempotency_key=``)."""

    @validated_request(
        DeploymentGrantCreateRequestSerializer,
        strict_request_validation=False,
    )
    def post(self, request, parent_id):
        enforce_body_size_limit(request)
        # A person starts it: EE forwards the host assertion of its signed-in Owner or
        # Admin (purpose ``agentcc.deployment_grants.mint``). The service credential
        # alone is refused. The ownerless agent-key switch (``broker_enabled``) does
        # not gate this: the key's owner is that verified person.
        if not availability.deployment_grant_mint_enabled():
            return _error(provisioning.broker_off_error())
        token = request.headers.get(assertion.HEADER)
        if not token:
            return _error(
                provisioning.ProvisioningError(
                    403,
                    "admin_attestation_required",
                    "Minting a deployment grant needs the host assertion of a "
                    "signed-in organization Owner or Admin.",
                )
            )
        try:
            key = grants.parse_idempotency_key(request.headers.get(grants.HEADER))
            req = grants.parse_request(request.data)
        except grants.GrantError as exc:
            return _refusal(exc)
        try:
            attested = assertion.verify(
                token, request.auth.organization, PURPOSE_DEPLOYMENT_GRANTS_MINT
            )
        except assertion.AssertionRefused as exc:
            return _error(
                provisioning.ProvisioningError(exc.status, exc.code, exc.message)
            )
        try:
            grant, raw_key = grants.mint(
                request.auth, parent_id, req, key, attested.user
            )
        except grants.GrantError as exc:
            return _refusal(exc)
        return _ok({**grants.answer(grant), "key": raw_key}, created=True, secret=True)

    def get(self, request, parent_id):
        try:
            binding, rows = grants.list_grants(
                request.auth,
                parent_id,
                request.query_params.get("exchange_idempotency_key"),
                deployment=request.query_params.get("deployment"),
            )
        except grants.GrantError as exc:
            return _refusal(exc)
        return _ok(
            {
                "organization": str(binding.organization_id),
                "workspace": str(binding.workspace_id),
                "grants": [grants.describe(row) for row in rows],
            }
        )


class DeploymentGrantView(_ServiceView):
    """DELETE revokes one grant for a closed reason (FA-5): the JSON body is
    ``{reason, deployment?, revision?}``; see ``deployment_grants.parse_revoke``."""

    def delete(self, request, parent_id, grant_id):
        enforce_body_size_limit(request)
        try:
            req = grants.parse_revoke(request.data)
            grant, synced = grants.revoke(request.auth, parent_id, grant_id, req)
        except grants.GrantError as exc:
            return _refusal(exc)
        if not synced:
            return _refusal(
                grants.GrantError(503, "gateway_sync_failed", grants.REVOKE_NOT_SYNCED)
            )
        return _ok(
            {
                "grant_id": str(grant.id),
                "agent_key_id": str(grant.id),
                "revoked": True,
                "revoked_reason": grant.revoked_reason,
            }
        )


class AdoptParentKeyView(_AdminView):
    """POST agent-keys/<parent_id>/adopt/: a signed-in org Owner or Admin
    (never a service credential or an API key) becomes the owner of a legacy
    agent key that has none, so EE's grants can be made from it. Audited,
    value-free."""

    @validated_request(
        AdoptParentKeyRequestSerializer,
        responses={200: AdoptParentKeyResponseSerializer},
        strict_request_validation=False,
    )
    def post(self, request, parent_id):
        try:
            key = grants.adopt_parent(request.organization, parent_id, request.user)
        except grants.GrantError as exc:
            return _refusal(exc)
        return _ok({"agent_key_id": key.gateway_key_id, "owner": str(request.user.id)})
