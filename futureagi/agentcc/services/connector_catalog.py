"""The connector catalog for an org: the bundle Django reads, what an org
can add from it today, and "add from catalog".

The bundle is Django's copy of ``dist/catalog.json``
(connector-catalog-bundle/v1) at ``connector_catalog_parts.bundle_path``. Apps and providers with
lifecycle status ``test`` (and every provider of a test app) are omitted
unless ``AGENTCC_ALLOW_TEST_CONNECTORS`` is exactly ``1``. Changing that flag
invalidates the parsed-bundle cache just as changing the file does.
Every field this module uses is read and checked at parse time, so a
request never meets an unchecked record. A missing or malformed bundle makes
the catalog unavailable (``CatalogUnavailable``, 503), never silently empty;
a provider record that cannot be read is refused alone. The bundle's
``version``, ``sha256`` and ``sourceCommit`` are passed on as written.

An org sees, and may add, only a provider the gateway and the credential vault
run end to end today (``plan_for``). Every other provider is refused with its
reason, and an app with none is not listed unless the org already has it or
it is a held Microsoft app shown as not available, with no addable providers.
On this build an addable provider is:
- a vendor's remote MCP server (kind ``vendor_mcp``, over http or sse, in an
  era the gateway serves);
- in agent mode, one shared account for the org (the gateway's per-user
  credential hook is a no-op);
- with no credential, or one secret part the vault stores in a header:
  bearer for ``Authorization: Bearer``, or api_key for another header with
  no prefix; or an api_key in a query parameter of the server's URL;
- with org-scoped URL variables only.

The key goes in a header or a query parameter with no constant part because
the add lists the provider's tools with it through the probe, which places
one key, alone, in either. A key in a URL variable, and a constant part, are
planned and checked but not addable yet (``LISTING_NOT_APPLIED``). Each
secret is checked at plan time and again at add by the rule the push applies
(``mcp_credential_placement.check_catalog_secret`` with the provider's
declared parts), so nothing is added that the push or the gateway would
refuse. OAuth connect (for each person's own account, and for the org's
shared one), a vault that stores several secret parts, partners and the REST
runtime each widen ``plan_for`` with their own tests when they land.

"Add" takes the org's credential and lists the provider's live tools through
the gateway's probe with it (``connector_tool_listing``). Each listed tool
gets its posture from its annotations (``listed_tool_policy``): a read-only
tool is allowed, and a write or destructive one runs after an approval. The
catalog only tightens that. That first listing is the connector's baseline: the virtual
server composes the tools that run then, approved or not, and no other, so a
tool the provider adds later is not exposed. Its ``tools_hash`` is returned
and recorded in the config version's description; pinning a changed
definition is done by the tool revisions check.

An add with no tool that runs, approved or not, is refused, and writes
nothing. Otherwise one config version, written through the org config
writer, holds:
- ``mcp.enabled`` set true when MCP was off for the org, for an actor who
  may turn it on (``mcp_turn_on``);
- the server ``mcp.servers.<app>`` with its ``catalog_ref``;
- the credential, stored in the vault and referenced from the server;
- the connector's own virtual server ``mcp.virtual_servers.<app>``,
  which carries the posture: ``tools.include`` lists the tools that run, its
  ``approval`` policy lists those among them whose every call waits for an
  Owner or Admin to approve it, and an access rule for every principal
  denies each listed tool the posture does not allow.
"""

import copy
import dataclasses
import gzip
import ipaddress
import json
import os
import re
import threading
import time
import typing
from collections.abc import Iterable, Mapping
from contextlib import nullcontext as _nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import structlog
from django.db import transaction
from django.db.models import Q

from accounts.models import Organization, User
from agentcc import mcp_features, permissions
from agentcc.contracts.gateway_admin import MCPOrgConfig, MCPServerOrgConfig
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import (
    connector_catalog_parts,
    connector_icon,
    connector_tool_listing,
    managed_connector_catalog,
    managed_tool_pricing,
    mcp_credential_placement,
    mcp_credentials,
    mcp_default_server,
    mcp_revisions,
    unreachable_hosts,
)
from agentcc.services.mcp_shared_oauth import is_admin as is_shared_account_admin
from agentcc.services.org_config_writer import (
    GATEWAY_SYNC_FAILED,
    is_gateway_synced,
    write_config_version_with,
)
from agentcc.services.provider_validation import field_input_names


def _org_config_serializer_attr(name: str):
    from agentcc.serializers import org_config as _org_config_serializers

    return getattr(_org_config_serializers, name, None)


def _allow_server_addition(server_id: str, catalog_ref: str) -> None:
    fn = _org_config_serializer_attr("allow_server_addition")
    if fn is not None:
        fn(server_id, catalog_ref)


def _connector_server_addition():
    fn = _org_config_serializer_attr("connector_server_addition")
    return fn() if fn is not None else _nullcontext()


def _allow_part_values_edit(server_id: str) -> None:
    fn = _org_config_serializer_attr("allow_part_values_edit")
    if fn is not None:
        fn(server_id)


def _connector_part_values_edit():
    fn = _org_config_serializer_attr("connector_part_values_edit")
    return fn() if fn is not None else _nullcontext()


def _allow_server_removal(server_id: str) -> None:
    fn = _org_config_serializer_attr("allow_server_removal")
    if fn is not None:
        fn(server_id)


def _connector_server_removal():
    fn = _org_config_serializer_attr("connector_server_removal")
    return fn() if fn is not None else _nullcontext()


def _member_server(member: Any) -> str:
    fn = _org_config_serializer_attr("member_server")
    if fn is not None:
        return str(fn(member))
    if isinstance(member, str):
        return member.split("/", 1)[0]
    if isinstance(member, Mapping):
        val = member.get("server") or member.get("server_id") or ""
        return str(val)
    return ""


def _allow_bundle_members(slug: str, members: Any) -> None:
    fn = _org_config_serializer_attr("allow_bundle_members")
    if fn is not None:
        fn(slug, members)


def _connector_virtual_bundle():
    fn = _org_config_serializer_attr("connector_virtual_bundle")
    return fn() if fn is not None else _nullcontext()


def _microsoft_auth_shape_valid(record: Mapping[str, Any]) -> bool:
    fn = getattr(mcp_features, "microsoft_auth_shape_valid", None)
    if fn is not None:
        return bool(fn(record))
    auth = record.get("auth")
    if not isinstance(auth, Mapping) or not isinstance(auth.get("kind"), str):
        return False
    if not auth["kind"]:
        return False
    spec = auth.get("oauth2")
    if (
        isinstance(spec, Mapping)
        and "clientGroup" in spec
        and not isinstance(spec["clientGroup"], str)
    ):
        return False
    return ("oauth2" not in auth and auth["kind"] != "oauth2") or isinstance(
        auth.get("oauth2"), Mapping
    )


def _provider_visible(app_id: str, record: Mapping[str, Any]) -> bool:
    fn = getattr(mcp_features, "provider_visible", None)
    if fn is not None:
        return bool(fn(app_id, record))
    if not mcp_features.app_visible(app_id):
        return False
    declared = record.get("auth")
    spec = declared.get("oauth2") if isinstance(declared, Mapping) else None
    microsoft = app_id.startswith("microsoft-") or (
        isinstance(spec, Mapping) and spec.get("clientGroup") == "microsoft"
    )
    if microsoft and "auth" in record and not _microsoft_auth_shape_valid(record):
        return False
    auth = record.get("auth") or record.get("credential") or {}
    if not mcp_features.enabled(mcp_features.K2_APPS) and (
        record.get("id") == "arcade"
        or (auth.get("oauth2") or {}).get("clientGroup") in mcp_features.K2_GROUPS
    ):
        return False
    return (
        mcp_features.enabled(mcp_features.UPSTREAM_OAUTH)
        or auth.get("kind") not in mcp_features.OAUTH_KINDS
    )


logger = structlog.get_logger(__name__)

BUNDLE_SCHEMA = "connector-catalog-bundle/v1"

PROVIDER_KINDS = ("vendor_mcp", "rest", "partner", "vendor_local")
TIERS = ("listed", "verified", "optimized")
ACCOUNT_MODES = ("agent", "user")
AGENT = "agent"
ALLOW, DENY = "allow", "deny"
SSE_ERA = "2024-11-05"

_APP_ID = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)$")
_CATALOG_REF = re.compile(r"^([a-z][a-z0-9-]{1,39})/([a-z][a-z0-9-]{1,23})@(\S+)$")
_URL_VARIABLE = re.compile(r"[{]([A-Za-z_][A-Za-z0-9_]{0,31})[}]")
# The rule for a url_variables value: 1-253 printable ASCII, no space.
_URL_VARIABLE_VALUE = re.compile(r"^[!-~]{1,253}$")
# The rule for a part_values value is the same: 1-253 printable ASCII, no space.
_PART_VALUE = _URL_VARIABLE_VALUE
_HOST_VALUE = re.compile(r"^[A-Za-z0-9.-]+$")
_HOSTNAME = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?([.][a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
# The value the vault's own header check runs with; never stored or sent.
_HEADER_CHECK_VALUE = "connector-catalog-header-check"
_HINTS = (
    ("read_only", "readOnlyHint"),
    ("destructive", "destructiveHint"),
    ("idempotent", "idempotentHint"),
    ("open_world", "openWorldHint"),
)

# Refusal codes. 503:
CATALOG_UNAVAILABLE = "connector_catalog_unavailable"
# 404:
APP_NOT_FOUND = "connector_app_not_found"
PROVIDER_NOT_FOUND = "connector_provider_not_found"
NOT_ADDED = "connector_not_added"
# 400:
MODE_NOT_DECLARED = "connector_account_mode_not_declared"
URL_VARIABLE_MISSING = "url_variable_missing"
URL_VARIABLE_UNKNOWN = "url_variable_unknown"
URL_VARIABLE_INVALID = "url_variable_invalid"
CREDENTIAL_REQUIRED = "connector_credential_required"
CREDENTIAL_NOT_TAKEN = "connector_credential_not_taken"
CREDENTIAL_INVALID = "connector_credential_invalid"
CREDENTIAL_REJECTED = connector_tool_listing.CREDENTIAL_REJECTED
# 502, no listing could be taken at add (connector_tool_listing):
LISTING_FAILED = connector_tool_listing.LISTING_FAILED
LISTING_NOT_SUPPORTED = connector_tool_listing.LISTING_NOT_SUPPORTED
GATEWAY_UNREACHABLE = connector_tool_listing.GATEWAY_UNREACHABLE
# 403, a save while MCP is off by someone who may not turn it on (mcp_turn_on):
MCP_TURN_ON_NOT_ALLOWED = "connector_mcp_turn_on_not_allowed"
MCP_TURN_ON_NOT_ALLOWED_MESSAGE = (
    "MCP is off for this organization. Ask an owner or admin to turn it on."
)
# 409, the org's config:
ALREADY_ADDED = "connector_already_added"
SERVER_ID_TAKEN = "connector_server_id_taken"
LISTED_ELSEWHERE = "connector_server_not_own_virtual_server"
MCP_CONFIG_SPELLING = "connector_mcp_config_spelling"
# 409, what the provider needs that is not built yet (plan_for):
SUNSET = "connector_sunset"
KIND_NOT_SERVED = "connector_kind_not_served"
ERA_NOT_SERVED = "connector_era_not_served"
PER_USER_NOT_BUILT = "connector_per_user_not_built"
OAUTH_NOT_BUILT = "connector_oauth_not_built"
OAUTH_APP_REQUIRED = "oauth_configuration_required"
AUTH_NOT_SUPPORTED = "connector_auth_not_supported"
PARTS_NOT_APPLIED = "connector_credential_parts_not_applied"
PLACEMENT_NOT_APPLIED = "connector_credential_placement_not_applied"
PREFIX_NOT_APPLIED = "connector_credential_prefix_not_applied"
USER_URL_VARIABLE_NOT_BUILT = "connector_user_url_variable_not_built"
# 400: the add's or edit's part_values hold a name the provider does not
# declare as a customer-set part, leave one out, or break the value rule.
PART_VALUE_UNKNOWN = "connector_part_value_unknown"
PART_VALUE_MISSING = "connector_part_value_missing"
PART_VALUE_INVALID = "connector_part_value_invalid"
# 400: a host selector's value is not on the vendor's domains, or is not an
# https URL of a plain host (self-hosted hosts are not supported).
PART_VALUE_HOST_REFUSED = "connector_part_value_host_refused"
# 403: changing a host selector takes the credential permission.
HOST_SELECTOR_NOT_ALLOWED = "connector_host_selector_not_allowed"
LISTING_NOT_APPLIED = "connector_tool_listing_not_applied"
# At plan time when the catalog denies every tool it does not declare and
# none it declares runs, approved or not; at add when no listed tool runs.
NO_TOOL_ALLOWED = "connector_no_tool_allowed"
DATA_INVALID = "connector_catalog_data_invalid"
# An explicitly disabled Microsoft declaration (plan_for).
OAUTH_NOT_ENABLED = "connector_oauth_not_enabled"
# An audited unreachable (NXDOMAIN / NODATA) or placeholder/demo connector host.
ENDPOINT_UNREACHABLE = "connector_endpoint_unreachable"
# A REST runtime connector whose deployment has not set AGENTCC_CONNECTORS_RUNTIME_URL.
REST_RUNTIME_NOT_CONFIGURED = "rest_runtime_not_configured"
# 409: Future AGI platform-managed vendor key is not configured for this app.
MANAGED_VENDOR_KEY_NOT_CONFIGURED = "managed_vendor_key_not_configured"
# What a gateway has not built yet: an app whose every provider is refused
# for one of these (or hidden by a sign-in flag) is a not-available card.
# SUNSET, DATA_INVALID and the Arcade catalogue refusal never are.
_NOT_BUILT = frozenset(
    {
        OAUTH_NOT_BUILT,
        KIND_NOT_SERVED,
        LISTING_NOT_APPLIED,
        PARTS_NOT_APPLIED,
        PLACEMENT_NOT_APPLIED,
        PREFIX_NOT_APPLIED,
        PER_USER_NOT_BUILT,
        USER_URL_VARIABLE_NOT_BUILT,
        AUTH_NOT_SUPPORTED,
        ERA_NOT_SERVED,
        OAUTH_NOT_ENABLED,
        ENDPOINT_UNREACHABLE,
    }
)

# Why the gateway denies a declared tool (tool_policy) or a listed one
# (listed_tool_policy).
POSTURE_DENY = "posture_deny"
GENERIC_TOOL = "generic_tool"
INVALID_TOOL_NAME = "invalid_tool_name"
# The reason of an allowed tool that runs only after an approval: a
# write or destructive tool, or one the catalog asks about.
APPROVAL_REQUIRED = "approval_required"
# The access a connector's own virtual server stores for one of its tools, as
# the server card shows it (``_stored_tools``): denied by an access rule, or
# excluded from the virtual server's tools.
ALLOWED, DENIED, EXCLUDED = "allowed", "denied", "excluded"
TOOL_ACCESS = (ALLOWED, APPROVAL_REQUIRED, DENIED, EXCLUDED)

# User-facing reasons name no internal work item; a comment says what lifts each.
_KIND_REASONS = {
    # Lifted when the gateway runs FutureAGI's REST connector runtime.
    "rest": "is served by FutureAGI's connector runtime, which this gateway "
    "does not run in this release",
    # Lifted when the gateway supports partner platforms.
    "partner": "needs the partner platform's per-person identity, which the "
    "gateway does not support in this release",
    "vendor_local": "is a stdio package, which runs only on the customer's own "
    "machine or from the operator's config",
}
# What a person sees for a vendor_local provider on FutureAGI's hosted
# deployment, which has no runtime for stdio packages (never, not "coming
# later"). The machine code stays KIND_NOT_SERVED. A self-hosted deployment
# keeps _KIND_REASONS["vendor_local"].
_LOCAL_RUNTIME_HOSTED_MESSAGE = "needs a local runtime; not available on hosted"
# Lifted by the gateway's per-user credential hook and per-person OAuth connect.
_PER_USER_MESSAGE = (
    "each person's own account needs per-user credentials, which the gateway "
    "does not resolve in this release; only agent mode (one shared account) works"
)
_PREFIX_MESSAGE = (
    "the gateway sends a stored key in Authorization after Bearer or after "
    "the prefix the catalog declares there, or in another header with no "
    "prefix; this provider needs another form"
)
# The probe, which lists the tools at add, places one key, alone, in a header
# or in a query parameter of the URL (mcp/probe.go), as the pool places it.
_LISTING_MESSAGE = (
    "the gateway lists a provider's tools with the organization's key when "
    "it is added, and it can send that key only in a header or a query "
    "parameter, with at most the fixed header parts its record declares; "
    "this provider {needs}"
)
_LISTING_NEEDS = {
    mcp_credentials.URL_VARIABLE: "takes its key in the URL",
}
_LISTED_PLACEMENTS = (mcp_credentials.HEADER, mcp_credentials.QUERY)


def _literal_values(annotation) -> frozenset[str]:
    values: set[str] = set()
    for arg in typing.get_args(annotation):
        if typing.get_origin(arg) is typing.Literal:
            values.update(typing.get_args(arg))
    return frozenset(values)


# The eras an org server may name: the contract's, which the gateway checks
# against the revisions it serves.
SERVED_ERAS = _literal_values(MCPServerOrgConfig.model_fields["era"].annotation)


class ConnectorCatalogError(Exception):
    """A refusal with a stable ``code``. The message names fields and
    reasons, never a value a caller sent. ``param`` names the config key at
    fault when there is one."""

    def __init__(self, code: str, message: str, param: str | None = None):
        super().__init__(message)
        self.code = code
        if param:
            self.param = param


class CatalogUnavailable(ConnectorCatalogError):
    pass


class ConnectorNotFound(ConnectorCatalogError):
    pass


class ConnectorInvalid(ConnectorCatalogError):
    pass


class ConnectorConflict(ConnectorCatalogError):
    pass


class ConnectorForbidden(ConnectorCatalogError):
    """A save the actor may not make (403)."""


class ConnectorListingFailed(ConnectorCatalogError):
    """No live listing could be taken at add (502)."""


# --- What an org can add ------------------------------------------------------


@dataclass(frozen=True)
class Unavailable:
    code: str
    message: str


@dataclass(frozen=True)
class ToolPolicy:
    """A tool's posture at the gateway. An allowed tool whose ``reason`` is
    APPROVAL_REQUIRED runs only after an Owner or Admin approves the call
    and the API shows it so, allowed and not denied."""

    name: str
    gateway_posture: str  # ALLOW or DENY
    reason: str | None

    @property
    def needs_approval(self) -> bool:
        return self.gateway_posture == ALLOW and self.reason == APPROVAL_REQUIRED


@dataclass(frozen=True)
class CustomerPart:
    """A non-secret credential part each customer sets (``source: customer``:
    an organization ID, a workspace slug). Its value is taken with the add as
    ``part_values`` and stored as plain org server config."""

    where: str
    name: str
    label: str = ""
    help: str = ""
    help_url: str = ""
    # "host_selector": the value names the customer's own host, which must be
    # on ``hosts`` (the vendor's domains), naming a port only if ``ports`` has
    # it. Changing one detaches the stored key (edit_part_values).
    kind: str = ""
    hosts: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()
    # A short label in words for some of ``hosts`` (Mailgun's US and EU), as
    # (host, label) pairs in the record's order; the card carries them.
    host_labels: tuple[tuple[str, str], ...] = ()
    # A REST provider's host is exactly https://<host>[:port] in lower case
    # (mcp_credential_placement.rest_host_selector_problem).
    rest: bool = False
    # How a person names the host (``hostMatch``): "exact" is one of
    # ``hosts`` as written, "subdomain" a host under one, never the domain
    # itself; empty is either (the gateway's rule). The card carries it.
    host_match: str = ""
    # An example of the value (``placeholder``), shown in the empty field.
    placeholder: str = ""


def _host_match_problem(
    value: str, part: CustomerPart, *, self_hosted: bool = False
) -> str | None:
    """Why a host selector's ``value``, which the selector rule accepts, is
    not named the way the part's ``host_match`` says, or None: an exact part
    is one of its hosts, a subdomain part is under one and never the domain
    itself (the connect form's check, connect-request.js), and a self-hosted
    part accepts any customer FQDN validated by the host selector rule. The
    reason names the rule and the declared domains, never the value."""
    if self_hosted or part.host_match == "self_hosted":
        return None
    host = value[len("https://") :].split("/", 1)[0].split(":", 1)[0].lower()
    domains = ", ".join(part.hosts)
    if part.host_match == "exact" and host not in part.hosts:
        return f"is not one of the vendor's hosts ({domains})"
    if part.host_match == "subdomain" and host in part.hosts:
        return (
            f"names the vendor's domain itself, not your own host under it ({domains})"
        )
    return None


@dataclass(frozen=True)
class SecretPart:
    """One of the two secret parts of a credential that is HTTP Basic's user
    and password (``basicRole``), each sent in its own header ``name``."""

    name: str
    role: str
    label: str = ""
    help: str = ""
    help_url: str = ""


@dataclass(frozen=True)
class CredentialPlan:
    """The server's ``credential.mode``, and what the admin stores in the
    vault for it: ``kind``, ``header_name``, ``in`` and ``name`` as the vault
    takes them (no kind when the provider needs no credential). ``placement``
    is ``in``: header, query or url_variable (empty with no credential);
    ``name`` is the header (as the vault's describe() names it, Authorization
    for a bearer), the query parameter or the URL variable. ``constants`` are
    the catalog's fixed parts, ``(in, name, prefix + value)``, which the
    gateway adds and this module never stores. ``prefix`` is the one the record
    declares before a key in Authorization when it is not "Bearer " (such as
    PagerDuty's "Token token="): the vault stores the key alone and the push
    carries it alone, and the gateway places the prefix before it; the
    listing at add sends both (``listing_auth``). It is not on the card."""

    mode: str
    kind: str | None = None
    header_name: str = ""
    placement: str = ""
    name: str = ""
    constants: tuple[tuple[str, str, str], ...] = ()
    label: str = ""
    help: str = ""
    help_url: str = ""
    prefix: str = ""
    basic_password: str = ""
    customer_parts: tuple[CustomerPart, ...] = ()
    # The one key's fixed Basic user (``basicUser``): the runtime composes
    # Basic from it and the key, which the gateway sends in its own header.
    basic_user: str = ""
    # Two secret parts (``basicRole`` user and password), in declared order;
    # the first is the credential's own header, the other rides as a part.
    secret_parts: tuple[SecretPart, ...] = ()
    # Future AGI platform-managed vendor key metadata (``kind == "managed_vendor"``).
    managed_by: str = ""
    billing_model: str = ""
    requires_user_key: bool = True
    # Internal upstream credential placement (``(in, name, prefix)``) for
    # ``vendor_mcp`` managed providers that declare ``auth.credentialParts``.
    # Never emitted on ``card()``.
    managed_placement: tuple[str, str, str] | None = None

    def card(self) -> dict:
        card = {
            "mode": self.mode,
            "kind": self.kind,
            "header_name": self.header_name,
            "in": self.placement,
            "name": self.name,
            "label": self.label,
            "help": self.help,
            "help_url": self.help_url,
        }
        if self.managed_by:
            card["managed_by_platform"] = True  # type: ignore[assignment]
            card["managed_by"] = self.managed_by
            card["billing_model"] = self.billing_model
            card["requires_user_key"] = self.requires_user_key  # type: ignore[assignment]
        if self.basic_user:
            # The one key is sent as HTTP Basic's password with this user, so
            # the connect form names that, not the header the gateway hands it
            # to the runtime in.
            card["basic_user"] = self.basic_user
        if self.secret_parts:
            card["parts"] = [  # type: ignore[assignment]
                {
                    "name": part.name,
                    "role": part.role,
                    "label": part.label,
                    "help": part.help,
                    "help_url": part.help_url,
                }
                for part in self.secret_parts
            ]
        if self.customer_parts:
            card["customer_parts"] = [  # type: ignore[assignment]
                {
                    "in": part.where,
                    "name": part.name,
                    "label": part.label,
                    "help": part.help,
                    "help_url": part.help_url,
                    **(
                        {"kind": part.kind, "hosts": list(part.hosts)}
                        | ({"ports": list(part.ports)} if part.ports else {})
                        | (
                            {"host_labels": dict(part.host_labels)}
                            if part.host_labels
                            else {}
                        )
                        | ({"host_match": part.host_match} if part.host_match else {})
                        if part.kind
                        else {}
                    ),
                    **({"placeholder": part.placeholder} if part.placeholder else {}),
                }
                for part in self.customer_parts
            ]
        return card

    def checked_part_values(self, supplied: Mapping[str, Any] | None) -> dict[str, str]:
        """The org's ``part_values``, each customer-set part with its value,
        in declared order. Every customer-set part is required; a name the
        provider does not declare as one, or a value that breaks the rule
        (1-253 printable ASCII, no space), is refused. The refusals name the
        part, never a value. Raises ``ConnectorInvalid``."""
        supplied = {} if supplied is None else supplied
        declared = {part.name: part for part in self.customer_parts}
        unknown = sorted(str(name) for name in supplied if name not in declared)
        if unknown:
            shown = [
                name if mcp_credential_placement.HEADER_NAME.fullmatch(name) else "?"
                for name in unknown
            ]
            raise ConnectorInvalid(
                PART_VALUE_UNKNOWN,
                f"part_values: {', '.join(shown)} is not a customer-set part of "
                "this provider",
            )
        values = {}
        for name, part in declared.items():
            if name not in supplied:
                raise ConnectorInvalid(
                    PART_VALUE_MISSING,
                    f"part_values.{name} is required: {part.label or name}",
                )
            value = supplied[name]
            if not (isinstance(value, str) and _PART_VALUE.fullmatch(value)):
                raise ConnectorInvalid(
                    PART_VALUE_INVALID,
                    f"part_values.{name} must be 1-253 printable ASCII "
                    "characters with no space",
                )
            if part.kind == mcp_credential_placement.HOST_SELECTOR:
                is_self_hosted = part.host_match == "self_hosted"
                rule = (
                    mcp_credential_placement.rest_host_selector_problem
                    if part.rest
                    else mcp_credential_placement.host_selector_problem
                )
                reason = rule(
                    value,
                    part.hosts,
                    part.ports,
                    self_hosted=is_self_hosted,
                ) or _host_match_problem(value, part, self_hosted=is_self_hosted)
                if reason:
                    raise ConnectorInvalid(
                        PART_VALUE_HOST_REFUSED, f"part_values.{name} {reason}"
                    )
            values[name] = value
        return values

    @property
    def url_variable(self) -> str | None:
        """The secret URL variable the gateway fills, which the URL keeps as
        ``{name}``; None when the key goes elsewhere."""
        return self.name if self.placement == mcp_credentials.URL_VARIABLE else None

    def secret(self, value: str) -> mcp_credentials.Secret:
        """The vault secret this credential stores, holding ``value``.
        Raises ``MCPCredentialError`` for a value the vault refuses."""
        if self.placement == mcp_credentials.HEADER:
            return mcp_credentials.new_secret(
                self.kind, value, self.header_name or None
            )
        return mcp_credentials.new_secret(
            self.kind, value, placement=self.placement, name=self.name
        )

    def parts_secret(self, supplied: Mapping[str, Any]) -> mcp_credentials.Secret:
        """The vault secret of a credential with two secret parts, from the
        value of each by its header name, the first part as the secret's own.
        Raises ``MCPCredentialError`` naming a part that is missing, one the
        provider does not declare, or a value the vault refuses (never the
        value)."""
        declared = [part.name for part in self.secret_parts]
        for name in declared:
            if name not in supplied:
                raise mcp_credentials.MCPCredentialError(f"the {name} part is required")
        extra = sorted(str(n) for n in supplied if n not in declared)
        if extra:
            raise mcp_credentials.MCPCredentialError(
                "a part this provider does not declare was sent; its parts are "
                + ", ".join(declared)
            )
        checked = []
        for name in declared:
            try:
                checked.append(
                    mcp_credentials.new_secret(self.kind, supplied[name], name)
                )
            except mcp_credentials.MCPCredentialError as e:
                raise mcp_credentials.MCPCredentialError(f"{name}: {e}") from None
        first, *rest = checked
        return dataclasses.replace(
            first, parts=tuple((s.header_name, s.value) for s in rest)
        )

    def managed_secret(self, value: str) -> mcp_credentials.Secret:
        """Build the transient probe secret for a ``managed_vendor`` provider
        using its declared upstream placement (or Bearer by default)."""
        if self.managed_placement is None:
            return mcp_credentials.new_secret(mcp_credentials.Kind.BEARER, value)
        where, name, prefix = self.managed_placement
        if where == mcp_credentials.QUERY:
            return mcp_credentials.new_secret(
                mcp_credentials.Kind.API_KEY,
                value,
                placement=mcp_credentials.QUERY,
                name=name,
            )
        if name.lower() == "authorization" and prefix == "Bearer ":
            return mcp_credentials.new_secret(mcp_credentials.Kind.BEARER, value)
        return mcp_credentials.new_secret(
            mcp_credentials.Kind.API_KEY, value, header_name=name
        )

    def listing_auth(self, secret: mcp_credentials.Secret) -> dict[str, Any]:
        """The probe's auth for ``secret``: its push form, with the declared
        ``prefix`` put before the key, as the gateway places it (the probe
        sends an api_key header value as given). Raises ``ConnectorInvalid``,
        naming no value, for a value no header can carry."""
        form = secret.push_form()
        prefix = self.prefix
        if (
            not prefix
            and self.managed_placement is not None
            and self.managed_placement[0] == mcp_credentials.HEADER
            and form.get("type") == mcp_credentials.Kind.API_KEY
        ):
            prefix = self.managed_placement[2]
        if prefix:
            try:
                form["value"] = mcp_credential_placement.prefixed_value(
                    prefix, form["value"], self.basic_password
                )
            except ValueError as e:
                raise ConnectorInvalid(
                    CREDENTIAL_INVALID, f"credential.value: {e}"
                ) from None
        return form

    def placement_problem(
        self, url: str, catalog_ref: str, parts, part_values=None
    ) -> tuple[str, str] | None:
        """``(field, reason)`` when the push would refuse this credential's
        secret for the server ``url`` added as ``catalog_ref``, by the rule it
        applies (``check_catalog_secret`` with the provider's declared parts
        ``parts``): the gateway adds the constant parts from the
        catalog and places them with the key. None when it can, or when
        there is no credential. The value checked is a placeholder, never a
        key. ``part_values`` are the org's customer-set values; with none, a
        placeholder stands for each, as for the org's URL variables."""
        if self.mode != "shared" or self.kind == "oauth":
            return None
        if self.secret_parts:
            secret = self.parts_secret(
                {part.name: _HEADER_CHECK_VALUE for part in self.secret_parts}
            ).push_form()
        else:
            secret = self.secret(_HEADER_CHECK_VALUE).push_form()
        if part_values is None and self.customer_parts:
            part_values = {
                part.name: (
                    f"https://a.{part.hosts[0]}"
                    if part.kind == mcp_credential_placement.HOST_SELECTOR
                    else "a"
                )
                for part in self.customer_parts
            }
        return mcp_credential_placement.check_catalog_secret(  # type: ignore[no-any-return]
            url, secret, "", catalog_ref, parts, part_values or None
        )

    def listing_problem(self) -> str | None:
        """Why the probe cannot list the provider's tools with this
        credential, or None: it places one key, alone, in a header or a
        query parameter, with the fixed header parts its record declares (the
        gateway adds them from its catalog), so a key in a URL variable, or a
        constant outside a header, cannot ride."""
        if self.mode != "shared" or self.kind == "oauth":
            return None
        if self.placement not in _LISTED_PLACEMENTS:
            return _LISTING_MESSAGE.format(needs=_LISTING_NEEDS[self.placement])
        outside = [c for c in self.constants if c[0] != mcp_credentials.HEADER]
        outside += [
            (p.where, p.name, "")
            for p in self.customer_parts
            if p.where != mcp_credentials.HEADER
        ]
        if outside:
            where, name, _ = outside[0]
            return _LISTING_MESSAGE.format(
                needs=f"also needs its fixed {name} {where} part"
            )
        return None


@dataclass(frozen=True)
class URLVariable:
    name: str
    description: str
    pattern: str
    default: str | None
    regex: re.Pattern


@dataclass(frozen=True)
class Plan:
    """What adding one provider writes, and the provider as the API shows
    it (``card``)."""

    catalog_ref: str
    kind: str
    tier: str
    declared_modes: tuple[str, ...]
    modes: tuple[str, ...]
    transport: str
    era: str
    url_template: str
    url_variables: dict[str, URLVariable]
    credential: CredentialPlan
    tools: tuple[ToolPolicy, ...]  # the catalog's declared tools
    default_posture: str  # the catalog's posture for a tool it does not declare
    timeout_ms: int | None
    forward_headers: tuple[str, ...]
    # The provider's declared credential parts, as the push applies them.
    parts: connector_catalog_parts.CatalogParts
    card: dict


def _microsoft_catalog_provider(app_id: str, provider: Mapping) -> bool:
    """The owner-held browse group, including aliases with Microsoft OAuth."""
    auth = provider.get("auth")
    oauth = auth.get("oauth2") if isinstance(auth, Mapping) else None
    return app_id.startswith("microsoft-") or (
        isinstance(oauth, Mapping) and oauth.get("clientGroup") == "microsoft"
    )


def oauth2_by_discovery(record: Mapping) -> bool:
    """Whether a provider record that declares ``oauth2`` signs in as
    discovered vendor MCP OAuth, the same as ``mcp_oauth``: a vendor MCP server
    whose authorization server takes dynamic client registration or a client
    metadata document (``registration`` names ``dcr`` or ``cimd``), so it needs
    no app of ours. The pilot connectors and groups and the Microsoft group
    keep their declared sign-in; a record whose server takes only
    pre-registered clients signs in with the organization's own OAuth app
    (``oauth2_by_org_app``),
    and any other ``oauth2`` record stays OAUTH_NOT_BUILT.
    Never raises: callers read records outside ``plan_for``."""
    if not isinstance(record, Mapping) or record.get("kind") != "vendor_mcp":
        return False
    auth = record.get("auth")
    if not isinstance(auth, Mapping) or auth.get("kind") != "oauth2":
        return False
    spec = auth.get("oauth2")
    app_id = record.get("app")
    if not isinstance(spec, Mapping) or not isinstance(app_id, str):
        return False
    registration = spec.get("registration")
    group = spec.get("clientGroup")
    if not isinstance(registration, list) or not isinstance(group, str | None):
        return False
    methods = {method for method in registration if isinstance(method, str)}
    return (
        bool(methods & {"dcr", "cimd"})
        and app_id not in mcp_features.K2_IDS
        and group not in mcp_features.K2_GROUPS
        and not _microsoft_catalog_provider(app_id, record)
    )


# Google's own MCP servers that sign each person in with a registered client:
# (app id, provider id). Google's client group is otherwise the REST pilots', whose
# sign-in the gateway's K2 runtime serves; these two are ordinary vendor MCP servers.
# The pair is pinned, so Google's preview Gmail and Calendar servers stay held.
GOOGLE_VENDOR_MCP_PILOTS = frozenset(
    {("google-analytics", "mcp"), ("google-bigquery", "mcp")}
)


def _google_vendor_mcp_pilot(app_id: str, record: Mapping, spec: Mapping) -> bool:
    """Whether ``record`` is one of ``GOOGLE_VENDOR_MCP_PILOTS`` and declares
    Google's client group and FutureAGI's platform client."""
    sources = spec.get("clientSources")
    return (
        (app_id, record.get("id")) in GOOGLE_VENDOR_MCP_PILOTS
        and spec.get("clientGroup") == "google"
        and isinstance(sources, list)
        and "platform" in sources
    )


def oauth2_by_org_app(record: Mapping) -> bool:
    """Whether a provider record that declares ``oauth2`` signs each person in
    with the organization's own OAuth app (``connector_org_app_oauth``): a
    vendor MCP server over http whose authorization server takes only
    pre-registered clients (``registration`` names ``preregistered`` and
    neither ``dcr`` nor ``cimd``), with the per-person account mode, a form
    token request by HTTP Basic or in the form, and, where it declares one, a
    form POST revocation of ``token`` with the same client authentication.
    The pilot connectors and groups and the Microsoft group keep their declared
    sign-in, except Google's own MCP servers in ``GOOGLE_VENDOR_MCP_PILOTS``.
    Never raises: callers read records outside ``plan_for``."""
    if not isinstance(record, Mapping) or record.get("kind") != "vendor_mcp":
        return False
    transport, auth = record.get("transport"), record.get("auth")
    if not isinstance(transport, Mapping) or transport.get("kind") != "http":
        return False
    if not isinstance(auth, Mapping) or auth.get("kind") != "oauth2":
        return False
    spec, app_id = auth.get("oauth2"), record.get("app")
    modes = record.get("accountModes")
    if not isinstance(spec, Mapping) or not isinstance(app_id, str):
        return False
    if not isinstance(modes, list):
        return False
    registration, group = spec.get("registration"), spec.get("clientGroup")
    if not isinstance(registration, list) or not isinstance(group, str | None):
        return False
    methods = {method for method in registration if isinstance(method, str)}
    revocation = spec.get("revocation")
    revokes = revocation is None or (
        isinstance(revocation, Mapping)
        and revocation.get("method") == "POST"
        and revocation.get("tokenBody") == "form"
        and revocation.get("tokenField", "token") == "token"
        and revocation.get("clientAuth") == spec.get("clientAuth")
    )
    return (
        "preregistered" in methods
        and not methods & {"dcr", "cimd"}
        and "user" in modes
        and isinstance(spec.get("authorizeUrl"), str)
        and isinstance(spec.get("tokenUrl"), str)
        and spec.get("tokenBody") == "form"
        and spec.get("clientAuth") in ("basic", "body")
        and revokes
        and (
            _google_vendor_mcp_pilot(app_id, record, spec)
            or (
                app_id not in mcp_features.K2_IDS
                and group not in mcp_features.K2_GROUPS
            )
        )
        and not _microsoft_catalog_provider(app_id, record)
    )


def plan_for(app: Mapping, provider: Mapping) -> Plan | Unavailable:
    """The plan to add ``provider`` of ``app``, or why it cannot be added
    now. A record this module cannot read is refused for that provider alone
    (fail closed), never added in part."""
    try:
        # Explicitly disabled Microsoft declarations must not fall through to
        # a servable MCP/OAuth plan. Other groups keep their existing planning.
        if _microsoft_catalog_provider(app["id"], provider):
            enablement = provider.get("x-gateway", {}).get("connectionEnablement")
            if isinstance(enablement, Mapping) and enablement.get("enabled") is False:
                return Unavailable(OAUTH_NOT_ENABLED, "Not available in this release")
        from agentcc.services import connector_catalog_oauth

        oauth_plan = connector_catalog_oauth.plan_for(app, provider)
        return oauth_plan if oauth_plan is not None else _plan(app, provider)
    except (AttributeError, KeyError, TypeError, ValueError, re.error) as exc:
        logger.warning(
            "connector_catalog_record_unreadable",
            app=app.get("id"),
            provider=provider.get("id"),
            error_type=type(exc).__name__,
        )
        return Unavailable(DATA_INVALID, "the catalog record cannot be read")


_REST_URL_PREFIX = "https://{connectorsHost}"


def _is_demo_or_placeholder_rest_host(host: str) -> bool:
    return unreachable_hosts.is_demo_or_placeholder_host(
        host, include_example_domain=True
    )


def _rest_provider_targets_demo_host_without_selector(provider: Mapping) -> bool:
    return (
        unreachable_hosts.rest_provider_demo_or_placeholder_host(provider) is not None
    )


def _rest_url(app: Mapping, provider: Mapping) -> str | Unavailable:
    """The server URL of FutureAGI's own REST provider with an API key (a
    batch 9 app: Discord, Printify, ShipEngine, Adyen, OpenAI): the operator's
    ``agentcc-connectors`` runtime at ``<runtime>/<app>/mcp``, the host the
    manifest names ``{connectorsHost}``. Served only when the operator has set
    the runtime URL (``AGENTCC_CONNECTORS_RUNTIME_URL``); any other REST
    provider, or one that signs people in, is not served here."""
    from agentcc.services import connector_k2

    if _rest_provider_targets_demo_host_without_selector(provider):
        return Unavailable(
            KIND_NOT_SERVED,
            "a rest provider pointing at a public demo, sandbox, or placeholder "
            "host without a customer instance URL cannot receive credentials",
        )

    dead_origin = unreachable_hosts.rest_provider_unreachable_origin_host(provider)
    if dead_origin is not None:
        return Unavailable(
            ENDPOINT_UNREACHABLE,
            "a rest provider whose upstream API host does not resolve cannot "
            "be connected",
        )

    auth = provider.get("auth")
    template = (
        provider["transport"].get("url")
        if isinstance(provider.get("transport"), Mapping)
        else None
    )
    if (
        isinstance(auth, Mapping)
        and auth.get("kind")
        in (managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND, "none")
        and provider.get("publisher") == "futureagi"
        and provider.get("hosted") is True
        and template == f"{_REST_URL_PREFIX}/{app['id']}/mcp"
    ):
        base = connector_k2.rest_runtime_url()
        if base is None:
            return Unavailable(
                KIND_NOT_SERVED,
                "a rest provider is served by FutureAGI's connector "
                "runtime, which this deployment has not configured "
                "(AGENTCC_CONNECTORS_RUNTIME_URL)",
            )
        return f"{base}/{app['id']}/mcp"
    if (
        provider.get("id") != "futureagi-rest"
        or provider.get("publisher") != "futureagi"
        or provider.get("hosted") is not True
        or not isinstance(auth, Mapping)
        or auth.get("kind") != "api_key"
        or template != f"{_REST_URL_PREFIX}/{app['id']}/mcp"
    ):
        return Unavailable(
            KIND_NOT_SERVED,
            "a rest provider " + _KIND_REASONS["rest"],
        )
    base = connector_k2.rest_runtime_url()
    if base is None:
        return Unavailable(
            KIND_NOT_SERVED,
            "a rest provider is served by FutureAGI's connector runtime, which "
            "this deployment has not configured (AGENTCC_CONNECTORS_RUNTIME_URL)",
        )
    return f"{base}/{app['id']}/mcp"


def _on_hosted() -> bool:
    """Whether this is FutureAGI's hosted deployment: the profile or cloud
    signal the gateway configuration already uses."""
    try:
        from agentcc.gateway_configuration import is_hosted_gateway
    except ImportError:
        return os.environ.get("AGENTCC_DEPLOYMENT_PROFILE", "").strip() == "hosted"
    return is_hosted_gateway()  # type: ignore[no-any-return]


def _plan(app: Mapping, provider: Mapping) -> Plan | Unavailable:
    if "sunset" in (app["lifecycle"]["status"], provider["lifecycle"]["status"]):
        return Unavailable(SUNSET, "the vendor has retired this connector")
    kind = provider["kind"]
    rest_url: str | None = None
    if kind == "rest":
        served = _rest_url(app, provider)
        if isinstance(served, Unavailable):
            return served
        rest_url = served
    elif kind == "vendor_local" and _on_hosted():
        return Unavailable(KIND_NOT_SERVED, _LOCAL_RUNTIME_HOSTED_MESSAGE)
    elif kind != "vendor_mcp":
        reason = _KIND_REASONS.get(kind, "is not a kind the gateway serves")
        return Unavailable(KIND_NOT_SERVED, f"a {kind} provider {reason}")
    if kind == "vendor_mcp":
        bad_transport = unreachable_hosts.transport_url_bad_host(provider)
        if bad_transport is not None:
            bad_kind, _bad_host = bad_transport
            if bad_kind == "unreachable":
                return Unavailable(
                    ENDPOINT_UNREACHABLE,
                    "the vendor MCP endpoint host does not resolve in DNS",
                )
            return Unavailable(
                KIND_NOT_SERVED,
                "a vendor MCP provider pointing at a public demo, sandbox, or "
                "placeholder host cannot receive credentials",
            )
    transport = provider["transport"]
    if transport["kind"] != "http":
        return Unavailable(DATA_INVALID, "a vendor MCP server is reached over http")
    era = transport.get("era", "auto")
    if era not in SERVED_ERAS:
        return Unavailable(ERA_NOT_SERVED, f"the gateway does not serve era {era}")
    # The gateway speaks HTTP+SSE only as the 2024-11-05 era, and that era
    # only over HTTP+SSE (mcp.ClientConfig: "sse" is always 2024-11-05), so
    # the era written is the one that runs.
    variant = transport.get("variant", "streamable")
    if variant == "sse" and era in ("auto", SSE_ERA):
        transport_kind, era = "sse", SSE_ERA
    elif variant == "streamable" and era != SSE_ERA:
        transport_kind = "http"
    else:
        return Unavailable(
            DATA_INVALID, f"a {variant} server cannot speak the {era} era"
        )
    org_app = oauth2_by_org_app(provider)
    credential = _credential_plan(
        provider["auth"],
        discovered=oauth2_by_discovery(provider) or org_app,
        rest=kind == "rest",
    )
    if isinstance(credential, Unavailable):
        return credential
    declared_modes = tuple(_text(mode) for mode in provider["accountModes"])
    if AGENT not in declared_modes and credential.kind != "oauth":
        return Unavailable(PER_USER_NOT_BUILT, _PER_USER_MESSAGE)
    url_template = rest_url if rest_url is not None else _text(transport["url"])
    variables = _url_variables(
        url_template, transport.get("urlVariables", {}), credential.url_variable
    )
    if isinstance(variables, Unavailable):
        return variables
    version = _text(provider["version"])
    catalog_ref = f"{app['id']}/{provider['id']}@{version}"
    # The provider's own declared parts: the records the push places its
    # key by (the bundle refuses a repeated provider before this).
    parts = connector_catalog_parts.from_providers([provider])
    # The org's own variables filled with a placeholder, the secret one kept:
    # what the push's rule sees once the org's values are in.
    problem = credential.placement_problem(
        _URL_VARIABLE.sub(
            lambda m: m.group(0) if m.group(1) == credential.url_variable else "a",
            url_template,
        ),
        catalog_ref,
        parts,
    )
    if problem is not None:
        return _placement_unavailable(problem)
    listing = credential.listing_problem()
    if listing is not None:
        return Unavailable(LISTING_NOT_APPLIED, listing)
    section = provider["tools"]
    items = section.get("items", [])
    default_posture = _text(section["defaultPosture"])
    tools = tuple(tool_policy(tool, default_posture) for tool in items)
    # Key-based add needs a usable tool listing. OAuth registration comes before
    # an account can list tools, so it must not depend on a declared allowlist.
    # This only admits configuration; it does not grant tool access. A tool
    # that runs after an approval is allowed (ToolPolicy.needs_approval).
    if (
        credential.kind != "oauth"
        and default_posture == "deny"
        and not any(tool.gateway_posture == ALLOW for tool in tools)
    ):
        return Unavailable(
            NO_TOOL_ALLOWED,
            "the catalog denies each of its tools it does not declare, and none "
            "it declares can run at the gateway, even after an approval (each "
            "is one the catalog denies or a generic tool), so adding it would "
            "expose no tool",
        )
    settings = provider.get("x-gateway", {})
    timeout_ms = settings.get("timeoutMs")
    if timeout_ms is not None and type(timeout_ms) is not int:
        raise TypeError("x-gateway.timeoutMs")
    forward_headers = tuple(_text(h) for h in settings.get("forwardHeaders", []))
    tier = _text(provider["quality"]["tier"])
    modes = declared_modes if credential.kind == "oauth" else (AGENT,)
    if org_app:
        # Each person's own account only: the organization's one account would
        # sign in through discovery, which such a server does not offer.
        modes = ("user",)
    card = {
        "id": provider["id"],
        "version": version,
        "catalog_ref": catalog_ref,
        "kind": kind,
        "publisher": _text(provider["publisher"]),
        "vendor_status": _text(provider["vendorStatus"]["label"]),
        "tier": tier,
        "lifecycle": _text(provider["lifecycle"]["status"]),
        "account_modes": list(modes),
        "transport": transport_kind,
        "era": era,
        "url_template": url_template,
        "url_variables": [
            {
                "name": v.name,
                "description": v.description,
                "pattern": v.pattern,
                "default": v.default,
            }
            for v in variables.values()
        ],
        "credential": credential.card(),
        "tools": [
            _tool_card(tool, policy) for tool, policy in zip(items, tools, strict=True)
        ],
    }
    if credential.kind == "oauth":
        card["connect"] = {"served": True, "configure_oauth": True}
    return Plan(
        catalog_ref=catalog_ref,
        kind=kind,
        tier=tier,
        declared_modes=declared_modes,
        modes=modes,
        transport=transport_kind,
        era=era,
        url_template=url_template,
        url_variables=variables,
        credential=credential,
        tools=tools,
        default_posture=default_posture,
        timeout_ms=timeout_ms,
        forward_headers=forward_headers,
        parts=parts,
        card=card,
    )


_BASIC_FIELDS = ("basicUser", "basicRole")
_BASIC_ROLES = ("user", "password")
_BASIC_PART_FIELDS = ("prefix", "scheme", "value", "basicPassword")


def _basic_unavailable(why: str) -> Unavailable:
    return Unavailable(PARTS_NOT_APPLIED, f"the credential's HTTP Basic parts {why}")


def _basic_parts(
    parts: list, rest: bool
) -> tuple[str, tuple[SecretPart, ...]] | Unavailable | None:
    """The HTTP Basic a REST provider declares with ``basicUser`` or
    ``basicRole``, as ``(user, secret_parts)``: one secret header part with a
    fixed user (the key is the password), or two secret header parts, one
    ``basicRole`` user and one password, each sent in its own header. None
    when no part declares either. Both are for a ``rest`` provider's secret
    header parts other than Authorization, with no prefix, scheme, value or
    ``basicPassword``; the fixed user is 1 to 16 printable characters without
    ':'. Anything else is ``Unavailable``."""
    declaring = [p for p in parts if any(k in p for k in _BASIC_FIELDS)]
    if not declaring:
        return None
    if not rest:
        return _basic_unavailable("are for a rest provider only")
    secrets = [p for p in parts if p["secret"] is True]
    for part in declaring:
        if (
            part["secret"] is not True
            or part["in"] != mcp_credentials.HEADER
            or _text(part["name"]).lower() == "authorization"
            or any(k in part for k in _BASIC_PART_FIELDS)
            or all(k in part for k in _BASIC_FIELDS)
        ):
            return _basic_unavailable(
                "go in a secret header part other than Authorization, with no "
                "prefix, scheme, value or password of its own"
            )
    users = [p for p in declaring if "basicUser" in p]
    if users:
        user = users[0]["basicUser"]
        if (
            len(declaring) != 1
            or secrets != users
            or not isinstance(user, str)
            or not mcp_credential_placement.BASIC_PASSWORD.fullmatch(user)
        ):
            return _basic_unavailable(
                "are one secret part with a user of 1 to 16 printable "
                "characters without ':'"
            )
        return user, ()
    roles = [p["basicRole"] for p in secrets if "basicRole" in p]
    if len(secrets) != 2 or sorted(map(str, roles)) != ["password", "user"]:
        return _basic_unavailable(
            "are two secret parts, one with basicRole user and one with password"
        )
    return "", tuple(
        SecretPart(
            _text(p["name"]),
            p["basicRole"],
            _text(p.get("label", "")),
            _text(p.get("help", "")),
            _text(p.get("helpUrl", "")),
        )
        for p in secrets
    )


def _credential_plan(
    auth: Mapping, *, discovered: bool = False, rest: bool = False
) -> CredentialPlan | Unavailable:
    """``discovered``: the record is an ``oauth2`` one that signs each person
    in, as discovered vendor MCP OAuth (``oauth2_by_discovery``) or with the
    organization's own OAuth app (``oauth2_by_org_app``). ``rest``: the
    provider is a ``rest`` one, which may also declare one host selector in a
    header (an exact ``https://<host>`` of the customer's own) and HTTP Basic
    with ``basicUser`` or ``basicRole``."""
    kind = auth["kind"]
    if kind == "none":
        return CredentialPlan(mode="none")
    if kind == managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND:
        managed_placement: tuple[str, str, str] | None = None
        if not rest:
            raw_parts = auth.get("credentialParts")
            if isinstance(raw_parts, list) and raw_parts:
                managed_secret_parts = [
                    p
                    for p in raw_parts
                    if isinstance(p, Mapping) and p.get("secret") is True
                ]
                if len(managed_secret_parts) == 1:
                    part = managed_secret_parts[0]
                    where = _text(part.get("in", "")).lower()
                    name = _text(part.get("name", ""))
                    raw_prefix = part.get("prefix")
                    prefix = (
                        raw_prefix
                        if where == mcp_credentials.HEADER
                        and isinstance(raw_prefix, str)
                        else ""
                    )
                    if name and where in (
                        mcp_credentials.HEADER,
                        mcp_credentials.QUERY,
                    ):
                        managed_placement = (where, name, prefix)
        return CredentialPlan(
            mode="none",
            kind=managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND,
            label="Managed by Future AGI",
            help=_text(auth.get("help", "")),
            managed_by=_text(
                auth.get("managedBy", managed_connector_catalog.MANAGED_BY_PLATFORM)
            ),
            billing_model=_text(
                auth.get(
                    "billingModel", managed_connector_catalog.MANAGED_BILLING_MODEL
                )
            ),
            requires_user_key=bool(auth.get("requiresUserKey", False)),
            managed_placement=managed_placement,
        )
    if kind == "mcp_oauth" or (kind == "oauth2" and discovered):
        # auth.help: what signing in or disconnecting cannot do, for the
        # sign-in card and the Configure OAuth panel.
        return CredentialPlan(
            mode="per_user",
            kind="oauth",
            label="OAuth account",
            help=_text(auth.get("help", "")),
        )
    if kind == "oauth2":
        # Other declared OAuth (a pilot connector, Microsoft, or a shape
        # neither sign-in serves) remains separate from vendor MCP OAuth.
        return Unavailable(
            OAUTH_NOT_BUILT,
            "connecting over OAuth is not available in this release; only an API "
            "key or no credential can be connected",
        )
    if kind != "api_key":
        return Unavailable(
            AUTH_NOT_SUPPORTED,
            f"the gateway cannot send a {kind} credential in this release",
        )
    parts = auth["credentialParts"]
    secrets = [part for part in parts if part["secret"] is True]
    basic = _basic_parts(parts, rest)
    if isinstance(basic, Unavailable):
        return basic
    basic_user, secret_parts = basic or ("", ())
    # The vault stores one secret per credential, which holds several parts
    # only for HTTP Basic's user and password (``basicRole``).
    if len(secrets) != 1 and not secret_parts:
        return Unavailable(
            PARTS_NOT_APPLIED,
            "the credential has more than one secret part, and a stored "
            "credential holds one secret",
        )
    constants = []
    customer_parts = []  # type: ignore[var-annotated]
    for part in parts:
        if part["secret"] is True:
            continue
        where, name = _text(part["in"]), _text(part["name"])
        value, prefix = part.get("value"), part.get("prefix", "")
        if part.get("source") == mcp_credential_placement.CUSTOMER_SOURCE:
            # A value each customer sets: taken with the add as part_values,
            # kept as plain org config, and filled by the gateway at send time.
            if value or prefix:
                return Unavailable(
                    PARTS_NOT_APPLIED,
                    f"the credential's {name} part is set by each customer, and "
                    "the gateway fills only a bare value for it",
                )
            kind = _text(part.get("kind", ""))
            hosts = tuple(_text(h) for h in part.get("hosts", []))
            if kind and (kind != mcp_credential_placement.HOST_SELECTOR or not hosts):
                return Unavailable(
                    PARTS_NOT_APPLIED,
                    f"the credential's {name} part is a host selector the gateway "
                    "cannot hold to a vendor domain",
                )
            if (
                rest
                and kind
                and (
                    where != mcp_credentials.HEADER
                    or any(c.kind for c in customer_parts)
                )
            ):
                # A REST provider's host is one header part, and the runtime
                # takes one host.
                return Unavailable(
                    PARTS_NOT_APPLIED,
                    f"the credential's {name} part is a host selector, and a "
                    "rest provider has one, in a header",
                )
            customer_parts.append(
                CustomerPart(
                    where,
                    name,
                    _text(part.get("label", "")),
                    _text(part.get("help", "")),
                    _text(part.get("helpUrl", "")),
                    kind,
                    hosts,
                    tuple(part.get("ports", [])),
                    tuple(
                        (_text(h), _text(label))
                        for h, label in (part.get("hostLabels") or {}).items()
                        if kind
                    ),
                    rest and bool(kind),
                    host_match=_text(part.get("hostMatch", "")) if kind else "",
                    placeholder=_text(part.get("placeholder", "")),
                )
            )
            continue
        if not isinstance(value, str) or value == "":
            # Nothing carries a value the customer sets for a part that is
            # not secret, so the gateway refuses it too.
            return Unavailable(
                PARTS_NOT_APPLIED,
                f"the credential's {name} part is set by each customer, and "
                "the gateway adds only a fixed value from the catalog",
            )
        if prefix and where != mcp_credentials.HEADER:
            return Unavailable(PREFIX_NOT_APPLIED, _PREFIX_MESSAGE)
        constants.append((where, name, _text(prefix) + value))
    part = secrets[0]
    where, name, prefix = _text(part["in"]), _text(part["name"]), part.get("prefix", "")
    placement, header, declared_prefix, basic_password = where, "", "", ""
    if where != mcp_credentials.HEADER:
        # The vault puts an api_key in a query parameter or a URL variable,
        # and the gateway places it there; never with a prefix.
        if prefix or part.get("scheme"):
            return Unavailable(PREFIX_NOT_APPLIED, _PREFIX_MESSAGE)
        vault_kind = mcp_credentials.Kind.API_KEY
    elif name.lower() == "authorization":
        if part.get("scheme"):
            # Basic auth with the catalog's fixed password: the vault stores
            # the key alone as an api_key in Authorization, and the gateway
            # sends Basic base64(<key>:<password>) (credtemplate's resolve).
            if prefix or part.get("scheme") != mcp_credential_placement.SCHEME_BASIC:
                return Unavailable(PREFIX_NOT_APPLIED, _PREFIX_MESSAGE)
            password = part.get("basicPassword", "")
            if not mcp_credential_placement.BASIC_PASSWORD.fullmatch(
                password if isinstance(password, str) else ""
            ):
                return Unavailable(PREFIX_NOT_APPLIED, _PREFIX_MESSAGE)
            vault_kind, header = mcp_credentials.Kind.API_KEY, name
            declared_prefix = mcp_credential_placement.BASIC_PREFIX
            basic_password = password
        elif prefix == "Bearer ":
            # The gateway sends a vault bearer as "Authorization: Bearer <value>".
            vault_kind = mcp_credentials.Kind.BEARER
        elif prefix:
            # Another declared prefix ("Token token="): the vault stores the
            # key alone as an api_key in Authorization, and the gateway places
            # the record's prefix before it (credtemplate's resolve).
            vault_kind, header = mcp_credentials.Kind.API_KEY, name
            declared_prefix = _text(prefix)
        else:
            return Unavailable(PREFIX_NOT_APPLIED, _PREFIX_MESSAGE)
    elif prefix or part.get("scheme"):
        return Unavailable(PREFIX_NOT_APPLIED, _PREFIX_MESSAGE)
    else:
        vault_kind, header = mcp_credentials.Kind.API_KEY, name
    try:
        if placement == mcp_credentials.HEADER:
            mcp_credentials.new_secret(vault_kind, _HEADER_CHECK_VALUE, header or None)
            for held in secret_parts[1:]:
                mcp_credentials.new_secret(vault_kind, _HEADER_CHECK_VALUE, held.name)
        else:
            mcp_credentials.new_secret(
                vault_kind, _HEADER_CHECK_VALUE, placement=placement, name=name
            )
    except mcp_credentials.MCPCredentialError:
        if placement == mcp_credentials.HEADER:
            return Unavailable(
                AUTH_NOT_SUPPORTED,
                f"the gateway sets the {name} header itself, so a key cannot go there",
            )
        return Unavailable(
            PLACEMENT_NOT_APPLIED,
            f"the vault cannot store a key for the {placement} {name}",
        )
    return CredentialPlan(
        mode="shared",
        kind=str(vault_kind),
        header_name=header,
        placement=placement,
        name=(header or "Authorization")
        if placement == mcp_credentials.HEADER
        else name,
        constants=tuple(constants),
        label=_text(part.get("label", "")),
        help=_text(part.get("help", "")),
        help_url=_text(part.get("helpUrl", "")),
        prefix=declared_prefix,
        basic_password=basic_password,
        customer_parts=tuple(customer_parts),
        basic_user=basic_user,
        secret_parts=secret_parts,
    )


def _placement_unavailable(problem: tuple[str, str]) -> Unavailable:
    field, reason = problem
    where = {"url": "the URL", "catalog_ref": "the catalog record"}.get(
        field, f"the credential's {field}"
    )
    return Unavailable(
        PLACEMENT_NOT_APPLIED,
        f"the gateway cannot place the key there: {where} {reason}",
    )


def _url_variables(
    url: str, declared: Mapping, secret: str | None = None
) -> dict[str, URLVariable] | Unavailable:
    """The org's URL variables. ``secret`` is the credential's URL variable,
    which the URL holds and the gateway fills (never an org value)."""
    if any(
        name not in declared and name != secret for name in _URL_VARIABLE.findall(url)
    ):
        return Unavailable(DATA_INVALID, "the URL names a variable it does not declare")
    variables = {}
    for name, spec in declared.items():
        if spec["scope"] != "org":
            return Unavailable(
                USER_URL_VARIABLE_NOT_BUILT,
                f"the URL variable {name} is set by each person, which needs "
                "per-user connections",
            )
        default = spec.get("default")
        regex = re.compile(_text(spec["pattern"]))
        if default is not None and not regex.fullmatch(_text(default)):
            return Unavailable(
                DATA_INVALID, f"the default of {name} breaks its pattern"
            )
        variables[name] = URLVariable(
            name, _text(spec["description"]), spec["pattern"], default, regex
        )
    return variables


def tool_policy(tool: Mapping, default_posture: str) -> ToolPolicy:
    """Whether the gateway lets a declared tool through. A read-only,
    non-destructive tool whose posture is ``auto`` is allowed. ``deny`` is
    denied. A generic tool is denied too, write or not: policy sees only its
    verb, never the operation in its arguments, so an approval could not say
    what it lets run. Any other write, destructive or ``ask`` tool runs after
    an approval."""
    posture = tool.get("posture", default_posture)
    hints = tool["annotations"]
    name = _text(tool["name"])
    if posture == "deny":
        return ToolPolicy(name, DENY, POSTURE_DENY)
    if tool.get("generic") is True:
        return ToolPolicy(name, DENY, GENERIC_TOOL)
    if (
        hints["destructiveHint"] is not False
        or hints["readOnlyHint"] is not True
        or posture != "auto"
    ):
        return ToolPolicy(name, ALLOW, APPROVAL_REQUIRED)
    return ToolPolicy(name, ALLOW, None)


def listed_tool_policy(
    tool: connector_tool_listing.ListedTool,
    declared: ToolPolicy | None,
    default_posture: str,
) -> ToolPolicy:
    """Whether the gateway lets a tool the provider listed at add through.
    Its annotations decide: a read-only tool is allowed, and a write or
    destructive one runs after an approval (a missing hint is read by MCP's
    defaults).

    The catalog can only tighten that. A tool it declares keeps the declared
    posture when that denies (``tool_policy``: deny or generic) or needs an
    approval (a declared write, destructive or ask tool, even one listed as
    read-only), and a section whose ``defaultPosture`` is deny denies every
    tool it does not declare. The section's ``ask`` is EE's ask-the-user
    posture; the annotations decide such an undeclared tool, so a read-only
    one is allowed with no approval, as before approvals. A name that breaks
    MCP's tool name rule is denied, and never written to the virtual server,
    where a "*" would be a glob."""
    if not tool.valid_name:
        return ToolPolicy(tool.name, DENY, INVALID_TOOL_NAME)
    if declared is not None and declared.gateway_posture == DENY:
        return ToolPolicy(tool.name, DENY, declared.reason)
    if declared is None and default_posture == "deny":
        return ToolPolicy(tool.name, DENY, POSTURE_DENY)
    if (
        tool.destructive
        or not tool.read_only
        or (declared is not None and declared.needs_approval)
    ):
        return ToolPolicy(tool.name, ALLOW, APPROVAL_REQUIRED)
    return ToolPolicy(tool.name, ALLOW, None)


def _listed_tool_card(
    tool: connector_tool_listing.ListedTool, policy: ToolPolicy
) -> dict:
    return {
        "name": tool.name,
        "title": tool.title,
        "description": tool.description,
        "read_only": tool.read_only,
        "destructive": tool.destructive,
        "idempotent": tool.idempotent,
        "open_world": tool.open_world,
        "gateway_posture": policy.gateway_posture,
        "reason": policy.reason,
    }


def _tool_card(tool: Mapping, policy: ToolPolicy) -> dict:
    hints = tool["annotations"]
    card = {
        "name": policy.name,
        "title": _text(tool.get("title", "")),
        "description": _text(tool.get("description", "")),
    }
    for key, hint in _HINTS:
        if type(hints[hint]) is not bool:
            raise TypeError(hint)
        card[key] = hints[hint]
    card.update(gateway_posture=policy.gateway_posture, reason=policy.reason)  # type: ignore[arg-type]
    return card


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("expected a string")
    return value


# --- The bundle -------------------------------------------------------------


@dataclass(frozen=True)
class AppEntry:
    card: dict  # the app as the API shows it, without the org's state
    default_provider: str
    search_text: str
    plans: dict[str, Plan | Unavailable]  # by provider id, in bundle order


@dataclass(frozen=True)
class Bundle:
    version: str
    sha256: str
    source_commit: str
    apps: dict[str, AppEntry]  # by app id, in bundle order
    # Each provider's manifest record, by (app id, provider id): what the
    # connect flow reads of a provider's declared OAuth spec.
    providers: dict[tuple[str, str], dict] = dataclasses.field(default_factory=dict)
    # The test-only records this process hid (empty when the flag admits them):
    # what a server already saved from one is recognised by.
    test_only_apps: frozenset = frozenset()
    test_only_providers: frozenset = frozenset()


_cache_lock = threading.Lock()
_cache: tuple[tuple, Bundle] | None = None
_raw_cache: tuple[tuple, Any] | None = None


def read_bundle_json(path: Path) -> Any:
    """The parsed JSON of the bundle file. Kept, and never edited by its
    readers: this module and the catalog's views both hold its records."""
    global _raw_cache  # noqa: PLW0603 - module-level lazy cache
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    with _cache_lock:
        if _raw_cache is not None and _raw_cache[0] == key:
            return _raw_cache[1]
    payload = path.read_bytes()
    if path.suffix == ".gz":
        payload = gzip.decompress(payload)
    raw = json.loads(payload)
    with _cache_lock:
        _raw_cache = (key, raw)
    return raw


def load_bundle() -> Bundle:
    """The catalog file (``connector_catalog_parts.bundle_path``), cached by file and deployment options."""
    global _cache  # noqa: PLW0603 - module-level lazy cache
    path = connector_catalog_parts.bundle_path()
    try:
        stat = path.stat()
        from agentcc.services.connector_k2 import rest_runtime_url, runtime_url

        allow_test = os.environ.get("AGENTCC_ALLOW_TEST_CONNECTORS") == "1"
        key = (
            str(path),
            stat.st_mtime_ns,
            stat.st_size,
            stat.st_ino,
            runtime_url(),
            rest_runtime_url(),
            allow_test,
        )
        with _cache_lock:
            if _cache is not None and _cache[0] == key:
                return _cache[1]
        raw = read_bundle_json(path)
    except (OSError, ValueError) as exc:
        logger.warning(
            "connector_catalog_unavailable",
            path=str(path),
            error_type=type(exc).__name__,
        )
        raise _unavailable() from exc
    bundle = _parse_bundle(raw, allow_test=allow_test)
    with _cache_lock:
        _cache = (key, bundle)
    return bundle


def _test_only(record: dict) -> bool:
    lifecycle = record.get("lifecycle")
    return isinstance(lifecycle, dict) and lifecycle.get("status") == "test"


def _parse_bundle(raw: Any, *, allow_test: bool = False) -> Bundle:
    if not isinstance(raw, dict) or raw.get("schema") != BUNDLE_SCHEMA:
        raise _malformed(f"it is not a {BUNDLE_SCHEMA} document")
    meta = [raw.get(key) for key in ("version", "sha256", "sourceCommit")]
    if not all(isinstance(value, str) and value for value in meta):
        raise _malformed("version, sha256 or sourceCommit is missing")
    apps: dict[str, dict] = {}
    hidden_apps: set[str] = set()
    for record in _records(raw, "apps"):
        app_id = record.get("id")
        if not _is_id(app_id, _APP_ID) or app_id in apps or app_id in hidden_apps:
            raise _malformed("an app id is missing, malformed or repeated")
        if not allow_test and _test_only(record):
            hidden_apps.add(app_id)  # type: ignore[arg-type]
            continue
        apps[app_id] = record  # type: ignore[index]
    plans: dict[str, dict[str, Plan | Unavailable]] = {app_id: {} for app_id in apps}
    providers: dict[tuple[str, str], dict] = {}
    seen: set[tuple[Any, Any]] = set()
    hidden_providers: set[tuple[str, str]] = set()
    for record in _records(raw, "providers"):
        app_id, provider_id = record.get("app"), record.get("id")
        hidden = (isinstance(app_id, str) and app_id in hidden_apps) or (
            not allow_test and _test_only(record)
        )
        if (
            not isinstance(app_id, str)
            or (app_id not in apps and app_id not in hidden_apps)
            or not _is_id(provider_id, _PROVIDER_ID)
        ):
            raise _malformed("a provider names no app, or its id is malformed")
        # A repeated provider is malformed whether or not it is hidden.
        if (app_id, provider_id) in seen:
            raise _malformed(f"provider {app_id}/{provider_id} is repeated")
        seen.add((app_id, provider_id))
        if hidden:
            hidden_providers.add((app_id, provider_id))  # type: ignore[arg-type]
            continue
        if not _is_id(record.get("version"), _SEMVER):
            raise _malformed(f"provider {app_id}/{provider_id} has no semver version")
        plans[app_id][provider_id] = plan_for(apps[app_id], record)  # type: ignore[index]
        providers[(app_id, provider_id)] = record  # type: ignore[index]
    _records(raw, "platforms")
    entries = {}
    for app_id, record in apps.items():
        try:
            entries[app_id] = _app_entry(record, plans[app_id])
        except (AttributeError, KeyError, TypeError) as exc:
            raise _malformed(f"app {app_id} cannot be read") from exc
    return Bundle(  # type: ignore[misc]
        *meta,  # type: ignore[arg-type]
        apps=entries,
        providers=providers,
        test_only_apps=frozenset(hidden_apps),
        test_only_providers=frozenset(hidden_providers),
    )


def is_test_only_ref(entry: Any) -> bool:
    """Whether a saved server's ``catalog_ref`` names a test-only app or
    provider this process hides (``AGENTCC_ALLOW_TEST_CONNECTORS`` is not
    ``1``). Never raises: a server added by URL, an unreadable ref or no
    bundle is not one."""
    ref = _catalog_ref(entry) if isinstance(entry, Mapping) else None
    if ref is None:
        return False
    try:
        bundle = load_bundle()
    except ConnectorCatalogError:
        return False
    return ref[0] in bundle.test_only_apps or ref[:2] in bundle.test_only_providers


def _icon_card(icon: Any) -> dict | None:
    """The app's mark as the API shows it: inline SVG, refused unless it is
    plain shapes (``connector_icon``); its colour and where it came from."""
    if icon is None:
        return None
    light = icon["light"]
    dark = icon.get("dark", light)
    if not (connector_icon.valid_svg(light) and connector_icon.valid_svg(dark)):
        raise TypeError("an app icon is not a plain inline mark")
    source = icon["source"]
    return {
        "light": light,
        "dark": dark,
        "color": icon.get("color"),
        "source": {
            "url": _text(source["url"]),
            "license": _text(source["license"]),
            "version": _text(source["version"]),
            "fetched_at": _text(source["fetchedAt"]),
        },
    }


def _app_entry(app: Mapping, plans: dict[str, Plan | Unavailable]) -> AppEntry:
    vendor = app["vendor"]
    default = _text(app["defaultProvider"])
    icon = app.get("icon")
    card = {
        "id": app["id"],
        "name": _text(app["name"]),
        "description": _text(app["description"]),
        "vendor": {
            "name": _text(vendor["name"]),
            "domains": [_text(domain) for domain in vendor["domains"]],
        },
        "ee_category": _text(app["eeCategory"]),
        "group": _text(app["group"]),
        "categories": [_text(category) for category in app["categories"]],
        "tags": [_text(tag) for tag in app.get("tags", [])],
        "docs_url": _text(app["docsUrl"]),
        "icon": _icon_card(icon),
        "lifecycle": _text(app["lifecycle"]["status"]),
        # The default provider only when the org can add it.
        "default_provider": default if isinstance(plans.get(default), Plan) else None,
    }
    words = [card["id"], card["name"], card["description"], card["vendor"]["name"]]
    return AppEntry(
        card=card,
        default_provider=default,
        search_text=" ".join(words + card["tags"]).casefold(),
        plans=plans,
    )


def _records(raw: dict, key: str) -> list[dict]:
    records = raw.get(key)
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise _malformed(f"{key} is not a list of records")
    return records


def _is_id(value: Any, pattern: re.Pattern) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _malformed(reason: str) -> CatalogUnavailable:
    logger.warning("connector_catalog_malformed", reason=reason)
    return _unavailable()


def _unavailable() -> CatalogUnavailable:
    return CatalogUnavailable(
        CATALOG_UNAVAILABLE, "The connector catalog is not available."
    )


# --- URL variables -------------------------------------------------------------


def render_url(
    template: str,
    variables: Mapping[str, URLVariable],
    supplied: Mapping[str, Any],
    secret: str | None = None,
    *,
    operator_host: bool = False,
) -> tuple[str, dict[str, str]]:
    """The provider URL with the org's values, and those values (a default
    fills a variable the org leaves out). Each value meets the url_variables
    value rule (``_URL_VARIABLE_VALUE``) and the variable's pattern. In the
    host a value goes in as is and must leave a DNS host name that parses back
    unchanged; in the path or query it is percent-encoded (RFC 6570 simple
    expansion), so it can never add a path segment, a query parameter or a
    fragment. ``secret``, the credential's URL variable, stays ``{secret}``
    for the gateway to fill; the org can never set it. ``operator_host``: the
    host is the deployment's own connector runtime, which may be an address or
    a one-word name; a host holding an org's value is checked all the same.
    Raises ``ConnectorInvalid``."""
    unknown = sorted(set(supplied) - set(variables))
    if unknown:
        raise ConnectorInvalid(
            URL_VARIABLE_UNKNOWN,
            f"url_variables: {', '.join(unknown)} is not a variable of this provider",
        )
    values = {}
    for name, variable in variables.items():
        value = supplied.get(name, variable.default)
        if value is None:
            raise ConnectorInvalid(
                URL_VARIABLE_MISSING,
                f"url_variables.{name} is required: {variable.description}",
            )
        if not (
            isinstance(value, str)
            and _URL_VARIABLE_VALUE.fullmatch(value)
            and variable.regex.fullmatch(value)
        ):
            raise _invalid_variable(name, variable.pattern)
        values[name] = value
    scheme, _, rest = template.partition("://")
    cut = min(
        (i for i in (rest.find("/"), rest.find("?")) if i >= 0), default=len(rest)
    )
    authority, tail = rest[:cut], rest[cut:]

    def host_value(match: re.Match) -> str:
        name = match.group(1)
        if not _HOST_VALUE.fullmatch(values[name]):
            raise _invalid_variable(name, variables[name].pattern)
        return values[name]

    rendered_authority = _URL_VARIABLE.sub(host_value, authority)
    tail = _URL_VARIABLE.sub(
        lambda m: (
            m.group(0)
            if m.group(1) == secret
            else quote(values[m.group(1)], safe="-._~")
        ),
        tail,
    )
    url = f"{scheme}://{rendered_authority}{tail}"
    trusted_host = operator_host and not _URL_VARIABLE.search(authority)
    if not trusted_host and not _is_dns_host(url, rendered_authority):
        named = _URL_VARIABLE.findall(authority) or ["the host"]
        raise ConnectorInvalid(
            URL_VARIABLE_INVALID,
            f"url_variables.{named[0]} must leave the URL a DNS host name",
        )
    return url, values


def _invalid_variable(name: str, pattern: str) -> ConnectorInvalid:
    return ConnectorInvalid(
        URL_VARIABLE_INVALID,
        f"url_variables.{name} must be 1-253 printable ASCII characters with no "
        f"space and match {pattern}",
    )


def _is_dns_host(url: str, authority: str) -> bool:
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - a bad port raises ValueError here
    except ValueError:
        return False
    host = parts.hostname or ""
    if host != authority.rsplit(":", 1)[0].lower() or not _HOSTNAME.fullmatch(host):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        # WHATWG reads a host whose last label is numeric as an IPv4 address.
        return not host.rsplit(".", 1)[-1].isdigit()


# --- Reads -------------------------------------------------------------------

_CATALOG_LIST_CACHE_LOCK = threading.Lock()
_CATALOG_LIST_CACHE: dict[tuple, tuple[float, list[dict]]] = {}
_CATALOG_LIST_CACHE_TTL_SECONDS = 60.0
_CATALOG_LIST_CACHE_MAX_ENTRIES = 64


def invalidate_catalog_cache() -> None:
    """Clear the in-process filtered connector catalog snapshot cache."""
    with _CATALOG_LIST_CACHE_LOCK:
        _CATALOG_LIST_CACHE.clear()


def _catalog_env_fingerprint(active_vault_slots: set[str]) -> str:
    """Cheap fingerprint of runtime/managed/OAuth env & vault readiness."""
    relevant_env = sorted(
        (k, v)
        for k, v in os.environ.items()
        if k.startswith(
            (
                "MANAGED_VENDOR_KEY_",
                "AGENTCC_CONNECTOR_CLIENT_",
                "AGENTCC_CONNECTOR_OAUTH_",
                "AGENTCC_CONNECTORS_RUNTIME_URL",
                "AGENTCC_MCP_",
            )
        )
    )
    parts = [
        f"vault:{','.join(sorted(active_vault_slots))}",
        f"env:{hash(tuple(relevant_env))}",
        f"oauth:{mcp_features.enabled(mcp_features.UPSTREAM_OAUTH)}",
    ]
    return "|".join(parts)


def catalog_for_org(
    org: Organization,
    user: User,
    *,
    category: str | None = None,
    q: str | None = None,
    kind: str | None = None,
    tier: str | None = None,
    connected: bool | None = None,
) -> tuple[Bundle, list[dict]]:
    """The apps the org can add or has added, filtered, sorted by name."""
    bundle = load_bundle()
    servers = _org_connectors(org, user)
    disconnected = _disconnected_apps(
        org, user, [app_id for app_id in bundle.apps if not servers.get(app_id)]
    )
    active_vault_slots = managed_connector_catalog.active_managed_vault_slots()
    bundle_mtime = 0
    try:
        bundle_mtime = connector_catalog_parts.bundle_path().stat().st_mtime_ns
    except OSError:
        bundle_mtime = 0

    servers_fp = json.dumps(servers, sort_keys=True, default=str)
    cache_key = (
        str(getattr(org, "pk", "")),
        str(getattr(user, "pk", "")),
        bundle.sha256,
        bundle_mtime,
        category,
        q,
        kind,
        tier,
        connected,
        hash(servers_fp),
        frozenset(disconnected),
        _catalog_env_fingerprint(active_vault_slots),
    )
    now = time.monotonic()
    with _CATALOG_LIST_CACHE_LOCK:
        cached = _CATALOG_LIST_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _CATALOG_LIST_CACHE_TTL_SECONDS:
            return bundle, cached[1]

    needle = q.casefold() if q else None
    apps = []
    for app_id, entry in bundle.apps.items():
        card = entry.card
        if category and category not in (card["ee_category"], *card["categories"]):
            continue
        if needle and needle not in entry.search_text:
            continue
        record = _app_record(
            entry,
            servers.get(app_id, []),
            kind=kind,
            tier=tier,
            org=org,
            active_vault_slots=active_vault_slots,
        )
        if record is None:
            continue
        if connected is not None and record["connected"] != connected:
            continue
        if app_id in disconnected:
            record["disconnected"] = True
        apps.append(record)
    apps.sort(key=lambda record: (record["name"].casefold(), record["id"]))

    with _CATALOG_LIST_CACHE_LOCK:
        if len(_CATALOG_LIST_CACHE) >= _CATALOG_LIST_CACHE_MAX_ENTRIES:
            oldest_key = min(
                _CATALOG_LIST_CACHE, key=lambda k: _CATALOG_LIST_CACHE[k][0]
            )
            _CATALOG_LIST_CACHE.pop(oldest_key, None)
        _CATALOG_LIST_CACHE[cache_key] = (time.monotonic(), apps)
    return bundle, apps


def app_for_org(org: Organization, user: User, app_id: str) -> dict:
    entry = load_bundle().apps.get(app_id)
    record = None
    if entry is not None:
        servers = _org_connectors(org, user).get(app_id, [])
        record = _app_record(entry, servers, org=org)
        if (
            record is not None
            and not servers
            and _disconnected_apps(org, user, [app_id])
        ):
            record["disconnected"] = True
    if record is None:
        raise ConnectorNotFound(APP_NOT_FOUND, "No such app in the connector catalog.")
    return record


def saved_servers(org: Organization, user: User) -> dict[str, dict]:
    """The org's connector servers by server id, each with the account it uses,
    its own virtual server and whether it is connected (``_org_connectors``)."""
    return {
        card["server_id"]: card
        for cards in _org_connectors(org, user).values()
        for card in cards
    }


def connect_card(
    org: Organization,
    app_id: str,
    servers: list[dict],
    *,
    active_vault_slots: set[str] | None = None,
) -> dict | None:
    """The app with how the org can connect it here: each provider this
    deployment serves with its credential, URL variables, account modes and
    tools. None for an app without one that is not held either. ``servers`` are
    the org's servers of it. Raises ``CatalogUnavailable``."""
    entry = load_bundle().apps.get(app_id)
    if entry is None:
        return None
    return _app_record(entry, servers, org=org, active_vault_slots=active_vault_slots)


def _disconnected_apps(org: Organization, user: User, app_ids: list[str]) -> set[str]:
    if not hasattr(org, "_meta"):
        return {}  # type: ignore[return-value]
    """The apps among ``app_ids`` (none of them added now) that were connected
    and then disconnected: a stored key of the org's, or of ``user``'s own,
    for the app's server was revoked. One query; no secret is read."""
    if not app_ids:
        return set()
    return set(
        AgentccMCPCredential.objects.filter(
            Q(scope=AgentccMCPCredential.Scope.SHARED)
            | Q(scope=AgentccMCPCredential.Scope.USER, user=user),
            organization=org,
            server_id__in=app_ids,
            status=AgentccMCPCredential.Status.REVOKED,
        )
        .values_list("server_id", flat=True)
        .distinct()
    )


AUTH_KINDS = ("api_key", "oauth_dcr", "oauth_client_needed", "none")
AVAILABILITY = ("connected", "available", "needs_setup", "coming_soon")


def auth_kind(record: Mapping | None) -> str | None:
    """How an app signs in, from its default provider's record: ``api_key``
    (a key, token or basic credential the org supplies), ``oauth_dcr`` (a vendor
    sign-in that registers a client itself: discovered MCP OAuth, or oauth2 whose
    registration names dcr or cimd), ``oauth_client_needed`` (oauth2 that takes
    only a pre-registered client, the org's or ours), ``none`` (no credential),
    or None for a shape the Console has no word for (a local setup, a partner
    binding) or no provider. Never raises."""
    auth = record.get("auth") if isinstance(record, Mapping) else None
    kind = auth.get("kind") if isinstance(auth, Mapping) else None
    if kind in ("api_key", "basic", "service_account"):
        return "api_key"
    if kind == "mcp_oauth":
        return "oauth_dcr"
    if kind == "oauth2":
        oauth2 = auth.get("oauth2")  # type: ignore[union-attr]
        registration = (
            oauth2.get("registration") if isinstance(oauth2, Mapping) else None
        )
        if isinstance(registration, list) and {"dcr", "cimd"} & set(registration):
            return "oauth_dcr"
        return "oauth_client_needed"
    if kind == "none":
        return "none"
    return None


def _availability(card: Mapping, providers: list[dict], connected: bool) -> str:
    """Whether this org can use the app now: connected; coming_soon while no
    plan is served; needs_setup while the default provider's own sign-in says a
    client or registration is required (``connect.state``); else available."""
    if connected:
        return "connected"
    if card.get("status") == "coming_soon":
        return "coming_soon"
    default = card.get("default_provider")
    for provider in providers:
        if provider.get("id") == default and (
            (provider.get("connect") or {}).get("state") == "registration_required"
        ):
            return "needs_setup"
    return "available"


def _mcp_oauth(record: Mapping) -> bool:
    """Whether a provider record is vendor MCP OAuth, configured through its
    OAuth app, rather than a pilot connector's declared OAuth sign-in: auth kind
    ``mcp_oauth``, or an ``oauth2`` record ``oauth2_by_discovery`` or
    ``oauth2_by_org_app`` admits. Each plans as a per-person "oauth"
    credential."""
    auth = record.get("auth") if isinstance(record, Mapping) else None
    return isinstance(auth, Mapping) and (
        auth.get("kind") == "mcp_oauth"
        or oauth2_by_discovery(record)
        or oauth2_by_org_app(record)
    )


def _app_record(
    entry: AppEntry,
    servers: list[dict],
    *,
    kind: str | None = None,
    tier: str | None = None,
    org: Organization | None = None,
    active_vault_slots: set[str] | None = None,
) -> dict | None:
    """An app as the API shows it, or None when it is not listed: it has no
    provider the org can add now that matches ``kind`` and ``tier``, and, with
    no such filter, the org has no server of it either. An app whose every
    plan is not built yet (_NOT_BUILT) or hidden by a sign-in flag stays
    visible as coming_soon without providers, whatever the flags: they decide
    what can be connected, never whether the catalog admits the app exists.
    An app with a plan the catalog's own tool policy refuses
    (NO_TOOL_ALLOWED) is not unfinished, so this rule leaves it absent.
    It still obeys the addable-provider filters (kind, tier)."""
    app_id = entry.card["id"]
    from agentcc.services import (
        connector_catalog_oauth,
    )
    from agentcc.services import (
        microsoft_connect_gate as microsoft,
    )

    records = load_bundle().providers
    managed_key_ready = False
    providers = []
    for plan in entry.plans.values():
        if (
            not isinstance(plan, Plan)
            or not _provider_visible(
                app_id, records.get((app_id, plan.card["id"]), plan.card)
            )
            or (kind and plan.kind != kind)
            or (tier and plan.tier != tier)
        ):
            continue
        raw_rec = records.get((app_id, plan.card["id"]), {})
        # A pilot connector's sign-in card is per org; a discovered MCP OAuth
        # provider keeps its own card (configure_oauth).
        card = (
            connector_catalog_oauth.provider_card(org, plan)
            if org is not None
            and (
                (
                    plan.credential.kind == "oauth"
                    and microsoft.blocked(raw_rec, app_id=app_id)
                )
                or (plan.credential.mode == "per_user" and not _mcp_oauth(raw_rec))
            )
            else plan.card
        )
        if card is not None:
            card = copy.deepcopy(card)
            cred_obj = card.get("credential")
            if (
                isinstance(cred_obj, dict)
                and cred_obj.get("kind")
                == managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND
            ):
                provider_managed_ready = (
                    managed_connector_catalog.is_managed_provider_ready(
                        app_id,
                        raw_rec,
                        active_vault_slots=active_vault_slots,
                    )
                )
                managed_key_ready = managed_key_ready or provider_managed_ready
                card["managed_ready"] = provider_managed_ready
                cred_obj["managed_ready"] = provider_managed_ready
                card["connect"] = (
                    {"served": True, "state": "ready"}
                    if provider_managed_ready
                    else {
                        "served": False,
                        "state": "unavailable",
                        "reason": MANAGED_VENDOR_KEY_NOT_CONFIGURED,
                    }
                )
            elif isinstance(cred_obj, dict) and cred_obj.get("kind") == "oauth":
                connect = (
                    dict(card["connect"])
                    if isinstance(card.get("connect"), dict)
                    else {"served": True, "configure_oauth": True}
                )
                one_click = (
                    managed_connector_catalog.is_platform_oauth_client_configured(
                        app_id, raw_rec
                    )
                )
                if connect.get("served") is False:
                    connect["one_click_ready"] = False
                elif one_click and connect.get("state") != "registration_required":
                    connect["one_click_ready"] = True
                    connect["state"] = "ready"
                else:
                    connect["one_click_ready"] = False
                    oauth2_cfg = (
                        (raw_rec.get("auth") or {}).get("oauth2")
                        if isinstance(raw_rec, Mapping)
                        else None
                    )
                    group = (
                        str(oauth2_cfg.get("clientGroup") or app_id).strip()
                        if isinstance(oauth2_cfg, Mapping)
                        else app_id
                    )
                    if connect.get("state") != "ready":
                        connect["state"] = "registration_required"
                        connect.setdefault(
                            "reason", "platform_oauth_client_not_configured"
                        )
                        own_app = (
                            dict(connect["own_app"])
                            if isinstance(connect.get("own_app"), dict)
                            else {
                                "client_group": group,
                                "redirect_uri": "",
                                "required": True,
                            }
                        )
                        own_app["required"] = True
                        connect["own_app"] = own_app
                card["connect"] = connect
            providers.append(card)
    servers = [
        server
        for server in servers
        if _provider_visible(
            app_id,
            records.get((app_id, server.get("provider")), {}),  # type: ignore[arg-type]
        )
        and (
            mcp_features.enabled(mcp_features.UPSTREAM_OAUTH)
            or server.get("credential_mode") != "per_user"
        )
    ]
    held = [
        (plan, records.get((app_id, provider_id), {}))
        for provider_id, plan in entry.plans.items()
    ]
    # A plan a sign-in flag hides is simply not connectable here. A plan the
    # catalog's tool policy refuses keeps the app from being listed as not available.
    coming_soon = (
        bool(held)
        and not any(
            isinstance(plan, Unavailable) and plan.code == NO_TOOL_ALLOWED
            for plan, _ in held
        )
        and all(
            isinstance(plan, Unavailable) or not _provider_visible(app_id, record)
            for plan, record in held
        )
        and any(
            (not isinstance(plan, Unavailable) or plan.code in _NOT_BUILT)
            and (
                not _microsoft_catalog_provider(app_id, record)
                or _microsoft_auth_shape_valid(record)
            )
            for plan, record in held
        )
    )

    # A provider on hold (``microsoft.CODE``, which a Google pilot the gateway
    # does not serve reports too) holds the app only when no other provider of
    # it is served: Gmail's preview MCP server never hides its REST sign-in.
    def on_hold(card: Mapping) -> bool:
        connect = card.get("connect") or {}
        return connect.get("served") is False and connect.get("reason") == (
            microsoft.CODE
        )

    any_served = any(
        (card.get("connect") or {}).get("served") is not False for card in providers
    )
    coming_soon = (
        coming_soon
        or (not any_served and any(on_hold(card) for card in providers))
        or any(
            server.get("start", {}).get("reason") == microsoft.CODE
            for server in servers
        )
    )
    if not providers and (kind or tier or (not servers and not coming_soon)):
        return None
    all_unreachable = (
        coming_soon
        and bool(held)
        and not servers
        and all(
            isinstance(plan, Unavailable) and plan.code == ENDPOINT_UNREACHABLE
            for plan, _ in held
        )
    )
    rest_runtime_missing = (
        coming_soon
        and bool(held)
        and not servers
        and not all_unreachable
        and any(
            isinstance(plan, Unavailable)
            and plan.code == KIND_NOT_SERVED
            and record.get("kind") == "rest"
            and "AGENTCC_CONNECTORS_RUNTIME_URL" in plan.message
            for plan, record in held
        )
    )
    unavailable_reason = (
        unreachable_hosts.ENDPOINT_UNREACHABLE_REASON
        if all_unreachable
        else REST_RUNTIME_NOT_CONFIGURED
        if rest_runtime_missing
        else None
    )
    shown = {
        **entry.card,
        **(
            {
                "status": "coming_soon",
                "default_provider": None,
                **(
                    {"unavailable_reason": unavailable_reason}
                    if unavailable_reason
                    else {}
                ),
            }
            if coming_soon
            else {}
        ),
        "providers": providers,
        "connected": any(server["connected"] for server in servers),
        "servers": servers,
    }
    effective_default = shown.get("default_provider")
    default_card = next(
        (p for p in providers if p.get("id") == effective_default), None
    )
    if providers and (
        default_card is None
        or (any_served and on_hold(default_card))
        or (
            (default_card.get("credential") or {}).get("kind")
            == managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND
            and not managed_key_ready
        )
    ):
        fallback = next(
            (
                p
                for p in providers
                if (p.get("credential") or {}).get("kind")
                != managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND
                and (p.get("connect") or {}).get("served") is not False
            ),
            providers[0],
        )
        effective_default = fallback.get("id")
        shown["default_provider"] = effective_default

    shown["auth_kind"] = auth_kind(records.get((app_id, effective_default)))  # type: ignore[arg-type]
    shown["availability"] = _availability(shown, providers, shown["connected"])
    served_provider_records = [
        records[(app_id, p["id"])] for p in providers if (app_id, p["id"]) in records
    ]
    any_one_click_oauth = any(
        isinstance(p.get("connect"), dict)
        and p["connect"].get("one_click_ready") is True
        for p in providers
    )
    shown.update(
        managed_connector_catalog.app_auth_capabilities(
            served_provider_records,
            records.get((app_id, effective_default)),  # type: ignore[arg-type]
            managed_ready=managed_key_ready,
            one_click_oauth_ready=any_one_click_oauth,
        )
    )
    if shown.get("supports_managed_instant"):
        pricing_summary = managed_tool_pricing.get_managed_pricing_summary(app_id)
        if pricing_summary is not None:
            shown["managed_pricing"] = pricing_summary
    return shown


# The hint of a stored key the drawer shows ("••••3f9a"): its last four
# characters, kept as the credential's label when the add or a replacement
# stores it, and only for a key long enough that four characters give away
# little of it. Never more of the key, never the key itself.
KEY_HINT_CHARS = 4
_KEY_HINT_MIN_CHARS = 12
_KEY_HINT_LABEL = "Key ending "
_KEY_HINT_PATTERN = re.compile(r"^Key ending ([!-~]{4})$")


def key_hint_label(secret: mcp_credentials.Secret | None) -> str:
    """The label a stored key is saved with: "Key ending " and its last four
    characters, or "" for a key shorter than twelve characters."""
    value = secret.value if secret is not None else ""
    if not isinstance(value, str) or len(value) < _KEY_HINT_MIN_CHARS:
        return ""
    return f"{_KEY_HINT_LABEL}{value[-KEY_HINT_CHARS:]}"


def _key_hint(row: AgentccMCPCredential) -> str | None:
    match = _KEY_HINT_PATTERN.match(row.label or "")
    return match.group(1) if match else None


def _connected_by(row: AgentccMCPCredential) -> str | None:
    person = row.created_by
    if person is None:
        return None
    return (getattr(person, "name", "") or "").strip() or person.email or None


def _connection_facts(card: dict, row: AgentccMCPCredential | None) -> None:
    """Who stored the server's key and when, and the key's last four
    characters, on the server's card: never the key itself."""
    if row is None:
        return
    card["connected_by"] = _connected_by(row)
    card["connected_at"] = (row.rotated_at or row.created_at).isoformat()
    hint = _key_hint(row)
    if hint is not None:
        card["key_hint"] = hint


_SIGN_IN_PATH = "/agentcc/mcp/connect/"


def _org_connectors(org: Organization, user: User) -> dict[str, list[dict]]:
    """The org's servers that name a catalog app, by app id, each with
    whether it is connected for ``user``: one that needs no credential while
    it is enabled; a shared one while the active config references an active
    vault credential (the one the push sends); a per-user one while ``user``
    has an active credential of their own for it."""
    mcp = _active_mcp(org)
    entries = {
        server_id: (ref, entry)
        for server_id, entry in _servers(mcp).items()
        if (ref := _catalog_ref(entry)) is not None
        and mcp_features.server_visible(entry)
    }
    if not entries:
        return {}
    rows = list(
        AgentccMCPCredential.objects.filter(
            Q(scope=AgentccMCPCredential.Scope.SHARED)
            | Q(scope=AgentccMCPCredential.Scope.USER, user=user),
            organization=org,
            server_id__in=list(entries),
            status=AgentccMCPCredential.Status.ACTIVE,
        )
        .select_related("created_by")
        .defer("encrypted_secret", "encrypted_refresh")
    )
    virtual_servers = mcp.get("virtual_servers")
    virtual_servers = virtual_servers if isinstance(virtual_servers, dict) else {}
    by_app: dict[str, list[dict]] = {}
    for server_id, ((app_id, provider_id, version), entry) in sorted(entries.items()):
        credential = entry.get("credential")
        mode = (credential if isinstance(credential, dict) else {}).get(
            "mode"
        ) or "none"
        enabled = entry.get("enabled") is not False
        own = [row for row in rows if row.server_id == server_id]
        if mode == "none":
            connected = enabled
        elif mode == "shared":
            pushed = [row for row in own if mcp_credentials.pushes_credential(mcp, row)]
            connected = enabled and bool(pushed)
        elif mode == "per_user":
            connected = enabled and any(
                row.scope == AgentccMCPCredential.Scope.USER for row in own
            )
        else:
            connected = False
        vs = virtual_servers.get(server_id)
        own_vs = isinstance(vs, dict) and server_id in (vs.get("members") or [])
        card = {
            "server_id": server_id,
            "catalog_ref": f"{app_id}/{provider_id}@{version}",
            "provider": provider_id,
            "version": version,
            "credential_mode": mode,
            "enabled": enabled,
            "connected": connected,
            "virtual_server": {"slug": server_id, "id": vs.get("id")}  # type: ignore[union-attr]
            if own_vs
            else None,
        }
        tools = _stored_tools(server_id, vs) if own_vs else None  # type: ignore[arg-type]
        if tools is not None:
            card["tools"] = tools
        if mode == "shared" and connected:
            _connection_facts(card, pushed[0])
        if mode == "shared" and mcp_credentials.is_shared_oauth(entry):
            card["shared_oauth"] = True
            card["accounts"] = [
                {
                    "id": str(row.pk),
                    "scope": AgentccMCPCredential.Scope.SHARED,
                    "label": "",
                    # Nobody's own, also not of who signed it in: every Owner
                    # and Admin may end it.
                    "mine": False,
                    "status": row.status,
                    **(
                        {"disconnect_url": f"{_SIGN_IN_PATH}{server_id}/?mode=shared"}
                        if is_shared_account_admin(user, org)
                        else {}
                    ),
                }
                for row in (pushed if connected else [])
            ]
        # The customer-set parts it was added with (plain org config, never
        # a secret), so the drawer can name the host it is connected to.
        part_values = entry.get("part_values")
        if isinstance(part_values, dict) and part_values:
            card["part_values"] = {
                str(name): value
                for name, value in part_values.items()
                if isinstance(value, str)
            }
        by_app.setdefault(app_id, []).append(card)
    from agentcc.services import connector_catalog_oauth

    static_server_ids = {
        row.server_id
        for row in rows
        if row.scope == AgentccMCPCredential.Scope.USER
        and row.kind
        in {
            AgentccMCPCredential.Kind.BEARER,
            AgentccMCPCredential.Kind.API_KEY,
            AgentccMCPCredential.Kind.HEADER,
        }
    }
    shared_oauth_server_ids = {
        row.server_id
        for row in rows
        if row.scope == AgentccMCPCredential.Scope.SHARED
        and row.kind == AgentccMCPCredential.Kind.OAUTH
    }
    shared_oauth_server_ids.update(
        server_id
        for server_id, (_, entry) in entries.items()
        if isinstance(entry.get("credential"), Mapping)
        and entry["credential"].get("kind") in mcp_features.OAUTH_KINDS
    )
    connector_catalog_oauth.decorate_servers(
        org,
        user,
        by_app,
        static_server_ids=static_server_ids,
        shared_oauth_server_ids=shared_oauth_server_ids,
    )
    return by_app


def _stored_tools(server_id: str, vs: Mapping) -> list[dict] | None:
    """Each tool of ``server_id`` its own virtual server ``vs`` composes,
    excludes or denies, by name, with the access it stores as the gateway
    reads it: ``excluded`` when the exclude list names it (an exclude wins
    over an include, an approval and a rule), ``denied`` when a rule for
    every principal denies it (a deny always wins), ``approval_required``
    when the approval policy requires listed tools and lists it (with no
    require, or require none, nothing needs an approval), else ``allowed``.
    An exact ``<server_id>/<tool>`` name, as every add writes it, counts;
    another server's tool and a rule for some principals are not one tool's
    stored access.

    None whenever the card cannot read the virtual server exactly, so the
    drawer shows the catalog's tools with its note that a later edit is not
    shown: no include list, so its composed tools cannot be named; a "*" in
    an include, exclude, listed approval or every-principal deny list (the
    gateway's glob, which the virtual-server editor offers as
    ``<server>/*``); a rule with no match (it applies to every principal)
    that has a deny or allow list; an allow list for every principal; an
    override for one of this server's tools; or an approval policy other
    than listed or none (destructive reads each tool's annotations, not a
    list)."""
    prefix = f"{server_id}/"

    def names(values: Any) -> set[str]:
        return {
            value.removeprefix(prefix)
            for value in (values if isinstance(values, list) else [])
            if isinstance(value, str)
            and value.startswith(prefix)
            and connector_tool_listing.TOOL_NAME.fullmatch(value.removeprefix(prefix))
        }

    def has_pattern(values: Any) -> bool:
        return isinstance(values, list) and any(
            isinstance(value, str) and "*" in value for value in values
        )

    tools = vs.get("tools")
    include = tools.get("include") if isinstance(tools, dict) else None
    if not isinstance(include, list):
        return None
    approval = vs.get("approval")
    approval = approval if isinstance(approval, dict) else {}
    require = approval.get("require")
    if require not in (None, "", "none", "listed"):
        return None
    lists = [include, tools.get("exclude")]  # type: ignore[union-attr]
    if require == "listed":
        lists.append(approval.get("tools"))
    overrides = vs.get("overrides")
    if isinstance(overrides, dict) and any(
        isinstance(key, str) and key.startswith(prefix) for key in overrides
    ):
        return None
    access = vs.get("access")
    rules = access.get("rules") if isinstance(access, dict) else None
    denied: set[str] = set()
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        match = rule.get("match")
        if isinstance(match, dict) and any(match.values()):
            continue  # a rule for some principals
        # A match that names no key, agent or user, or no match at all,
        # applies to every principal.
        if rule.get("allow") or (not isinstance(match, dict) and rule.get("deny")):
            return None
        lists.append(rule.get("deny"))
        denied |= names(rule.get("deny"))
    if any(has_pattern(values) for values in lists):
        return None
    approved = names(approval.get("tools")) if require == "listed" else set()
    excluded = names(tools.get("exclude"))  # type: ignore[union-attr]

    def access_of(name: str) -> str:
        if name in excluded:
            return EXCLUDED
        if name in denied:
            return DENIED
        return APPROVAL_REQUIRED if name in approved else ALLOWED

    return [
        {"name": name, "access": access_of(name)}
        for name in sorted(names(include) | excluded | denied)
    ]


# --- Writes ------------------------------------------------------------------


def providers_without_sign_in(app_id: str) -> list[str]:
    """The providers of ``app_id`` the org can add with a key, or with none."""
    entry = load_bundle().apps.get(app_id)
    return sorted(
        provider_id
        for provider_id, plan in (entry.plans.items() if entry is not None else ())
        if isinstance(plan, Plan)
        and plan.credential.mode != "per_user"
        and plan.credential.kind != managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND
    )


def add_connector(
    org: Organization,
    app_id: str,
    *,
    provider_id: str | None,
    mode: str | None,
    url_variables: Mapping[str, Any],
    actor: User,
    credential: str | None = None,
    part_values: Mapping[str, Any] | None = None,
    credential_parts: Mapping[str, Any] | None = None,
) -> dict:
    """Add ``app_id`` from the catalog with the org's ``credential``, the
    secret value (None for a provider that needs none; a provider whose key is
    HTTP Basic's user and password takes ``credential_parts``, each part's
    value by its header name, instead), and ``part_values``,
    the value of each customer-set part the provider declares (an
    organization ID, a workspace slug), which are stored as plain org server
    config and filled in by the gateway at send time. Each value meets the
    url_variables value rule; an unknown name or a missing part is refused,
    and no value ever reaches a log line or an error. ``mode`` None is the
    provider's own account mode.

    It lists the provider's tools through the gateway's probe with that
    credential, and sets each tool's posture (``listed_tool_policy``).
    Then one new config version holds the server, the credential (stored in
    the vault and referenced from the server) and the connector's virtual
    server; the writer validates, saves and pushes it. The probe runs before
    the write, outside any transaction, so a slow provider holds no lock.

    Raises a ``ConnectorCatalogError`` or the writer's ``OrgConfigRejected``.
    Either way nothing is written and no credential is stored."""
    from agentcc.mcp_release_gates import require_catalog_connect

    require_catalog_connect()
    entry = load_bundle().apps.get(app_id)
    if entry is None:
        raise ConnectorNotFound(APP_NOT_FOUND, "No such app in the connector catalog.")
    if not mcp_features.app_visible(app_id, entry.card):
        raise ConnectorNotFound("not_found", "Not found.")
    provider_id = provider_id or entry.default_provider
    record = load_bundle().providers.get((app_id, provider_id), {})
    if not _provider_visible(app_id, record):
        raise ConnectorNotFound("not_found", "Not found.")
    plan = entry.plans.get(provider_id)
    if plan is None:
        raise ConnectorNotFound(PROVIDER_NOT_FOUND, f"{app_id} has no such provider.")
    if isinstance(plan, Unavailable):
        if plan.code == OAUTH_NOT_ENABLED:
            # A Microsoft provider this release does not connect: the hold's
            # own sentence, as the sign-in and the gateway say it.
            from agentcc.services import microsoft_connect_gate as microsoft

            raise ConnectorConflict(plan.code, microsoft.MESSAGE)
        raise ConnectorConflict(plan.code, f"{app_id}/{provider_id}: {plan.message}.")
    if plan.credential.kind == "oauth" and _mcp_oauth(record):
        raise ConnectorConflict(
            OAUTH_APP_REQUIRED, "Configure the OAuth app before signing in."
        )
    if mode is None:
        mode = "user" if plan.credential.mode == "per_user" else "agent"
    if mode not in plan.declared_modes:
        raise ConnectorInvalid(
            MODE_NOT_DECLARED, f"{app_id}/{provider_id} has no {mode} account mode."
        )
    if mode not in plan.modes:
        raise ConnectorConflict(PER_USER_NOT_BUILT, f"{_PER_USER_MESSAGE}.")
    checked_parts = plan.credential.checked_part_values(part_values)
    if plan.credential.mode == "per_user":
        from agentcc.services import connector_catalog_oauth

        return connector_catalog_oauth.add(  # type: ignore[no-any-return]
            org,
            app_id,
            entry,
            plan,
            mode=mode,
            values=url_variables,
            actor=actor,
            credential=credential,
        )
    url, values = render_url(
        plan.url_template,
        plan.url_variables,
        url_variables,
        plan.credential.url_variable,
        operator_host=plan.kind == "rest",
    )
    # The org's values are in: the push's rule once more, on the URL written.
    problem = plan.credential.placement_problem(
        url, plan.catalog_ref, plan.parts, checked_parts or None
    )
    if problem is not None:
        unavailable = _placement_unavailable(problem)
        raise ConnectorConflict(
            unavailable.code, f"{app_id}/{provider_id}: {unavailable.message}."
        )
    is_managed_vendor = (
        plan.credential.kind == managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND
    )
    managed_key_source: str | None = None
    if is_managed_vendor:
        if credential is not None or credential_parts is not None:
            raise ConnectorInvalid(
                CREDENTIAL_NOT_TAKEN,
                "This managed provider needs no user API key; choose the api-key "
                "provider to bring your own key.",
            )
        platform_key, managed_key_source = (
            managed_connector_catalog.resolve_platform_vendor_key(app_id)
        )
        if not platform_key:
            raise ConnectorConflict(
                MANAGED_VENDOR_KEY_NOT_CONFIGURED,
                f"{app_id}: Future AGI platform-managed key is not configured "
                "on this deployment. Connect using your own API key instead.",
            )
        secret = plan.credential.managed_secret(platform_key)
    else:
        secret = _credential_secret(plan.credential, credential, credential_parts)  # type: ignore[assignment]
        if secret is not None:
            # A key pasted with the prefix the gateway places before it would be
            # sent with it twice: refused before the provider is called.
            pasted = mcp_credentials.pasted_prefix_problem(
                secret, plan.catalog_ref, plan.parts
            )
            if pasted is not None:
                raise ConnectorInvalid(
                    CREDENTIAL_INVALID, f"credential.value: {pasted}"
                )
    # Refused before the provider is called, and again under the org lock.
    active = _active_mcp(org)
    _refuse_add(active, app_id)
    mcp_turn_on(active, org, actor)
    listing = _listing(org, plan, url, secret, checked_parts)
    # For a platform-managed connector, never persist the platform vendor key
    # into the tenant's own MCP credential vault — the gateway fetches it via
    # the internal managed vendor credential endpoint at call time.
    vault_secret = None if is_managed_vendor else secret
    declared = {tool.name: tool for tool in plan.tools}
    listed = [
        (tool, listed_tool_policy(tool, declared.get(tool.name), plan.default_posture))
        for tool in listing.tools
    ]
    # A tool the catalog denies is denied by the rule even when the provider
    # does not list it yet, so a later listing cannot bring it in.
    virtual_server = _virtual_server(
        entry.card,
        [policy for _, policy in listed]
        + [tool for tool in plan.tools if tool.gateway_posture == DENY],
    )
    if not virtual_server["tools"]["include"]:
        raise ConnectorConflict(
            NO_TOOL_ALLOWED,
            f"{app_id}/{provider_id}: none of the {listing.tool_count} tools it "
            "lists can run at the gateway, even after an approval (each is one "
            "the catalog denies or a generic tool, or its name breaks MCP's "
            "rule), so adding it would expose no tool.",
        )
    server = {
        "url": url,
        "transport": plan.transport,
        "era": plan.era,
        "catalog_ref": plan.catalog_ref,
        "credential": {"mode": plan.credential.mode},
    }
    if is_managed_vendor:
        server["managed_by_platform"] = True  # type: ignore[assignment]
        server["billing_mode"] = "managed"
    if values:
        server["url_variables"] = values
    if checked_parts:
        server["part_values"] = dict(checked_parts)
    if plan.timeout_ms is not None:
        server["timeout_ms"] = plan.timeout_ms  # type: ignore[assignment]
    if plan.forward_headers:
        server["forward_headers"] = list(plan.forward_headers)
    stored: list[AgentccMCPCredential] = []
    outcome = {"turned_on": False}

    def updater(config: AgentccOrgConfig) -> None:
        require_catalog_connect()
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        _refuse_add(mcp, app_id)
        outcome["turned_on"] = mcp_turn_on(mcp, org, actor)
        if outcome["turned_on"]:
            mcp["enabled"] = True
        _allow_server_addition(app_id, plan.catalog_ref)
        mcp["servers"] = {**_servers(mcp), app_id: copy.deepcopy(server)}
        mcp["virtual_servers"] = {
            **_virtual_servers(mcp),
            app_id: copy.deepcopy(virtual_server),
        }
        # The listing is the baseline tool revision pinning holds every later
        # change to: each tool is pinned, in this same version, to the revision
        # the gateway listed it at.
        mcp_revisions.pin_listing(mcp, app_id, listing.tools)
        config.mcp = mcp
        if vault_secret is None:
            return
        # An active shared credential of this id is one no server
        # references (the id is free, above), left by a removed server:
        # nothing pushes it, so it goes (the vault's create does the same).
        mcp_credentials.revoke_server_credentials(
            org, app_id, scope=AgentccMCPCredential.Scope.SHARED
        )
        # Bound to the origin of the URL the server is added with, where the
        # key was just listed with: the push and the probe send it
        # only there, and an unbound credential is sent nowhere.
        row = mcp_credentials.store(
            org,
            app_id,
            vault_secret,
            actor=actor,
            label=key_hint_label(vault_secret),
            origin=mcp_credentials.origin_of(url),
        )
        mcp_credentials.set_reference(
            config, app_id, row, AgentccMCPCredential.Status.ACTIVE
        )
        stored.append(row)

    with _connector_server_addition(), mcp_credentials.vault_write():
        config, warnings = write_config_version_with(
            org,
            updater,
            # The baseline, recorded with the version that set the posture.
            description=(
                f"Add connector {plan.catalog_ref} from the catalog: "
                f"{listing.tool_count} tools listed, tools_hash {listing.tools_hash}"
            ),
            user=actor,
        )
    invalidate_catalog_cache()
    logger.info(
        "connector_added",
        org_id=str(org.pk),
        catalog_ref=plan.catalog_ref,
        version=config.version,
        tool_count=listing.tool_count,
        tools_allowed=len(virtual_server["tools"]["include"]),
        tools_need_approval=len(virtual_server.get("approval", {}).get("tools", [])),
        tools_hash=listing.tools_hash,
        credential_id=str(stored[0].pk) if stored else None,
        actor_id=str(actor.pk),
    )
    return {
        "app": app_id,
        "provider": provider_id,
        "catalog_ref": plan.catalog_ref,
        "server_id": app_id,
        "mode": mode,
        "url": url,
        "url_variables": values,
        **({"part_values": dict(checked_parts)} if checked_parts else {}),
        "credential": {**plan.credential.card(), "connected": True},
        "virtual_server": {
            "slug": app_id,
            "id": config.mcp["virtual_servers"][app_id]["id"],
        },
        "tools": [
            _listed_tool_card(tool, policy) for tool, policy in listed if tool.name
        ],
        "baseline": {
            "tool_count": listing.tool_count,
            "tools_hash": listing.tools_hash,
        },
        "mcp_enabled": config.mcp.get("enabled") is True,
        "mcp_turned_on": outcome["turned_on"],
        "version": config.version,
        **(
            {
                "auth_mode": managed_connector_catalog.MANAGED_VENDOR_AUTH_KIND,
                "managed_by_platform": True,
                "billing_model": (
                    plan.credential.billing_model
                    or managed_connector_catalog.MANAGED_BILLING_MODEL
                ),
                "platform_key_source": managed_key_source,
            }
            if is_managed_vendor
            else {}
        ),
        **_gateway_write_result(warnings),
    }


def edit_part_values(
    org: Organization,
    app_id: str,
    *,
    part_values: Mapping[str, Any],
    actor: User,
) -> dict:
    """Replace the customer-set part values of the added connector ``app_id``
    (``checked_part_values``'s rules, the add's refusals). The new values are
    tried first: the provider's tools are listed once, through the gateway's
    probe, with the connector's stored key and the new values, and only a
    successful listing writes them, as a new config version (the gateway
    accepts no other write of a connector's part_values:
    connector_part_values_locked). The edit takes the same right as the add
    (an org Owner or Admin, checked by the view). A failed probe changes
    nothing. No value is logged or put in an error.

    Raises a ``ConnectorCatalogError`` or the writer's ``OrgConfigRejected``."""
    from agentcc.mcp_release_gates import require_catalog_connect

    require_catalog_connect()
    entry = load_bundle().apps.get(app_id)
    if entry is None:
        raise ConnectorNotFound(APP_NOT_FOUND, "No such app in the connector catalog.")
    if not mcp_features.app_visible(app_id, entry.card):
        raise ConnectorNotFound("not_found", "Not found.")
    active = _active_mcp(org)
    server_ids = sorted(
        sid for sid, held in _servers(active).items() if _catalog_app(held) == app_id
    )
    if not server_ids:
        raise ConnectorNotFound(
            NOT_ADDED, f"{app_id} is not added to this organization."
        )
    server_id = server_ids[0]
    held = _servers(active)[server_id]
    _, provider_id, _ = _catalog_ref(held)  # type: ignore[misc]
    plan = entry.plans.get(provider_id)
    if plan is None:
        raise ConnectorNotFound(PROVIDER_NOT_FOUND, f"{app_id} has no such provider.")
    if isinstance(plan, Unavailable):
        raise ConnectorConflict(plan.code, f"{app_id}/{provider_id}: {plan.message}.")
    if not plan.credential.customer_parts:
        raise ConnectorInvalid(
            PART_VALUE_UNKNOWN,
            f"{app_id}/{provider_id} has no customer-set part, so it has no "
            "part_values to edit.",
        )
    stored_values = held.get("part_values")
    stored_values = stored_values if isinstance(stored_values, dict) else {}
    supplied = part_values if isinstance(part_values, Mapping) else {}
    if any(
        part.kind == mcp_credential_placement.HOST_SELECTOR
        and supplied.get(part.name) != stored_values.get(part.name)
        for part in plan.credential.customer_parts
    ) and not permissions.may_change_gateway(actor, org):
        raise ConnectorForbidden(
            HOST_SELECTOR_NOT_ALLOWED,
            "Changing a host selector takes the same right as entering the key: "
            "an organization Owner or Admin.",
        )
    checked = plan.credential.checked_part_values(part_values)
    host_changed = [
        part.name
        for part in plan.credential.customer_parts
        if part.kind == mcp_credential_placement.HOST_SELECTOR
        and checked[part.name] != stored_values.get(part.name)
    ]
    url = held.get("url")
    problem = plan.credential.placement_problem(
        url,  # type: ignore[arg-type]
        plan.catalog_ref,
        plan.parts,
        checked,
    )
    if problem is not None:
        unavailable = _placement_unavailable(problem)
        raise ConnectorConflict(
            unavailable.code, f"{app_id}/{provider_id}: {unavailable.message}."
        )
    if host_changed:
        return _edit_host_selectors(
            org,
            app_id,
            plan,
            server_id=server_id,
            held=held,
            checked=checked,
            host_changed=host_changed,
            stored_values=stored_values,
            actor=actor,
        )
    credential = (
        held.get("credential") if isinstance(held.get("credential"), dict) else {}
    )
    secret_auth = None
    if credential.get("credential_id"):  # type: ignore[union-attr]
        try:
            secret_auth = mcp_credentials.probe_auth(
                org,
                credential["credential_id"],  # type: ignore[index]
                actor,
                url,  # type: ignore[arg-type]
            )
        except (
            mcp_credentials.MCPProbeURLMismatch,
            mcp_credentials.MCPProbePlacementUnsupported,
        ):
            secret_auth = None
        if secret_auth is None:
            raise ConnectorConflict(
                CREDENTIAL_REQUIRED,
                f"{app_id}/{provider_id}: the stored key cannot be tried with the "
                "new values, so they are not saved.",
            )
    try:
        listing = connector_tool_listing.list_tools_strict(
            str(org.pk),
            url,  # type: ignore[arg-type]
            transport=plan.transport,
            auth=secret_auth,
            catalog_ref=plan.catalog_ref,
            part_values=dict(checked),
        )
    except connector_tool_listing.ListingError as e:
        logger.warning(
            "connector_part_values_probe_failed",
            org_id=str(org.pk),
            catalog_ref=plan.catalog_ref,
            code=e.code,
        )
        if e.status == 404:
            raise ConnectorNotFound(e.code, str(e)) from None
        kind = ConnectorInvalid if e.status == 400 else ConnectorListingFailed
        raise kind(e.code, f"{plan.catalog_ref}: {e}.") from None

    def updater(config: AgentccOrgConfig) -> None:
        require_catalog_connect()
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        servers = _servers(mcp)
        current = servers.get(server_id)
        if current is None or _catalog_ref(current) != _catalog_ref(held):
            raise ConnectorNotFound(
                NOT_ADDED, f"{app_id} is not added to this organization."
            )
        if current.get("url") != url:
            # The server moved while the probe ran: the values were tried for
            # another URL.
            raise ConnectorConflict(
                PLACEMENT_NOT_APPLIED,
                f"{app_id}/{provider_id}: the server's URL changed while the new "
                "values were tried, so they are not saved. Edit them again.",
            )
        _refuse_moved_host_selectors(plan, current, stored_values, app_id)
        _allow_part_values_edit(server_id)
        current["part_values"] = dict(checked)
        mcp["servers"] = {**servers, server_id: current}
        config.mcp = mcp

    with _connector_part_values_edit():
        config, warnings = write_config_version_with(
            org,
            updater,
            description=(
                f"Edit the customer-set parts of connector {plan.catalog_ref}: "
                f"{listing.tool_count} tools listed, tools_hash {listing.tools_hash}"
            ),
            user=actor,
        )
    logger.info(
        "connector_part_values_edited",
        org_id=str(org.pk),
        catalog_ref=plan.catalog_ref,
        version=config.version,
        part_names=sorted(checked),
        actor_id=str(actor.pk),
    )
    return {
        "app": app_id,
        "provider": provider_id,
        "catalog_ref": plan.catalog_ref,
        "server_id": server_id,
        "part_values": dict(checked),
        "credential_detached": False,
        "version": config.version,
        **_gateway_write_result(warnings),
    }


_CONNECTION_SCOPE_TO_CREDENTIAL_MODE: dict[str, str] = {
    "personal": "per_user",
    "workspace": "shared",
}
_CREDENTIAL_MODE_TO_CONNECTION_SCOPE: dict[str, str] = {
    "per_user": "personal",
    "shared": "workspace",
}


def update_connection_scope(
    org: Organization,
    app_id: str,
    *,
    connection_scope: str,
    actor: User,
) -> dict:
    """Switch a connected app's credential mode between Personal (``per_user``)
    and Workspace (``shared``) inside the caller's organization.

    Security invariants:
    - Requires an organization gateway admin (Owner/Admin, enforced by view
      AND double-checked here via ``permissions.may_change_gateway``).
    - Scoped strictly to ``org``; never touches other tenants or promotes a
      private per-user credential into a shared credential.
    """
    from agentcc.mcp_release_gates import require_catalog_connect

    require_catalog_connect()
    if not permissions.may_change_gateway(actor, org):
        raise ConnectorForbidden(
            "forbidden",
            "Changing a connector's connection scope requires organization Owner or Admin access.",
        )

    scope_norm = str(connection_scope or "").strip().lower()
    target_mode = _CONNECTION_SCOPE_TO_CREDENTIAL_MODE.get(scope_norm)
    if target_mode is None:
        raise ConnectorInvalid(
            "invalid_connection_scope",
            "connection_scope must be 'personal' or 'workspace'.",
        )

    entry = load_bundle().apps.get(app_id)
    if entry is None:
        raise ConnectorNotFound(APP_NOT_FOUND, "No such app in the connector catalog.")
    if not mcp_features.app_visible(app_id, entry.card):
        raise ConnectorNotFound("not_found", "Not found.")

    active = _active_mcp(org)
    server_ids = sorted(
        sid for sid, held in _servers(active).items() if _catalog_app(held) == app_id
    )
    if not server_ids:
        raise ConnectorNotFound(
            NOT_ADDED, f"{app_id} is not added to this organization."
        )
    server_id = server_ids[0]
    held = _servers(active)[server_id]
    current_cred = held.get("credential")
    current_mode = (
        current_cred.get("mode") if isinstance(current_cred, dict) else None
    ) or "none"
    if current_mode == "none":
        raise ConnectorInvalid(
            "credential_mode_not_applicable",
            f"{app_id} does not use a scoped credential and cannot switch between Personal and Workspace scope.",
        )

    ref = _catalog_ref(held)
    provider_id = ref[1] if ref is not None else entry.default_provider
    plan = entry.plans.get(provider_id) or entry.plans.get(entry.default_provider)
    if isinstance(plan, Plan):
        supported_modes = plan.modes
    else:
        supported_modes = tuple(
            mode
            for candidate in entry.plans.values()
            if isinstance(candidate, Plan)
            for mode in candidate.modes
        )
    required_account_mode = "user" if target_mode == "per_user" else AGENT
    if required_account_mode not in supported_modes:
        if target_mode == "per_user":
            raise ConnectorInvalid(
                "personal_scope_not_supported",
                (
                    f"{app_id} uses a single organization API key and "
                    "cannot switch to Personal scope."
                ),
            )
        raise ConnectorInvalid(
            "workspace_scope_not_supported",
            (
                f"{app_id} only supports Personal connections and "
                "cannot switch to Workspace scope."
            ),
        )

    def updater(config: AgentccOrgConfig) -> None:
        require_catalog_connect()
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        servers = _servers(mcp)
        current = servers.get(server_id)
        if current is None or _catalog_app(current) != app_id:
            raise ConnectorNotFound(
                NOT_ADDED, f"{app_id} is not added to this organization."
            )
        cred = dict(current.get("credential") or {})
        if (cred.get("mode") or "none") == "none":
            raise ConnectorInvalid(
                "credential_mode_not_applicable",
                f"{app_id} does not use a scoped credential.",
            )
        cred["mode"] = target_mode
        if target_mode == "per_user":
            # org_config forbids credential.kind on non-shared credentials.
            cred.pop("kind", None)
        current["credential"] = cred
        mcp["servers"] = {**servers, server_id: current}
        config.mcp = mcp

    with mcp_credentials.vault_write():
        config, warnings = write_config_version_with(
            org,
            updater,
            description=(
                f"Update connection scope of connector {app_id} ({server_id}) "
                f"to {scope_norm} (credential_mode={target_mode})"
            ),
            user=actor,
        )

    logger.info(
        "connector_connection_scope_updated",
        org_id=str(org.pk),
        app_id=app_id,
        server_id=server_id,
        connection_scope=scope_norm,
        credential_mode=target_mode,
        version=config.version,
        actor_id=str(actor.pk),
    )
    return {
        "app": app_id,
        "server_id": server_id,
        "connection_scope": scope_norm,
        "credential_mode": target_mode,
        "version": config.version,
        **_gateway_write_result(warnings),
    }


def replace_credentials(
    org: Organization,
    app_id: str,
    *,
    actor: User,
    credential: str | None = None,
    credential_parts: Mapping[str, Any] | None = None,
    part_values: Mapping[str, Any] | None = None,
) -> dict:
    """Replace the key of the added connector ``app_id``, and with it its
    customer-set part values (a region, a shop host), on the same server.

    The new key and values are checked as the add checks them: the
    provider's tools are listed once, through the gateway's probe, with them,
    and only a successful listing writes anything. Then one config version
    holds the new values and a new stored key in place of the old one, which
    is revoked (every gateway replica stops it once the write commits). The
    server, its virtual server and its tools' postures stay as they are. A
    changed host selector is audited as the part-values edit audits it. A
    failed check changes nothing; no value is logged or put in an error.

    Raises a ``ConnectorCatalogError`` or the writer's ``OrgConfigRejected``."""
    from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
    from agentcc.mcp_release_gates import require_catalog_connect
    from agentcc.services.org_config_writer import lock_org

    require_catalog_connect()
    entry = load_bundle().apps.get(app_id)
    if entry is None:
        raise ConnectorNotFound(APP_NOT_FOUND, "No such app in the connector catalog.")
    if not mcp_features.app_visible(app_id, entry.card):
        raise ConnectorNotFound("not_found", "Not found.")
    active = _active_mcp(org)
    server_ids = sorted(
        sid for sid, held in _servers(active).items() if _catalog_app(held) == app_id
    )
    if not server_ids:
        raise ConnectorNotFound(
            NOT_ADDED, f"{app_id} is not added to this organization."
        )
    server_id = server_ids[0]
    held = _servers(active)[server_id]
    _, provider_id, _ = _catalog_ref(held)  # type: ignore[misc]
    plan = entry.plans.get(provider_id)
    if plan is None:
        raise ConnectorNotFound(PROVIDER_NOT_FOUND, f"{app_id} has no such provider.")
    if isinstance(plan, Unavailable):
        raise ConnectorConflict(plan.code, f"{app_id}/{provider_id}: {plan.message}.")
    if plan.credential.mode != "shared":
        raise ConnectorConflict(
            CREDENTIAL_NOT_TAKEN,
            f"{app_id}/{provider_id} has no shared key to replace.",
        )
    stored_values = held.get("part_values")
    stored_values = stored_values if isinstance(stored_values, dict) else {}
    if plan.credential.customer_parts:
        checked = plan.credential.checked_part_values(
            part_values if part_values else stored_values
        )
    else:
        checked = plan.credential.checked_part_values(part_values or None)
    host_changed = [
        part.name
        for part in plan.credential.customer_parts
        if part.kind == mcp_credential_placement.HOST_SELECTOR
        and checked.get(part.name) != stored_values.get(part.name)
    ]
    url = held.get("url")
    problem = plan.credential.placement_problem(
        url,  # type: ignore[arg-type]
        plan.catalog_ref,
        plan.parts,
        checked or None,
    )
    if problem is not None:
        unavailable = _placement_unavailable(problem)
        raise ConnectorConflict(
            unavailable.code, f"{app_id}/{provider_id}: {unavailable.message}."
        )
    secret = _credential_secret(plan.credential, credential, credential_parts)
    if secret is None:
        raise ConnectorInvalid(
            CREDENTIAL_REQUIRED,
            f"credential is required: the {plan.credential.name} key that "
            "replaces the stored one.",
        )
    pasted = mcp_credentials.pasted_prefix_problem(secret, plan.catalog_ref, plan.parts)
    if pasted is not None:
        raise ConnectorInvalid(CREDENTIAL_INVALID, f"credential.value: {pasted}")
    # The add's own key check, with the new key and values, before any write.
    listing = _listing(org, plan, url, secret, checked)  # type: ignore[arg-type]
    stored: list[AgentccMCPCredential] = []

    def updater(config: AgentccOrgConfig) -> None:
        require_catalog_connect()
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        servers = _servers(mcp)
        current = servers.get(server_id)
        if current is None or _catalog_ref(current) != _catalog_ref(held):
            raise ConnectorNotFound(
                NOT_ADDED, f"{app_id} is not added to this organization."
            )
        if current.get("url") != url:
            raise ConnectorConflict(
                PLACEMENT_NOT_APPLIED,
                f"{app_id}/{provider_id}: the server's URL changed while the new "
                "key was checked, so nothing is saved. Replace it again.",
            )
        _refuse_moved_host_selectors(
            plan, current, stored_values, app_id, except_parts=host_changed
        )
        if checked:
            _allow_part_values_edit(server_id)
            current["part_values"] = dict(checked)
        mcp["servers"] = {**servers, server_id: current}
        config.mcp = mcp
        mcp_credentials.revoke_server_credentials(
            org, server_id, scope=AgentccMCPCredential.Scope.SHARED
        )
        row = mcp_credentials.store(
            org,
            server_id,
            secret,
            actor=actor,
            label=key_hint_label(secret),
            origin=mcp_credentials.origin_of(url),
        )
        mcp_credentials.set_reference(
            config, server_id, row, AgentccMCPCredential.Status.ACTIVE
        )
        stored.append(row)
        for name in host_changed:
            AuditLog.no_workspace_objects.create(
                organization=org,
                actor=actor,
                action=getattr(
                    AuditAction,
                    "MCP_HOST_SELECTOR_CHANGED",
                    "mcp_host_selector_changed",
                ),
                scope=AuditScope.ORGANIZATION,
                target_id=row.pk,
                changes={},
                metadata={
                    "server_id": server_id,
                    "part": name,
                    "catalog_ref": plan.catalog_ref,
                    "credential_detached": False,
                },
            )

    with transaction.atomic():
        lock_org(org.pk)
        with _connector_part_values_edit(), mcp_credentials.vault_write():
            config, warnings = write_config_version_with(
                org,
                updater,
                description=(
                    f"Replace the key of connector {plan.catalog_ref}: "
                    f"{listing.tool_count} tools listed, tools_hash "
                    f"{listing.tools_hash}"
                ),
                user=actor,
            )
    logger.info(
        "connector_credentials_replaced",
        org_id=str(org.pk),
        catalog_ref=plan.catalog_ref,
        version=config.version,
        part_names=sorted(checked),
        host_changed=sorted(host_changed),
        credential_id=str(stored[0].pk) if stored else None,
        actor_id=str(actor.pk),
    )
    return {
        "app": app_id,
        "provider": provider_id,
        "catalog_ref": plan.catalog_ref,
        "server_id": server_id,
        **({"part_values": dict(checked)} if checked else {}),
        "credential": {**plan.credential.card(), "connected": True},
        "version": config.version,
        **_gateway_write_result(warnings),
    }


def _refuse_moved_host_selectors(
    plan: Plan,
    current: Mapping[str, Any],
    seen: Mapping[str, Any],
    app_id: str,
    except_parts=(),
) -> None:
    """Refuse an edit whose host selectors moved while it was being checked:
    the write under the lock carries the whole ``part_values``, so a host
    selector the edit does not change (every one, for an organization ID or
    slug edit) must still hold the value the edit read, or the write would put
    the old host back with no detach and no audit event. Names the part,
    never a value."""
    now = current.get("part_values")
    now = now if isinstance(now, Mapping) else {}
    for part in plan.credential.customer_parts:
        if (
            part.kind == mcp_credential_placement.HOST_SELECTOR
            and part.name not in except_parts
            and now.get(part.name) != seen.get(part.name)
        ):
            raise ConnectorConflict(
                PLACEMENT_NOT_APPLIED,
                f"{app_id}: the {part.name} host changed while this edit was "
                "checked, so nothing is saved. Edit the values again.",
            )


def _edit_host_selectors(
    org: Organization,
    app_id: str,
    plan: Plan,
    *,
    server_id: str,
    held: dict,
    checked: Mapping[str, str],
    host_changed: list[str],
    stored_values: Mapping[str, Any],
    actor: User,
) -> dict:
    """The edit of a connector whose host selector changes (the values are
    already checked, the right already held). The stored key was entered for
    the old host, so it is not tried or kept: the new values and the detached
    credential (needs_reauth, the key must be entered again) are written in
    one config version, with one audit event per changed host selector in
    the same transaction. The audit holds the org, the server, the part's name
    and the actor, never a value."""
    from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
    from agentcc.mcp_release_gates import require_catalog_connect
    from agentcc.services.org_config_writer import lock_org

    url = held.get("url")
    detached: list[AgentccMCPCredential] = []

    def updater(config: AgentccOrgConfig) -> None:
        require_catalog_connect()
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        servers = _servers(mcp)
        current = servers.get(server_id)
        if current is None or _catalog_ref(current) != _catalog_ref(held):
            raise ConnectorNotFound(
                NOT_ADDED, f"{app_id} is not added to this organization."
            )
        if current.get("url") != url:
            raise ConnectorConflict(
                PLACEMENT_NOT_APPLIED,
                f"{app_id}/{plan.catalog_ref.split('/', 1)[1]}: the server's URL "
                "changed while the new values were checked, so they are not "
                "saved. Edit them again.",
            )
        _refuse_moved_host_selectors(
            plan, current, stored_values, app_id, except_parts=host_changed
        )
        _allow_part_values_edit(server_id)
        current["part_values"] = dict(checked)
        mcp["servers"] = {**servers, server_id: current}
        config.mcp = mcp
        row = mcp_credentials.detach_shared_credential(config, org, server_id)
        if row is not None:
            detached.append(row)
        target = row.pk if row is not None else org.pk
        for name in host_changed:
            AuditLog.no_workspace_objects.create(
                organization=org,
                actor=actor,
                action=getattr(
                    AuditAction,
                    "MCP_HOST_SELECTOR_CHANGED",
                    "mcp_host_selector_changed",
                ),
                scope=AuditScope.ORGANIZATION,
                target_id=target,
                changes={},
                metadata={
                    "server_id": server_id,
                    "part": name,
                    "catalog_ref": plan.catalog_ref,
                    "credential_detached": row is not None,
                },
            )

    with transaction.atomic():
        lock_org(org.pk)
        with _connector_part_values_edit(), mcp_credentials.vault_write():
            config, warnings = write_config_version_with(
                org,
                updater,
                description=(
                    f"Change the host of connector {plan.catalog_ref}: the stored "
                    "key is detached and is entered again"
                ),
                user=actor,
            )
    for row in detached:
        mcp_credentials.evict_shared(row)
    logger.info(
        "connector_host_selector_changed",
        org_id=str(org.pk),
        catalog_ref=plan.catalog_ref,
        version=config.version,
        part_names=sorted(host_changed),
        credential_detached=bool(detached),
        actor_id=str(actor.pk),
    )
    return {
        "app": app_id,
        "provider": plan.catalog_ref.split("/", 1)[1].split("@", 1)[0],
        "catalog_ref": plan.catalog_ref,
        "server_id": server_id,
        "part_values": dict(checked),
        "credential_detached": True,
        "version": config.version,
        **_gateway_write_result(warnings),
    }


def _gateway_write_result(warnings, *, disconnected_app=None) -> dict:
    """Carry the revocation-only warning without hiding a failed config push."""
    from agentcc.services.mcp_shared_credential_lifecycle import (
        SHARED_CREDENTIAL_REVOCATION,
        SHARED_CREDENTIAL_REVOCATION_MESSAGE,
    )

    result = {"gateway_synced": is_gateway_synced(warnings)}
    unconfirmed = [w for w in warnings if w["code"] == GATEWAY_SYNC_FAILED]
    if not unconfirmed or any(
        w.get("operation") != SHARED_CREDENTIAL_REVOCATION for w in unconfirmed
    ):
        return result
    message = SHARED_CREDENTIAL_REVOCATION_MESSAGE
    if disconnected_app is not None:
        # Removal must still work when the app or the whole catalog is gone.
        app_name = disconnected_app
        try:
            entry = load_bundle().apps.get(disconnected_app)
        except ConnectorCatalogError:
            pass
        else:
            if entry is not None:
                app_name = entry.card["name"]
        # Applying the saved removal retires the pool entry and cancels its
        # clients (tenancy.Pool.apply/entry.retire). It does not acknowledge the
        # revision-purge obligation, which stays pending until its own retry.
        message = (
            f"{app_name} is disconnected. "
            "The gateway has not confirmed it revoked the stored key yet; "
            "it stops using it at its next config sync."
        )
    result["gateway_warning"] = message  # type: ignore[assignment]
    return result


def _credential_secret(
    credential: CredentialPlan,
    value: str | None,
    parts: Mapping[str, Any] | None = None,
) -> mcp_credentials.Secret | None:
    """The vault secret the add stores and lists the tools with, checked as
    the vault checks it; None for a provider that needs no credential.
    ``parts`` are the values of a credential of two secret parts, by header
    name. Raises ``ConnectorInvalid``, naming no value."""
    if credential.mode == "none":
        if value is not None or parts is not None:
            raise ConnectorInvalid(
                CREDENTIAL_NOT_TAKEN,
                "credential: this provider needs no credential, so none is taken.",
            )
        return None
    if credential.secret_parts:
        names = ", ".join(part.name for part in credential.secret_parts)
        if value is not None or parts is None:
            raise ConnectorInvalid(
                CREDENTIAL_INVALID,
                f"credential.parts is required: this provider's key has two "
                f"parts, {names}, and no credential.value.",
            )
        try:
            return credential.parts_secret(parts)
        except mcp_credentials.MCPCredentialError as e:
            raise ConnectorInvalid(
                CREDENTIAL_INVALID, f"credential.parts: {e}"
            ) from None
    if parts is not None:
        raise ConnectorInvalid(
            CREDENTIAL_INVALID,
            "credential.parts is not taken: this provider's key is one value.",
        )
    if value is None:
        raise ConnectorInvalid(
            CREDENTIAL_REQUIRED,
            f"credential.value is required: the {credential.name} key, which "
            "lists the provider's tools now and is stored for the organization.",
        )
    try:
        return credential.secret(value)
    except mcp_credentials.MCPCredentialError as e:
        raise ConnectorInvalid(CREDENTIAL_INVALID, f"credential.value: {e}") from None


def _listing(
    org: Organization,
    plan: Plan,
    url: str,
    secret: mcp_credentials.Secret | None,
    part_values: Mapping[str, str] | None = None,
) -> connector_tool_listing.Listing:
    declares_parts = bool(plan.credential.constants or plan.credential.customer_parts)
    # A REST provider's tools are listed by the connector runtime from its own
    # table, which says nothing about the key: the gateway checks the key with
    # the tool the provider's record declares for it, so the record is named.
    # A key of several parts (Mailjet's API key and secret key) rides in the
    # auth's parts, which the gateway holds to that record.
    rest = plan.kind == "rest"
    try:
        return connector_tool_listing.list_tools_strict(
            str(org.pk),
            url,
            transport=plan.transport,
            auth=plan.credential.listing_auth(secret) if secret is not None else None,
            # The gateway adds the provider's fixed header parts from its own
            # catalog, and finds a REST provider's verify tool in it; the
            # request never carries them. The customer-set parts
            # are the org's own values, which the gateway checks against that
            # record and sends beside the key.
            catalog_ref=plan.catalog_ref if declares_parts or rest else None,
            part_values=dict(part_values) if part_values else None,
        )
    except connector_tool_listing.ListingError as e:
        logger.warning(
            "connector_tool_listing_failed",
            org_id=str(org.pk),
            catalog_ref=plan.catalog_ref,
            code=e.code,
        )
        if e.status == 404:
            # MCP is off for the deployment: about the gateway, not the app.
            raise ConnectorNotFound(e.code, str(e)) from None
        kind = ConnectorInvalid if e.status == 400 else ConnectorListingFailed
        raise kind(e.code, f"{plan.catalog_ref}: {e}.") from None


def remove_connector(
    org: Organization, app_id: str, *, actor: User, retired_ids: Iterable[str] = ()
) -> dict:
    """Remove every org server whose ``catalog_ref`` names ``app_id`` or one of
    its ``retired_ids``, revoke their credentials, drop them from every virtual
    server's members, and remove the connector's own virtual server once it has
    no member left. A ``default`` one whose members an admin chose stays, even
    empty: without it /mcp would serve the servers the admin left out.
    Needs no catalog, so a connector the catalog dropped can still be removed.
    Raises ``ConnectorNotFound`` when the org has none."""
    from agentcc.mcp_release_gates import require_catalog_connect

    require_catalog_connect()
    removed: dict[str, list] = {}
    app_ids = {app_id, *retired_ids}

    def updater(config: AgentccOrgConfig) -> None:
        require_catalog_connect()
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        default_follows = mcp_default_server.follows_servers(mcp)
        servers = _servers(mcp)
        server_ids = sorted(
            server_id
            for server_id, entry in servers.items()
            if _catalog_app(entry) in app_ids
        )
        if not server_ids:
            raise ConnectorNotFound(
                NOT_ADDED, f"{app_id} is not added to this organization."
            )
        revoked = []
        for server_id in server_ids:
            del servers[server_id]
            _allow_server_removal(server_id)
            revoked += mcp_credentials.revoke_server_credentials(org, server_id)
        removed_vs: list[str] = []
        for vs_key in ("virtual_servers", "virtualServers"):
            virtual_servers = mcp.get(vs_key)
            if not isinstance(virtual_servers, dict):
                continue
            key_removed_vs: list[str] = []
            for slug, vs in virtual_servers.items():
                if (
                    vs_key == "virtual_servers"
                    and slug == mcp_default_server.DEFAULT_SLUG
                    and default_follows
                ):
                    continue  # the writer brings it in line with what is left
                members = vs.get("members") if isinstance(vs, dict) else None
                if not isinstance(members, list):
                    continue
                kept = [m for m in members if str(m).split("@", 1)[0] not in server_ids]
                if kept == members:
                    continue
                if not kept and slug in server_ids:
                    key_removed_vs.append(slug)
                else:
                    vs["members"] = kept
            for slug in key_removed_vs:
                del virtual_servers[slug]
                if slug not in removed_vs:
                    removed_vs.append(slug)
        mcp["servers"] = servers
        mcp_revisions.drop_stale_pins(mcp)
        config.mcp = mcp
        removed.update(servers=server_ids, virtual_servers=removed_vs, revoked=revoked)

    with _connector_server_removal():
        config, warnings = write_config_version_with(
            org, updater, description=f"Remove connector {app_id}", user=actor
        )
    logger.info(
        "connector_removed",
        org_id=str(org.pk),
        app=app_id,
        servers=removed["servers"],
        version=config.version,
        actor_id=str(actor.pk),
    )
    return {
        "app": app_id,
        "removed_servers": removed["servers"],
        "removed_virtual_servers": removed["virtual_servers"],
        "revoked_credentials": [str(pk) for pk in removed["revoked"]],
        "version": config.version,
        **_gateway_write_result(warnings, disconnected_app=app_id),
    }


def _virtual_server(app_card: Mapping, tools: list[ToolPolicy]) -> dict:
    """The connector's own virtual server: open to every principal of the
    org (agent mode, one shared account), composing only the tools that run,
    allowed or after an approval. Its approval policy lists the second
    (require listed); a rule denies each tool the posture does not allow
    (a deny always wins, even over a later, wider include). A name that
    breaks MCP's tool name rule is written to no list, a name denied once is
    never included, and a name that needs an approval once always does."""
    app_id = app_card["id"]
    allowed, approved, denied = set(), set(), set()  # type: ignore[var-annotated]
    for tool in tools:
        if not connector_tool_listing.TOOL_NAME.fullmatch(tool.name):
            continue
        if tool.gateway_posture != ALLOW:
            target = denied
        elif tool.needs_approval:
            target = approved
        else:
            target = allowed
        target.add(f"{app_id}/{tool.name}")
    approved -= denied
    virtual_server = {
        "title": app_card["name"],
        "description": app_card["description"],
        "members": [app_id],
        "tools": {"include": sorted((allowed | approved) - denied)},
    }
    if approved:
        # Each approval lets one identical call run (validity once). No
        # ttl_seconds, so the gateway's default applies (900 s). The gateway
        # refuses every call on a server whose policy it cannot apply, such
        # as validity "step" or a TTL of 0 (approvalPolicy), so nothing else
        # is set here.
        virtual_server["approval"] = {
            "require": "listed",
            "tools": sorted(approved),
            "validity": "once",
        }
    if denied:
        virtual_server["access"] = {"rules": [{"match": {}, "deny": sorted(denied)}]}
    return virtual_server


def _refuse_add(mcp: dict, app_id: str) -> None:
    """Refuse an add the org's mcp section ``mcp`` does not take: another
    spelling of a section, the app already added, its server id taken, or
    another virtual server already listing it (``_refuse_listed_elsewhere``).
    An access default of allow is no reason: the gateway serves a catalog
    connector's tools only through a virtual server that has it, never to a
    key bound to none. Whether the add may turn MCP on is ``mcp_turn_on``'s."""
    _refuse_alias_spellings(mcp)
    servers = _servers(mcp)
    if any(_catalog_app(entry) == app_id for entry in servers.values()):
        raise ConnectorConflict(
            ALREADY_ADDED,
            f"{app_id} is already added; remove it to add it with another provider.",
        )
    if app_id in servers or app_id in _virtual_servers(mcp):
        raise ConnectorConflict(
            SERVER_ID_TAKEN,
            f"mcp.servers.{app_id} or mcp.virtual_servers.{app_id} is already "
            "used by a server the organization added itself.",
        )
    _refuse_listed_elsewhere(mcp, app_id)


def _refuse_listed_elsewhere(mcp: dict, app_id: str) -> None:
    """A connector's server joins only its own virtual server, so an add is
    refused while another virtual server already lists ``app_id``, bare or
    with an account (a member typed into the config, or one a server removal
    left behind before removals dropped members): that virtual server would
    serve the connector's tools without its approvals and denied tools."""

    for slug, entry in sorted(_virtual_servers(mcp).items()):
        members = entry.get("members") if isinstance(entry, dict) else None
        if not isinstance(members, list):
            continue
        if any(_member_server(member) == app_id for member in members):
            title = entry.get("title")
            name = title.strip() if isinstance(title, str) and title.strip() else slug
            raise ConnectorConflict(
                LISTED_ELSEWHERE,
                f"The virtual server {name} already includes {app_id}. Remove it "
                "from that virtual server's members under MCP > Virtual servers, "
                "then add the connector.",
                param=f"mcp.virtual_servers.{slug}.members",
            )


def _refuse_alias_spellings(mcp: dict) -> None:
    """The writer assigns virtual-server ids under the snake_case key only, so
    an mcp section saved under another spelling is left to its admin."""
    for field in ("servers", "virtual_servers", "managed_tools"):
        aliases = sorted(field_input_names(MCPOrgConfig, field) - {field})
        present = [alias for alias in aliases if alias in mcp]
        if present:
            raise ConnectorConflict(
                MCP_CONFIG_SPELLING,
                f"mcp.{present[0]} is saved under another spelling; save it as "
                f"mcp.{field} before adding a connector.",
            )


def mcp_turn_on(mcp: Mapping, org: Organization, actor: User | None) -> bool:
    """Whether a connector save that writes the org's mcp section ``mcp``
    turns MCP on: the one rule the key add, the OAuth sign-in add and the
    OAuth app save run before they write and again under the org lock, so
    the order of saves does not change the result.

    The gateway runs an org's MCP servers only while ``mcp.enabled`` is true.
    While it is, a save leaves it as it is (False). While it is not (never
    set, set false, or not set with servers, virtual servers or managed tools
    saved), the save turns it on (True), and what is saved then runs too, as
    after the console's own switch; the console says so before the click.
    Turning MCP on is that switch, so it takes the switch's right
    (``permissions.may_change_gateway``): anyone else is refused with
    ``ConnectorForbidden``, before anything is written."""
    if mcp.get("enabled") is True:
        return False
    if not permissions.may_change_gateway(actor, org):
        raise ConnectorForbidden(
            MCP_TURN_ON_NOT_ALLOWED, MCP_TURN_ON_NOT_ALLOWED_MESSAGE
        )
    return True


def _active_mcp(org: Organization) -> dict:
    if not hasattr(org, "_meta"):
        return {}
    mcp = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .values_list("mcp", flat=True)
        .first()
    )
    return mcp if isinstance(mcp, dict) else {}


def _servers(mcp: dict) -> dict[str, dict]:
    servers = mcp.get("servers")
    if not isinstance(servers, dict):
        return {}
    return {sid: entry for sid, entry in servers.items() if isinstance(entry, dict)}


def _virtual_servers(mcp: dict) -> dict:
    virtual_servers = mcp.get("virtual_servers")
    return virtual_servers if isinstance(virtual_servers, dict) else {}


# catalog_ref under every spelling the contract reads, catalog_ref first.
_CATALOG_REF_KEYS = tuple(
    sorted(
        field_input_names(MCPServerOrgConfig, "catalog_ref"),
        key=lambda key: key != "catalog_ref",
    )
)


def _catalog_ref(entry: Mapping) -> tuple[str, str, str] | None:
    """A server's catalog_ref as (app, provider, version), or None."""
    for key in _CATALOG_REF_KEYS:
        if key in entry:
            value = entry[key]
            match = _CATALOG_REF.fullmatch(value) if isinstance(value, str) else None
            return match.groups() if match else None  # type: ignore[return-value]
    return None


def provider_record(entry: Mapping) -> dict | None:
    """The manifest record of the provider a server's ``catalog_ref`` names,
    when the loaded bundle holds that provider at the same major version;
    None for a server added by URL, an unreadable ref, a provider the bundle
    no longer has, or no bundle at all."""
    ref = _catalog_ref(entry)
    if ref is None:
        return None
    app_id, provider_id, version = ref
    try:
        record = load_bundle().providers.get((app_id, provider_id))
    except ConnectorCatalogError:
        return None
    if (
        record is None
        or str(record.get("version", "")).split(".")[0] != version.split(".")[0]
    ):
        return None
    return record


def requested_scopes(entry: Mapping) -> tuple[str, ...]:
    """The scopes a discovered sign-in (``oauth2_by_discovery``) may ask for
    on a server added from the catalog: its provider record's own list, in
    the record's order. Empty for a server added by URL, another kind of
    record, a record that lists none, a provider the bundle no longer has, or
    no bundle at all; such a sign-in asks for every scope the server's
    metadata lists. The record is the bundle's for the ref's app and
    provider, whatever version the ref names: its list only narrows what a
    sign-in asks for. Never raises."""
    ref = _catalog_ref(entry) if isinstance(entry, Mapping) else None
    if ref is None:
        return ()
    try:
        record = load_bundle().providers.get(ref[:2])
    except ConnectorCatalogError:
        return ()
    if not oauth2_by_discovery(record):  # type: ignore[arg-type]
        return ()
    scopes = record["auth"]["oauth2"].get("scopes")  # type: ignore[index]
    if not isinstance(scopes, list):
        return ()
    return tuple(scope for scope in scopes if isinstance(scope, str) and scope)


def _catalog_app(entry: Mapping) -> str | None:
    ref = _catalog_ref(entry)
    return ref[0] if ref else None


_BUNDLE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_BUNDLE_MODES = ("search", "direct")
BUNDLE_SLUG_INVALID = "bundle_slug_invalid"
BUNDLE_SLUG_CONFLICT = "bundle_slug_conflicts_connector"
BUNDLE_CONNECTORS_INVALID = "bundle_connectors_invalid"
BUNDLE_CONNECTOR_NOT_CONNECTED = "bundle_connector_not_connected"


def _qualify_tool_name(member: str, name: str) -> str:
    if name.startswith(f"{member}__") or name.startswith(f"{member}/") or "*" in name:
        return name
    return f"{member}__{name}"


def list_virtual_bundles(org: Organization) -> list[dict]:
    """List persisted multi-connector Virtual MCP bundles for ``org``."""
    active = _active_mcp(org)
    servers = _servers(active)
    vservers = _virtual_servers(active)
    bundles = []
    for slug in sorted(vservers):
        if slug in servers:
            continue  # single-connector own virtual server
        vs = vservers[slug]
        if not isinstance(vs, Mapping):
            continue
        members = [m for m in (vs.get("members") or []) if isinstance(m, str) and m]
        if not members:
            continue
        approval = vs.get("approval") if isinstance(vs.get("approval"), Mapping) else {}
        req_write = approval.get("require") in ("write", "destructive")  # type: ignore[union-attr,operator]
        bundles.append(
            {
                "slug": slug,
                "virtual_server_id": vs.get("id"),
                "endpoint_path": f"/mcp/v/{slug}",
                "title": str(vs.get("title") or slug),
                "description": str(vs.get("description") or ""),
                "members": members,
                "mode": str(vs.get("mode") or "direct"),
                "require_approval_for_write": req_write,
                "approval": dict(approval),  # type: ignore[arg-type]
            }
        )
    return bundles


def save_virtual_bundle(
    org: Organization,
    *,
    slug: str,
    title: str = "",
    description: str = "",
    connectors: list[str],
    mode: str = "search",
    require_approval_for_write: bool = True,
    actor: User,
) -> dict:
    """Persist a real Virtual MCP bundle at ``mcp.virtual_servers[slug]`` and
    push it to the gateway so ``/mcp/v/<slug>`` enforces the chosen connectors,
    discovery mode, per-connector exclusions, and write-approval switch (OME-1466).
    """

    clean_slug = (slug or "").strip().lower()
    if not _BUNDLE_SLUG_RE.fullmatch(clean_slug):
        raise ConnectorInvalid(
            BUNDLE_SLUG_INVALID,
            "Bundle slug must be 2–48 lowercase letters, digits, hyphens, or underscores.",
        )
    clean_mode = (mode or "search").strip().lower()
    if clean_mode == "router":
        clean_mode = "search"
    if clean_mode not in _BUNDLE_MODES:
        raise ConnectorInvalid(
            BUNDLE_CONNECTORS_INVALID,
            f"Unsupported bundle mode {mode!r}; use 'search' or 'direct'.",
        )
    members: list[str] = []
    seen: set[str] = set()
    for raw in connectors or []:
        cid = str(raw or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            members.append(cid)
    if not members or len(members) > 32:
        raise ConnectorInvalid(
            BUNDLE_CONNECTORS_INVALID,
            "Select between 1 and 32 connected connectors for a Virtual MCP bundle.",
        )

    clean_title = (title or "").strip()[:120] or clean_slug
    clean_desc = (description or "").strip()[:300] or (
        f"Virtual MCP bundle composing {', '.join(members)}"
    )

    def updater(config: AgentccOrgConfig) -> None:
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        servers = _servers(mcp)
        vservers = _virtual_servers(mcp)
        if clean_slug in servers:
            raise ConnectorConflict(
                BUNDLE_SLUG_CONFLICT,
                f"{clean_slug!r} is already used by a connected server; pick a distinct bundle slug.",
            )
        missing = [m for m in members if m not in servers]
        if missing:
            raise ConnectorConflict(
                BUNDLE_CONNECTOR_NOT_CONNECTED,
                f"Connect {', '.join(missing)} before adding them to a Virtual MCP bundle.",
            )

        # Preserve every member connector's baseline exclusions, denies, and
        # listed approvals so bundling never weakens a connector's policy.
        merged_excludes: set[str] = set()
        merged_approval_tools: set[str] = set()
        merged_deny_tools: set[str] = set()
        for m in members:
            own_vs = vservers.get(m)
            if not isinstance(own_vs, Mapping):
                continue
            tools_cfg = own_vs.get("tools")
            if isinstance(tools_cfg, Mapping):
                for pat in tools_cfg.get("exclude") or []:
                    if isinstance(pat, str) and pat:
                        merged_excludes.add(_qualify_tool_name(m, pat))
            appr_cfg = own_vs.get("approval")
            if isinstance(appr_cfg, Mapping):
                for tname in appr_cfg.get("tools") or []:
                    if isinstance(tname, str) and tname:
                        merged_approval_tools.add(_qualify_tool_name(m, tname))
            access_cfg = own_vs.get("access")
            if isinstance(access_cfg, Mapping):
                for rule in access_cfg.get("rules") or []:
                    if isinstance(rule, Mapping):
                        for tname in rule.get("deny") or []:
                            if isinstance(tname, str) and tname:
                                merged_deny_tools.add(_qualify_tool_name(m, tname))

        existing_vs = vservers.get(clean_slug)
        bundle_vs: dict[str, Any] = {
            **(
                {"id": existing_vs["id"]}
                if isinstance(existing_vs, Mapping) and existing_vs.get("id")
                else {}
            ),
            "title": clean_title,
            "description": clean_desc,
            "members": members,
            "mode": clean_mode,
            "naming": "prefixed",
        }
        if merged_excludes:
            bundle_vs["tools"] = {"exclude": sorted(merged_excludes)}
        if require_approval_for_write:
            bundle_vs["approval"] = {
                "require": "write",
                "validity": "once",
                **(
                    {"tools": sorted(merged_approval_tools)}
                    if merged_approval_tools
                    else {}
                ),
            }
        elif merged_approval_tools:
            bundle_vs["approval"] = {
                "require": "listed",
                "tools": sorted(merged_approval_tools),
                "validity": "once",
            }
        else:
            bundle_vs["approval"] = {"require": "none"}
        if merged_deny_tools:
            bundle_vs["access"] = {
                "rules": [{"match": {}, "deny": sorted(merged_deny_tools)}]
            }

        if mcp_turn_on(mcp, org, actor):
            mcp["enabled"] = True
        _allow_bundle_members(clean_slug, members)
        mcp["virtual_servers"] = {**vservers, clean_slug: bundle_vs}
        config.mcp = mcp

    with _connector_virtual_bundle():
        config, warnings = write_config_version_with(
            org,
            updater,
            description=(
                f"Save Virtual MCP bundle {clean_slug} "
                f"({len(members)} connectors, mode={clean_mode}, "
                f"write_approval={bool(require_approval_for_write)})"
            ),
            user=actor,
        )

    saved_vs = (config.mcp or {}).get("virtual_servers", {}).get(clean_slug, {})
    return {
        "slug": clean_slug,
        "virtual_server_id": saved_vs.get("id"),
        "endpoint_path": f"/mcp/v/{clean_slug}",
        "title": saved_vs.get("title", clean_title),
        "description": saved_vs.get("description", clean_desc),
        "members": list(saved_vs.get("members") or members),
        "mode": saved_vs.get("mode", clean_mode),
        "require_approval_for_write": bool(require_approval_for_write),
        "approval": dict(saved_vs.get("approval") or {}),
        "version": config.version,
        **_gateway_write_result(warnings),
    }
