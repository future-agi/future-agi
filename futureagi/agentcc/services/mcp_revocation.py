"""RFC 7009 revocation outcomes. Never turn a refusal into confirmation.

A K2 grant (``connector_k2``) is revoked only as the org's own registration
that issued it: the platform client is never resolved for it, even one with
the same client id, and whether or not the runtime is still on. The grant
records this when it is stored (``oauth_org_only``, passed here as
``org_only``), so a later configuration that puts another provider, or none,
under its server id cannot turn it into a platform client's grant. A grant
stored before that column also counts as K2 while its server's current entry
is a pilot's. While that registration is gone, replaced or unreadable,
nothing is sent and the revocation stays pending (Disconnect and the schedule
retry it). Removing a server takes the organization's own client away with it:
while the server is absent, its grants are still revoked as the client that
issued them.
A grant from a vendor MCP server that signs in only with a client registered
in advance (``connector_org_app_oauth``) is revoked the same way when that is
the organization's own app, at the endpoint its provider declares. While that
declared server cannot be read, nothing is discovered or sent and the revocation
stays pending. The platform client's grant is revoked where its issuer says, else,
for an issuer that says nothing, at the declared endpoint.
When the server id now belongs to a catalogue app that signs in elsewhere, or
to one at another address, the organization's and the platform's client of that
app are not used for the old grant: it stays pending, unless the old issuer
registered the client itself or read our metadata document.
"""

from dataclasses import dataclass

from agentcc.services import mcp_connect_clients as clients
from agentcc.services.credential_manager import decrypt_token
from agentcc.services.mcp_credentials import origin_of

# A K2 grant whose issuing org registration is gone or replaced, or cannot
# be read (an Owner or Admin replaces it).
ORG_REGISTRATION_MISSING = "org_registration_missing"
ORG_REGISTRATION_UNREADABLE = "org_registration_unreadable"
# A grant from a server that signs in only with the organization's own OAuth
# app, whose declared sign-in cannot be read now.
DECLARED_SERVER_UNREADABLE = "declared_server_unreadable"


@dataclass(frozen=True)
class Revocation:
    outcome: str
    reason: str = ""


def revoke(
    org,
    server_id,
    issuer,
    client_id,
    encrypted_refresh,
    encrypted_access,
    *,
    org_only=False,
    origin=None,
):
    """``org_only``: the grant's own record that the org's registration issued
    it (K2). Its server's current entry can add that, never take it away.
    ``origin``: the grant's own record of the server it is for."""
    from agentcc.services import connector_org_app_oauth as org_app
    from agentcc.services import mcp_upstream_oauth as connect

    try:
        from agentcc.models.mcp_credential import AgentccMCPCredential
        from agentcc.services import microsoft_connect_gate as microsoft
        from agentcc.services.microsoft_client_identity import deny_if_excluded

        entry = connect.server_entry(org.pk, server_id, include_hidden=True)
        removed = entry is None
        microsoft.require_org_client_identity(client_id, entry, server_id=server_id)
        origins = [issuer, (entry or {}).get("url")]
        if not client_id:
            # Legacy grants can have no issuing ID. Use stored provenance, not
            # just mutable current server labels, before any token decryption.
            origins.extend(
                AgentccMCPCredential.objects.filter(
                    organization=org,
                    server_id=server_id,
                    kind="oauth",
                    oauth_client_id="",
                ).values_list("origin", flat=True)
            )
        deny_if_excluded(client_id, origins=origins)
        entry = connect.server_entry(org.pk, server_id)
        if _another_app(entry, issuer, origin):
            if not clients.registered_by(issuer, client_id):
                return Revocation("pending", ORG_REGISTRATION_MISSING)
            # The issuer knows this client without us; the app that has the
            # server id now has no part in it.
            entry = None
        own_app = org_only and org_app.is_org_app_server(entry)
        declared = (
            org_app.declared(entry)
            if org_app.signed_in_as_declared(
                entry, issuer, client_id, org_only=org_only
            )
            else None
        )
        if own_app and declared is None:
            return Revocation("pending", DECLARED_SERVER_UNREADABLE)
        endpoint, auth_methods = None, None
        if not own_app:
            try:
                meta = connect.authorization_server_metadata(issuer)
                endpoint = connect.endpoint_of(meta, "revocation_endpoint", issuer)
                auth_methods = meta.get("revocation_endpoint_auth_methods_supported")
            except connect.ConnectRefused:
                if declared is None:
                    raise
        if not endpoint and declared is not None:
            endpoint, auth_methods = declared.revocation_url, None
        if not endpoint:
            return Revocation("unconfirmed", "unsupported")
        client, ref = clients.issuing(
            org,
            server_id,
            entry,
            client_id,
            auth_methods=auth_methods,
            org_only=org_only,
            issuer=issuer,
            removed=removed,
        )
        if org_only and client.kind != clients.ORG:
            return Revocation("pending", _registration_gone(org, server_id, entry))
        response = clients.post(
            endpoint,
            {
                "token": decrypt_token(encrypted_refresh or encrypted_access),
                "token_type_hint": "refresh_token"
                if encrypted_refresh
                else "access_token",
            },
            client,
            ref,
            max_bytes=connect.METADATA_LIMIT,
        )
        if response is None:
            return Revocation("pending", "transport_failed")
        if response.status == 200:
            return Revocation("confirmed")
        # A definitive refusal is not retryable with this old grant/client.
        # Throttles, timeouts and server failures remain retryable until the
        # member supersedes the account by completing a fresh sign-in.
        terminal = 400 <= response.status < 500 and response.status not in (408, 429)
        return Revocation(
            "unconfirmed" if terminal else "pending", f"http_{response.status}"
        )
    except Exception:  # noqa: BLE001 - boundary exception handling
        # No exception text: it may contain an upstream response or credential.
        return Revocation("pending", "revocation_failed")


def _another_app(entry, issuer, origin) -> bool:
    """Whether the server id now belongs to a catalogue app that is not the one
    the grant came from. Never for a server that the organization added by URL."""
    from agentcc.services import connector_catalog_oauth

    record = (
        connector_catalog_oauth.provider_record(entry) if entry is not None else None
    )
    if entry is None or record is None:
        return False
    if bool(origin) and origin_of(entry.get("url")) != origin:
        return True
    # A discovery-based MCP app learns its authorization server from the
    # resource server itself (RFC 9728), so a grant whose server origin still
    # matches may legitimately carry an issuer outside the catalogue's static
    # endpoints.
    if bool(origin) and connector_catalog_oauth.oauth2_by_discovery(record):
        return False
    declared = clients.declared_origins(entry)
    return declared is not None and origin_of(issuer) not in declared


def _registration_gone(org, server_id, entry) -> str:
    """Why an org-only grant's registration does not resolve."""
    return ORG_REGISTRATION_MISSING
