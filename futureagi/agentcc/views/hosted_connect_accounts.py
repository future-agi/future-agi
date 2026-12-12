"""Hosted connect for an app's own end users, slice 4: list and revoke
(agentcc/docs/HOSTED-CONNECT-END-USERS.md, section 5).

Org API key only, exactly as the slice 1 mint: a browser session is refused,
and with ``AGENTCC_HOSTED_CONNECT_PREVIEW`` off every route answers 404 before
authentication. Another org's connection is a 404, never a 403, so a caller
cannot tell it exists.
"""

from rest_framework.exceptions import NotFound
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.hosted_connect import (
    EndUserConnectionPageResponseSerializer,
    EndUserConnectionsRevokedResponseSerializer,
)
from agentcc.services import hosted_connect, hosted_connect_accounts
from agentcc.views.hosted_connect import (
    IsOrgBackendKey,
    _org_api_key,
    preview_enabled,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_ERRORS = dict.fromkeys((400, 403, 404), AgentccErrorResponseSerializer)
_LISTED = validated_request(
    responses={200: EndUserConnectionPageResponseSerializer, **_ERRORS}
)
_REVOKED = validated_request(
    responses={200: EndUserConnectionsRevokedResponseSerializer, **_ERRORS}
)


class _AccountsView(APIView):
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsOrgBackendKey]
    _gm = GeneralMethods()

    def initial(self, request, *args, **kwargs):
        if not preview_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    def _org(self, request):
        return _org_api_key(request).organization

    def _ok(self, body):
        response = self._gm.success_response(body)
        response["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def _external_user_id(value):
        if not hosted_connect.valid_external_user_id(value):
            raise NotFound()
        return value

    @staticmethod
    def _revoked(result):
        return {
            "revoked": result.revoked,
            "gateway_synced": result.gateway_synced,
            "cleanup_pending": result.cleanup_pending,
        }

    def _page(self, request, **filters):
        try:
            page = int(request.query_params.get("page", 1))
            size = int(
                request.query_params.get(
                    "page_size", hosted_connect_accounts.DEFAULT_PAGE_SIZE
                )
            )
        except ValueError:
            return self._gm.custom_error_response(
                400, "page and page_size are integers", code="invalid_page"
            )
        rows, count = hosted_connect_accounts.list_connections(
            self._org(request), page=page, page_size=size, **filters
        )
        return self._ok(
            {
                "count": count,
                "page": max(1, page),
                "page_size": max(1, min(size, hosted_connect_accounts.MAX_PAGE_SIZE)),
                "results": rows,
            }
        )


class EndUserConnectionsView(_AccountsView):
    """``GET /agentcc/end-users/accounts/``: the org's end-user connections."""

    # Shares its id with the per-end-user accounts list.
    swagger_route_operation_ids = {
        ("get", "/agentcc/end-users/accounts/"): "agentcc_end-users_connections_list",
    }

    @_LISTED
    def get(self, request):
        params = request.query_params
        external = params.get("external_user_id")
        if external is not None:
            self._external_user_id(external)
        return self._page(
            request,
            server_id=params.get("server_id") or None,
            external_user_id=external,
        )


class EndUserConnectionView(_AccountsView):
    """``DELETE /agentcc/end-users/accounts/<id>/``: revoke one connection."""

    # Shares its id with the per-end-user accounts revoke.
    swagger_route_operation_ids = {
        (
            "delete",
            "/agentcc/end-users/accounts/{credential_id}/",
        ): "agentcc_end-users_connections_delete",
    }

    @_REVOKED
    def delete(self, request, credential_id):
        result = hosted_connect_accounts.revoke_one(self._org(request), credential_id)
        if result is None:
            raise NotFound()
        return self._ok(self._revoked(result))


class EndUserAccountsView(_AccountsView):
    """``GET`` lists, ``DELETE`` revokes every connection of one end user
    (``?server_id=`` narrows to one server)."""

    @_LISTED
    def get(self, request, external_user_id):
        self._external_user_id(external_user_id)
        return self._page(
            request,
            server_id=request.query_params.get("server_id") or None,
            external_user_id=external_user_id,
        )

    @_REVOKED
    def delete(self, request, external_user_id):
        self._external_user_id(external_user_id)
        result = hosted_connect_accounts.revoke_end_user(
            self._org(request),
            external_user_id,
            request.query_params.get("server_id") or None,
        )
        return self._ok(self._revoked(result))
