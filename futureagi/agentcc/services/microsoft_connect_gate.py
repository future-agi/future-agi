"""Microsoft connection policy, separate from custody of the platform client.

Microsoft connections remain fail-closed behind ``MICROSOFT_CONNECT_ENABLED``
so deployments opt in explicitly when Entra credentials are configured. With
``MICROSOFT_PLATFORM_CLIENT_LIFTED = True``, deployments that enable
``MICROSOFT_CONNECT_ENABLED`` may use Future AGI's platform Microsoft OAuth
client in addition to organization-owned registrations.
"""

import os
from collections.abc import Mapping

from django.conf import settings

from agentcc.services.microsoft_client_identity import microsoft_origin

MICROSOFT_CONNECT_ENABLED = "MICROSOFT_CONNECT_ENABLED"
MICROSOFT_PLATFORM_CLIENT_LIFTED = True
CODE = "microsoft_coming_soon"
MESSAGE = "Microsoft connections are not available in this release."
# The refusal for a partner binding set up before the hold, which it now stops.
BINDING_MESSAGE = (
    "Microsoft connections are not available in this release. A connection made "
    "before the update no longer works."
)
# The refusal for a grant with no recorded issuing client from a Microsoft
# host or issuer (``unproven_microsoft_grant``), which the hold now stops: it
# needs a new sign-in, which the hold also stops from starting.
GRANT_MESSAGE = (
    "This connection stopped working after an update and cannot be connected "
    "again in this release; Disconnect removes it."
)
ORG_CLIENT_MESSAGE = "This connection requires the organization's own OAuth client."


# Catalogue apps that sign in with Microsoft's client group under another name.
# A server entry carries only its catalogue reference, so the hold reads them here.
MICROSOFT_APP_IDS = frozenset({"microsoft", "azure-devops"})


def _name(value):
    return isinstance(value, str) and (
        value in MICROSOFT_APP_IDS or value.startswith("microsoft-")
    )


def _added_by_url(entry):
    """A server the organization added by URL: a URL and no catalogue
    reference (under any spelling) that is a non-empty string. A null, blank
    or non-string reference names no catalogue entry, so it does not lift the
    hold; a malformed or retired string reference is still a reference."""
    from agentcc.serializers.org_config import connector_catalog_ref

    return connector_catalog_ref(entry) is None and isinstance(entry.get("url"), str)


def is_microsoft(
    entry=None, *, app_id=None, client_group=None, server_id=None, issuer=None
):
    """Match declared group and app identity, including retired catalogue refs.

    Never discover a provider or read credentials to classify it. A server
    added by URL is Microsoft when its URL host, or the OAuth issuer stored
    for it (``issuer``), is a Microsoft host (the hosts ``deny_if_excluded``
    reads); its id is the organization's own name for it and matches nothing.
    For any other entry, a catalogue one, ``{}`` or none, server ids stay an
    additional conservative match, not a substitute for the catalogue.
    """
    if client_group == "microsoft" or _name(app_id):
        return True
    if not isinstance(entry, Mapping):
        return _name(server_id)
    if _name(entry.get("app")) or entry.get("clientGroup") == "microsoft":
        return True
    auth = entry.get("auth")
    spec = auth.get("oauth2") if isinstance(auth, Mapping) else None
    if isinstance(spec, Mapping) and spec.get("clientGroup") == "microsoft":
        return True
    if _added_by_url(entry):
        return microsoft_origin(entry["url"]) or microsoft_origin(issuer)
    if _name(server_id):
        return True
    from agentcc.serializers.org_config import connector_catalog_ref

    ref = connector_catalog_ref(entry)
    if ref is None:
        return False
    return _name(ref.split("/", 1)[0])


def connect_enabled() -> bool:
    """Return True only when ``MICROSOFT_CONNECT_ENABLED`` is explicitly enabled
    via Django settings or process environment (fail-closed default: False)."""
    setting_val = getattr(settings, MICROSOFT_CONNECT_ENABLED, None)
    if isinstance(setting_val, bool):
        return setting_val
    if isinstance(setting_val, str) and setting_val.strip():
        return setting_val.strip().lower() in {"1", "true", "yes", "on"}
    raw = os.environ.get(MICROSOFT_CONNECT_ENABLED, "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def blocked(entry=None, **identity):
    return is_microsoft(entry, **identity) and not connect_enabled()


def require_microsoft_connect_enabled(entry=None, **identity):
    if blocked(entry, **identity):
        # Lazy to avoid the connect/client/vault import cycle.
        from agentcc.services.mcp_upstream_oauth import ConnectRefused

        raise ConnectRefused(CODE, MESSAGE, 409)


def platform_allowed(entry=None, **identity):
    """Independent of MICROSOFT_CONNECT_ENABLED, even when that gate is ON."""
    return MICROSOFT_PLATFORM_CLIENT_LIFTED is True or not is_microsoft(
        entry, **identity
    )


def require_org_client_identity(client_id, entry=None, **identity):
    """A current org row cannot turn the excluded platform ID into an org app.

    Check before reading any secret, including when re-resolving a legacy
    token/state. The gate-OFF branch must not even read identity metadata.
    """
    require_microsoft_connect_enabled(entry, **identity)
    from agentcc.services.microsoft_client_identity import deny_if_excluded

    deny_if_excluded(client_id)
