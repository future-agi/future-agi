"""Compatibility routes for the pinned MCP SDK's OAuth registration and revocation."""

from __future__ import annotations

import json
import secrets
import time
from typing import Any
from uuid import uuid4

import mcp.server.transport_security as _transport_security
from mcp.server.auth.errors import stringify_pydantic_error
from mcp.server.auth.handlers.register import (
    RegistrationErrorResponse,
    RegistrationHandler,
)
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.json_response import PydanticJSONResponse
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import RegistrationError
from mcp.server.streamable_http import MCP_PROTOCOL_VERSION_HEADER
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata
from pydantic import ValidationError
from starlette.datastructures import FormData
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route, request_response

_MAX_REQUEST_BODY_SIZE = getattr(
    _transport_security, "DEFAULT_MAX_REQUEST_BODY_SIZE", None
)
_BODY_LIMIT_MIDDLEWARE = getattr(
    _transport_security, "RequestBodyLimitMiddleware", None
)

_SUPPORTED_GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})
SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS = (
    "client_secret_post",
    "client_secret_basic",
    "none",
)
_SUPPORTED_TOKEN_ENDPOINT_AUTH_METHOD_SET = frozenset(
    SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS
)


def _wrap_endpoint(handler_fn):
    endpoint = request_response(handler_fn)
    if _BODY_LIMIT_MIDDLEWARE is not None and _MAX_REQUEST_BODY_SIZE is not None:
        endpoint = _BODY_LIMIT_MIDDLEWARE(endpoint, _MAX_REQUEST_BODY_SIZE)
    return CORSMiddleware(
        endpoint,
        allow_origins=["*"],
        allow_methods=["POST", "OPTIONS"],
        allow_headers=[MCP_PROTOCOL_VERSION_HEADER],
    )


class _CompatibleRegistrationHandler(RegistrationHandler):
    async def handle(self, request):
        # Implements RFC 7591 dynamic client registration while accepting
        # authorization_code-only clients (refresh_token is optional per RFC 7591).
        try:
            body = await request.json()
            client_metadata = OAuthClientMetadata.model_validate(body)
        except ValidationError as validation_error:
            return PydanticJSONResponse(
                content=RegistrationErrorResponse(
                    error="invalid_client_metadata",
                    error_description=stringify_pydantic_error(validation_error),
                ),
                status_code=400,
            )

        client_id = str(uuid4())

        if client_metadata.token_endpoint_auth_method is None:
            client_metadata.token_endpoint_auth_method = "client_secret_post"

        if (
            client_metadata.token_endpoint_auth_method
            not in _SUPPORTED_TOKEN_ENDPOINT_AUTH_METHOD_SET
        ):
            supported = ", ".join(SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS)
            return PydanticJSONResponse(
                content=RegistrationErrorResponse(
                    error="invalid_client_metadata",
                    error_description=(
                        "Unsupported token_endpoint_auth_method "
                        f"'{client_metadata.token_endpoint_auth_method}'; "
                        f"supported methods: {supported}"
                    ),
                ),
                status_code=400,
            )

        client_secret = None
        if client_metadata.token_endpoint_auth_method != "none":
            client_secret = secrets.token_hex(32)

        if client_metadata.scope is None and self.options.default_scopes is not None:
            client_metadata.scope = " ".join(self.options.default_scopes)
        elif (
            client_metadata.scope is not None and self.options.valid_scopes is not None
        ):
            requested_scopes = set(client_metadata.scope.split())
            valid_scopes = set(self.options.valid_scopes)
            if not requested_scopes.issubset(valid_scopes):
                return PydanticJSONResponse(
                    content=RegistrationErrorResponse(
                        error="invalid_client_metadata",
                        error_description="Requested scopes are not valid: "
                        f"{', '.join(sorted(requested_scopes - valid_scopes))}",
                    ),
                    status_code=400,
                )

        requested_grants = set(client_metadata.grant_types)
        if (
            "authorization_code" not in requested_grants
            or not requested_grants.issubset(_SUPPORTED_GRANT_TYPES)
        ):
            return PydanticJSONResponse(
                content=RegistrationErrorResponse(
                    error="invalid_client_metadata",
                    error_description=(
                        "grant_types must include authorization_code and may "
                        "optionally include refresh_token"
                    ),
                ),
                status_code=400,
            )

        if "code" not in client_metadata.response_types:
            return PydanticJSONResponse(
                content=RegistrationErrorResponse(
                    error="invalid_client_metadata",
                    error_description=(
                        "response_types must include 'code' for authorization_code grant"
                    ),
                ),
                status_code=400,
            )

        client_id_issued_at = int(time.time())
        client_secret_expires_at = (
            client_id_issued_at + self.options.client_secret_expiry_seconds
            if self.options.client_secret_expiry_seconds is not None
            else None
        )

        client_info = OAuthClientInformationFull(
            client_id=client_id,
            client_id_issued_at=client_id_issued_at,
            client_secret=client_secret,
            client_secret_expires_at=client_secret_expires_at,
            redirect_uris=client_metadata.redirect_uris,
            token_endpoint_auth_method=client_metadata.token_endpoint_auth_method,
            grant_types=client_metadata.grant_types,
            response_types=client_metadata.response_types,
            client_name=client_metadata.client_name,
            client_uri=client_metadata.client_uri,
            logo_uri=client_metadata.logo_uri,
            scope=client_metadata.scope,
            contacts=client_metadata.contacts,
            tos_uri=client_metadata.tos_uri,
            policy_uri=client_metadata.policy_uri,
            jwks_uri=client_metadata.jwks_uri,
            jwks=client_metadata.jwks,
            software_id=client_metadata.software_id,
            software_version=client_metadata.software_version,
        )
        try:
            await self.provider.register_client(client_info)
            return PydanticJSONResponse(content=client_info, status_code=201)
        except RegistrationError as e:
            return PydanticJSONResponse(
                content=RegistrationErrorResponse(
                    error=e.error, error_description=e.error_description
                ),
                status_code=400,
            )


def registration_route(provider, options):
    handler = _CompatibleRegistrationHandler(provider, options=options)
    return Route(
        "/register",
        endpoint=_wrap_endpoint(handler.handle),
        methods=["POST", "OPTIONS"],
    )


class _OptionalSecretRevocationHandler(RevocationHandler):
    async def handle(self, request):
        # MCP 1.30's RevocationRequest declares client_secret nullable but still
        # required. Public clients and Basic-auth clients legitimately omit it.
        # Normalize only the parsed form, not the original body or auth headers.
        form = await request.form()
        if "client_secret" not in form:
            request._form = FormData([*form.multi_items(), ("client_secret", "")])
        return await super().handle(request)


class _RevocationView:
    """The provider as /revoke sees it.

    An access token that no longer signs in, because it expired or its cached
    record is gone, still names the grant the client asks to end. So does a refresh
    token that /token refuses.
    """

    def __init__(self, provider):
        self._provider = provider

    async def load_access_token(self, token):
        return await self._provider.load_access_token_to_revoke(token)

    async def load_refresh_token(self, client, refresh_token):
        return await self._provider.load_refresh_token_to_revoke(client, refresh_token)

    async def revoke_token(self, token):
        await self._provider.revoke_token(token)


def revocation_route(provider):
    # Any: the handler calls only the three methods above.
    view: Any = _RevocationView(provider)
    handler = _OptionalSecretRevocationHandler(view, ClientAuthenticator(provider))
    return Route(
        "/revoke", endpoint=_wrap_endpoint(handler.handle), methods=["POST", "OPTIONS"]
    )


def _supported_auth_methods(methods: object) -> list[str]:
    result = [
        str(m)
        for m in (methods if isinstance(methods, list) else [])
        if str(m) in _SUPPORTED_TOKEN_ENDPOINT_AUTH_METHOD_SET
    ]
    for method in SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS:
        if method not in result:
            result.append(method)
    return result


def authorization_server_metadata_route(sdk_route: Route) -> Route:
    """Wrap the SDK's /.well-known/oauth-authorization-server route so metadata
    matches /register and /revoke by advertising 'none' for public PKCE clients.
    """
    inner_app = sdk_route.app

    async def _metadata_endpoint(request):
        status_code = 200
        response_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []

        async def _receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(message):
            nonlocal status_code, response_headers
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_headers = list(message.get("headers", []))
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await inner_app(request.scope, _receive, _send)
        raw_body = b"".join(chunks)
        headers = {
            k.decode("latin-1"): v.decode("latin-1")
            for k, v in response_headers
            if k.lower() != b"content-length"
        }
        if status_code == 200 and raw_body:
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                payload = None
            if isinstance(payload, dict):
                payload["token_endpoint_auth_methods_supported"] = (
                    _supported_auth_methods(
                        payload.get("token_endpoint_auth_methods_supported")
                    )
                )
                if "revocation_endpoint" in payload:
                    payload["revocation_endpoint_auth_methods_supported"] = (
                        _supported_auth_methods(
                            payload.get("revocation_endpoint_auth_methods_supported")
                        )
                    )
                return JSONResponse(payload, status_code=status_code, headers=headers)

        from starlette.responses import Response

        return Response(content=raw_body, status_code=status_code, headers=headers)

    return Route(
        sdk_route.path,
        endpoint=_metadata_endpoint,
        methods=list(sdk_route.methods or ["GET", "OPTIONS"]),
    )
