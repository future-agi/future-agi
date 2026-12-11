"""Compatibility for the pinned MCP SDK's OAuth registration and revocation forms."""

import secrets
import time
from uuid import uuid4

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
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata
from pydantic import ValidationError
from starlette.datastructures import FormData
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route, request_response

_SUPPORTED_GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})


class _CompatibleRegistrationHandler(RegistrationHandler):
    async def handle(self, request):
        # Implements RFC 7591 dynamic client registration while accepting
        # authorization_code-only clients (refresh_token is optional per RFC 7591;
        # MCP SDK 1.30 overly strictly requires both grant_types).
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
                    error_description="response_types must include 'code' for authorization_code grant",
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
    endpoint = CORSMiddleware(
        RequestBodyLimitMiddleware(
            request_response(handler.handle), DEFAULT_MAX_REQUEST_BODY_SIZE
        ),
        allow_origins=["*"],
        allow_methods=["POST", "OPTIONS"],
        allow_headers=[MCP_PROTOCOL_VERSION_HEADER],
    )
    return Route("/register", endpoint=endpoint, methods=["POST", "OPTIONS"])


class _OptionalSecretRevocationHandler(RevocationHandler):
    async def handle(self, request):
        # MCP 1.30's RevocationRequest declares client_secret nullable but still
        # required. Public clients and Basic-auth clients legitimately omit it.
        # Normalize only the parsed form, not the original body or auth headers.
        form = await request.form()
        if "client_secret" not in form:
            request._form = FormData([*form.multi_items(), ("client_secret", "")])
        # The SDK still authenticates the client and checks token ownership.
        # An empty secret cannot authenticate a confidential client.
        return await super().handle(request)


def revocation_route(provider):
    handler = _OptionalSecretRevocationHandler(provider, ClientAuthenticator(provider))
    # Retain the SDK route's body limit, CORS behavior and method restrictions.
    endpoint = CORSMiddleware(
        RequestBodyLimitMiddleware(
            request_response(handler.handle), DEFAULT_MAX_REQUEST_BODY_SIZE
        ),
        allow_origins=["*"],
        allow_methods=["POST", "OPTIONS"],
        allow_headers=[MCP_PROTOCOL_VERSION_HEADER],
    )
    return Route("/revoke", endpoint=endpoint, methods=["POST", "OPTIONS"])
