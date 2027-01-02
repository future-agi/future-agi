"""Where the gateway places a pushed MCP credential secret, as Django checks
it at push (AM-C20 item 2; CN7, the CW1 merge).

One rule on both sides: ``check_secret`` (the gateway's credtemplate.Check)
and ``check_catalog_secret`` (its credtemplate.ForCatalogSecret) answer every
vector in
agentcc-gateway/internal/mcp/credtemplate/testdata/placement-vectors.json as
the gateway does (agentcc/tests/test_mcp_credential_placement_vectors.py and
the gateway's TestPlacementVectors read the same file, its catalog fixture
included). A secret the gateway can place is pushed; one it cannot is refused
at push naming the same field, never sent elsewhere or in part.

- An org server's secret (``mcp.servers.<id>.credential.secret``) goes in a
  header, a query parameter or a secret URL variable of the server's url, in
  one part or several (``parts``).
- A managed tool credential (``mcp.managed_tools.credentials.<id>.secret``)
  still goes only in a header (``header_only_problem``; the gateway's
  tenant.UnappliedMCPSecret), since no template call site exists for fagi.*
  servers.

A server added from the connector catalog (its ``catalog_ref``) is placed by
the parts its provider declares (AM-C22, the CW2 preamble; the gateway applies
the same rules at the admin PUT and in the MCP pool): the provider is in the
catalog, at the catalog_ref's major version; every declared secret part is
pushed, with its declared prefix; a declared constant is never pushed (the
gateway adds it from the catalog); no undeclared part is pushed. A key typed
api_key in Authorization goes after the prefix its provider declares there
(PagerDuty's "Token token="), from the catalog alone: the push carries the key
without one (authorization_prefix). The catalog
is CN6's Django copy of the bundle the gateway embeds (connector_catalog_parts);
with none, every catalog_ref is refused. Reasons never hold a value. Pure
Python: no Django import.
"""

import base64
import re
from typing import Any, NamedTuple
from urllib.parse import unquote, unquote_plus, urlsplit

MAX_PARTS = 8
MAX_VALUE_CHARS = 8192

HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$")
QUERY_NAME = re.compile(r"^[A-Za-z0-9._~-]{1,64}$")
VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
PREFIX = re.compile(r"[!#-&(-~]{1,31}( [!#-&(-~]{1,31})? ?")
# HTTP Basic auth with a fixed password the catalog declares
# (credtemplate.SchemeBasic): "Basic base64(<key>:<password>)", only in
# Authorization. The password is 1 to 16 printable characters without ':'.
SCHEME_BASIC = "basic"
BASIC_PREFIX = "Basic "
BASIC_PASSWORD = re.compile(r"[!-9;-~]{1,16}")
# A catalog_ref, <app-id>/<provider-id>@<major>.<minor>.<patch> (AM-C9;
# credtemplate.ParseRef), matched whole.
CATALOG_REF = re.compile(
    r"([a-z][a-z0-9-]{1,39})/([a-z][a-z0-9-]{1,23})"
    r"@((?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*))"
)
CATALOG_REF_FIELD = "catalog_ref"
# The field a customer-set part's refusal names: the server's part_values
# (credtemplate: "part_values"), and the rule for one value, as a url_variables
# value: 1-253 printable ASCII, no space.
PART_VALUES_FIELD = "part_values"
CUSTOMER_SOURCE = "customer"
CUSTOMER_VALUE = re.compile(r"[!-~]{1,253}")
HOST_SELECTOR = "host_selector"
# One label of a DNS host in lower case (an xn-- A-label is one), and the path
# a host selector's value may carry: unreserved characters only.
_HOST_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_HOST_PATH = re.compile(r"(?:/[A-Za-z0-9._~-]*)*")
# A port as a client writes it: plain decimal, no sign, no leading zero.
_PORT = re.compile(r"[1-9][0-9]{0,4}")
MAX_CUSTOMER_VALUE_CHARS = 253

# Headers the gateway sets itself on an upstream hop, so a credential part
# never uses one (credtemplate/part.go). The vault refuses them at create;
# the gateway's TestReservedHeadersCoverEveryList holds this list to its own.
_RESERVED_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "expect",
        "host",
        "keep-alive",
        "last-event-id",
        "mcp-method",
        "mcp-name",
        "mcp-protocol-version",
        "mcp-session-id",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "traceparent",
        "tracestate",
    }
)
RESERVED_HEADER_PREFIXES = ("mcp-", "x-agentcc-", "x-omega-")

# A {name} placeholder, raw or percent-escaped, as Go sees it in a path or
# query; RAW_VAR is the unescaped form.
VAR = re.compile(r"(?:\{|%7[Bb])([A-Za-z_][A-Za-z0-9_]{0,31})(?:\}|%7[Dd])")
RAW_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")


def reserved_header(name):
    """Whether a credential part may never use the header ``name``."""
    n = name.lower()
    return n in _RESERVED_HEADERS or n.startswith(RESERVED_HEADER_PREFIXES)


def secret_header(typ, header, reference_header):
    """The header the gateway sends a secret that states no placement in
    (MC.4; credtemplate.SecretHeader): Authorization, as a bearer token, for
    type bearer or when neither the secret nor the server credential names a
    header; otherwise the secret's header, or failing that the credential's."""
    header = header or reference_header or ""
    if typ == "bearer" or not header:
        return "Authorization"
    return header


def header_only_problem(secret, reference_header=None):
    """``(field, reason)`` for a secret a header-only path cannot apply as it
    states, or None: a managed tool credential's rule (the gateway's
    tenant.UnappliedMCPSecret). It refuses ``parts``, ``in`` other than
    header, and a ``name`` under a header placement that is not the header the
    secret is sent in, compared case-insensitively."""
    if not isinstance(secret, dict):
        return None
    if secret.get("parts"):
        return (
            "parts",
            "a credential in more than one part is not applied to a managed tool "
            "server, so it is refused, never sent in part",
        )
    placement = secret.get("in")
    if placement not in (None, "header"):
        return (
            "in",
            f'"{placement}" is a placement a managed tool server does not apply: '
            "it sends a pushed MCP credential only in a header, so the credential "
            "is refused, never sent as a bearer header",
        )
    name = secret.get("name")
    if name:
        header = secret_header(
            secret.get("type"), secret.get("header"), reference_header
        )
        if not isinstance(name, str) or name.lower() != header.lower():
            return (
                "name",
                f'"{name}" is not the header the gateway sends the credential in '
                f"({header}): a header placement's name must be its header",
            )
    return None


def _check_value(v):
    if not isinstance(v, str) or v == "":
        return "is empty"
    if len(v) > MAX_VALUE_CHARS:
        return "is longer than 8192 characters"
    if v.strip() != v:
        return "has surrounding spaces"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in v):
        return "has a control character"
    return None


def _check_part(where, name, value, prefix="", basic=""):
    """(sub-field, reason) for one part's own fields, or None
    (credtemplate's checkPart). ``basic`` is the Basic password of a part the
    catalog declares with scheme basic."""
    if where == "header":
        if not isinstance(name, str) or not HEADER_NAME.fullmatch(name):
            return "name", "is not an HTTP header name of at most 64 characters"
        if reserved_header(name):
            return (
                "name",
                "is a header the gateway sets itself, so a credential never uses it",
            )
        if prefix and not PREFIX.fullmatch(prefix):
            return (
                "prefix",
                "is not printable characters other than quotes, with at most one "
                "space inside and at most one at the end",
            )
        if basic and name.lower() != "authorization":
            return (
                "name",
                "is not Authorization: Basic auth goes only in Authorization",
            )
    elif where == "query":
        if not isinstance(name, str) or not QUERY_NAME.fullmatch(name):
            return "name", "is not a query parameter name"
    elif where == "url_variable":
        if not isinstance(name, str) or not VAR_NAME.fullmatch(name):
            return "name", "is not a URL variable name"
    else:
        return "in", "is not header, query or url_variable"
    if prefix and where != "header":
        return "prefix", "only a header part has a prefix"
    reason = _check_value(value)
    if reason:
        return "value", reason
    if basic:
        if where != "header":
            return "name", "is not a header: Basic auth goes only in Authorization"
        if prefix != BASIC_PREFIX:
            return "prefix", 'is not "Basic ": a Basic part carries no other prefix'
        if not BASIC_PASSWORD.fullmatch(basic):
            return (
                "value",
                "is a Basic auth password that is not 1 to 16 printable "
                "characters without ':'",
            )
        if ":" in value:
            return "value", "has a colon, which Basic auth cannot carry in a key"
    return None


class _Part(NamedTuple):
    """One part of a credential and where it goes (credtemplate.Part), with
    the fields a refusal names it by (credtemplate's fieldNames)."""

    where: str
    name: str
    value: Any
    at: str = ""  # "" for the secret's own part, "parts[i]." for the others
    name_field: str = "name"  # the field holding the part's name
    prefix: str = ""  # "Bearer " before the value of an Authorization part
    basic: str = ""  # the catalog's Basic password, with prefix "Basic "
    fixed: str = ""  # every field of a catalog constant: "catalog_ref"

    def field(self, sub):
        if self.fixed:
            return self.fixed
        return self.at + (self.name_field if sub == "name" else sub)

    def key(self):
        """Header names compare case-insensitively; query and variable names
        exactly."""
        return (self.where, self.name.lower() if self.where == "header" else self.name)


def _first_part(secret, reference_header):
    """The secret's own part as (in, name, value) and the field its name is
    reported under, or (field, reason)."""
    typ = secret.get("type")
    if typ not in ("bearer", "api_key"):
        return "type", "is not bearer or api_key"
    where = secret.get("in") or ""
    name = secret.get("name") or ""
    header = secret.get("header") or ""
    value = secret.get("value")
    if where == "" or (where == "header" and not name):
        h = secret_header(typ, header, reference_header)
        if name and name.lower() != h.lower():
            return (
                "name",
                "is not the header the credential is sent in: a header placement's "
                "name is its header",
            )
        return ("header", h, value), "header"
    if where == "header":
        if header and header.lower() != name.lower():
            return "header", "is not name: in header carries its header in both"
        if not header and reference_header and reference_header.lower() != name.lower():
            return "name", "is not the credential's header"
        if typ == "bearer" and name.lower() != "authorization":
            return (
                "name",
                "is not Authorization: a bearer credential goes only in Authorization",
            )
        return ("header", name, value), "name"
    if where in ("query", "url_variable"):
        if typ != "api_key":
            return (
                "type",
                "is not api_key: only an api_key credential goes in a query "
                "parameter or a URL variable",
            )
        if header:
            return (
                "header",
                "is set, but this placement places the credential by name, never in "
                "a header",
            )
        if not name:
            return "name", "is required"
        return (where, name, value), "name"
    return "in", "is not header, query or url_variable"


# Keys of a pushed secret or part that would set the Basic password or scheme.
# Both come from the catalog's declaration alone (credtemplate has no such
# field, and the gateway's decode refuses the key).
_CATALOG_ONLY_KEYS = ("basicPassword", "basic_password", "scheme", "basic")


def _parts(secret, reference_header):
    """The pushed parts, the secret's own first, each checked
    (credtemplate.Parts): [_Part], or (field, reason)."""
    for key in _CATALOG_ONLY_KEYS:
        if key in secret:
            return key, "is set by the catalog alone, never by a push"
    for i, p in enumerate(secret.get("parts") or []):
        for key in _CATALOG_ONLY_KEYS:
            if isinstance(p, dict) and key in p:
                return (
                    f"parts[{i}].{key}",
                    "is set by the catalog alone, never by a push",
                )
    first = _first_part(secret, reference_header)
    if isinstance(first[0], str):
        return first
    (where, name, value), name_field = first
    bad = _check_part(where, name, value)
    if bad:
        sub, reason = bad
        return (name_field if sub == "name" else sub), reason
    # A value in Authorization goes as "Bearer <value>". After its own
    # checks, the first part's name is reported under "header" only when
    # the secret states no placement (credtemplate's pushedFields).
    prefix = "Bearer " if where == "header" and name.lower() == "authorization" else ""
    out = [
        _Part(where, name, value, "", "name" if secret.get("in") else "header", prefix)
    ]
    extra = secret.get("parts") or []
    if len(extra) > MAX_PARTS - 1:
        return "parts", "has more than 7 entries: a credential has at most 8 parts"
    for i, p in enumerate(extra):
        at = f"parts[{i}]."
        pin, pname, pvalue = p.get("in"), p.get("name"), p.get("value")
        if (
            pin == "header"
            and isinstance(pname, str)
            and pname.lower() in ("authorization", "proxy-authorization")
        ):
            return (
                at + "name",
                "only the credential's first part, which has a type, goes there",
            )
        bad = _check_part(pin, pname, pvalue)
        if bad:
            return at + bad[0], bad[1]
        out.append(_Part(pin, pname, pvalue, at))
    return out


def _url_problem(url, parts):
    """(field, reason) for a server url the parts cannot be placed in, or
    None."""
    if not isinstance(url, str) or "#" in url:
        return "url", "has a fragment, which is never sent"
    split = urlsplit(url)
    netloc = split.netloc
    if split.scheme not in ("http", "https"):
        return "url", "is not an http or https URL"
    if not netloc or any(c in netloc for c in "{}%"):
        return "url", "has no host, or a {variable} in the host, port or user info"
    if "@" in netloc:
        return "url", "has user info"
    host_port = netloc.rsplit("]", 1)[-1]
    if ":" in host_port:
        port = host_port.rsplit(":", 1)[1]
        if port and not port.isdigit():
            return "url", "does not parse as a URL"
    path, query = split.path, split.query
    in_path = VAR.findall(path)
    if len(RAW_VAR.findall(unquote(path))) != len(in_path):
        return "url", "spells a {variable} with escapes inside its name"
    variables: dict[str, Any] = {}
    for part in parts:
        if part.where == "url_variable":
            variables.setdefault(part.name, part)
    used = set()
    for name in in_path + VAR.findall(query):
        if name not in variables:
            return "url", "has a placeholder that no credential part fills"
        used.add(name)
    for name, part in variables.items():
        if name not in used:
            return (
                part.field("name"),
                "names a variable the server's URL does not hold in its path or query",
            )
    for seg in path.split("/"):
        names = VAR.findall(seg)
        if names:
            rendered = unquote(VAR.sub(lambda m: "\0" + m.group(1) + "\0", seg))
            rendered = re.sub(
                r"\0(\w+)\0", lambda m: variables[m.group(1)].value, rendered
            )
            if rendered in (".", ".."):
                return (
                    variables[names[0]].field("value"),
                    "would make the path segment . or ..",
                )
    for seg in [s for s in query.split("&") if s]:
        key = unquote_plus(seg.split("=", 1)[0])
        for part in parts:
            if part.where == "query" and part.name == key:
                return (
                    part.field("name"),
                    "is a query parameter the server's URL already sets",
                )
    return None


def _placed_problem(url, parts):
    """(field, reason) for parts the gateway cannot place on ``url``
    (credtemplate's compile: their number, a second part under one name, and
    the url), or None."""
    if not parts or len(parts) > MAX_PARTS:
        return "parts", "a credential has 1 to 8 parts"
    seen = set()
    for part in parts:
        if part.key() in seen:
            return part.field("name"), "is a second part under the same name"
        seen.add(part.key())
    return _url_problem(url, parts)


def check_secret(url, secret, reference_header=""):
    """None when the gateway places an org server's ``secret`` for ``url``
    exactly as stated, else (field, reason): field relative to the pushed
    MCPCredentialSecret ("in", "name", "parts[1].name", ...) or "url"."""
    if not isinstance(secret, dict):
        return None
    parts = _parts(secret, reference_header or "")
    if isinstance(parts, tuple):
        return parts
    return _placed_problem(url, parts)


def _major(version):
    return version.split(".", 1)[0]


def check_catalog_secret(
    url, secret, reference_header, catalog_ref, catalog, part_values=None
):
    """``check_secret`` for a server added from the catalog: None when the
    gateway places ``secret`` for ``url`` by the parts the provider
    ``catalog_ref`` names declares in ``catalog`` (a
    connector_catalog_parts.CatalogParts; None is no catalog), else (field,
    reason), field as check_secret's or "catalog_ref". The gateway's
    credtemplate.ForCatalogSecret, refusal for refusal: the pushed parts are
    checked first; then no catalog, a catalog_ref that does not parse, a
    provider the catalog does not have, or another major version; then each
    declared part in declared order (a secret part not pushed, or pushed with
    another prefix; a constant pushed, or with no value or a malformed one);
    then a pushed part the provider does not declare; then the parts as
    placed, constants included, on the url. With no catalog_ref it is
    check_secret."""
    if not catalog_ref:
        return check_secret(url, secret, reference_header)
    if not isinstance(secret, dict):
        return None
    pushed = _parts(secret, reference_header or "")
    if isinstance(pushed, tuple):
        return pushed
    if catalog is None:
        return (
            CATALOG_REF_FIELD,
            "names a catalog provider, but no connector catalog is loaded, so the "
            "parts it declares cannot be applied",
        )
    match = CATALOG_REF.fullmatch(catalog_ref) if isinstance(catalog_ref, str) else None
    if match is None:
        return (
            CATALOG_REF_FIELD,
            "is not <app-id>/<provider-id>@<major>.<minor>.<patch>",
        )
    app, provider, version = match.groups()
    found = catalog.credential_parts(app, provider)
    if found is None:
        return (
            CATALOG_REF_FIELD,
            f"names {app}/{provider}, which the connector catalog does not have",
        )
    loaded, declared = found
    if _major(loaded) != _major(version):
        return (
            CATALOG_REF_FIELD,
            f"is version {version}, and the catalog has {loaded}, another major "
            "version",
        )
    bad = _declaration_problem(declared, f"{app}/{provider}")
    if bad is not None:
        return bad
    unknown = _unknown_part_value(declared, part_values)
    if unknown is not None:
        return PART_VALUES_FIELD, (
            f"names {unknown}, which {app}/{provider} does not declare as a "
            "customer-set part"
        )
    if declared:
        pushed = _resolve(
            pushed, declared, f"{app}/{provider}", secret.get("type"), part_values
        )
        if isinstance(pushed, tuple):
            return pushed
    return _placed_problem(url, pushed)


_BLOCKED_SELF_HOSTED_HOSTS = frozenset(
    {
        "moodledemo.net",
        "ci.jenkins.io",
        "meta.discourse.org",
        "dev.coder.com",
        "registry.goharbor.io",
        "try.access.worldpay.com",
        "codeberg.org",
        "ci.woodpecker-ci.org",
        "gerrit-review.googlesource.com",
    }
)


def _is_blocked_self_hosted_target(host):
    """Whether ``host`` names a public demo, sandbox, or placeholder target
    (mirrors credtemplate.isBlockedSelfHostedTarget)."""
    if (
        host == "localhost"
        or host.endswith(".test")
        or host.endswith(".invalid")
        or host.endswith(".localhost")
    ):
        return False
    if host in _BLOCKED_SELF_HOSTED_HOSTS or host.endswith(".moodledemo.net"):
        return True
    for label in host.split("."):
        if (
            label in ("demo", "sandbox", "example")
            or label.startswith("demo-")
            or label.startswith("sandbox-")
            or label.startswith("your-")
        ):
            return True
    return False


def host_selector_problem(value, hosts, ports, *, self_hosted=False):
    """Why ``value`` is not an acceptable value of a host selector, or None
    (credtemplate's CheckHostSelectorRule, rule for rule): the customer's own
    host (a Weaviate cluster URL, a Saleor API URL, or a self-hosted Harbor /
    Prometheus / Backstage / Orthanc / Moodle instance URL). When
    ``self_hosted`` is True, any customer-owned multi-label lower-case ASCII
    HTTPS DNS hostname is accepted while IP literals and public demo, sandbox,
    or placeholder hosts are refused; otherwise the host must match one of
    ``hosts`` on a label boundary. The reason names the rule, never a part of
    the value."""
    if not value.startswith("https://"):
        return "is not an https URL (https://, in lower case)"
    if any(c in value for c in "?#\\%@"):
        return (
            "has user info, a query, a fragment, a backslash or an escape, "
            "which a host does not take"
        )
    rest = value[len("https://") :]
    authority, slash, tail = rest.partition("/")
    path = slash + tail
    if authority.startswith("["):
        return "is an IP address, not a vendor host"
    host, colon, port = authority.partition(":")
    if colon and not (_PORT.fullmatch(port) and int(port) in ports):
        return "names a port the vendor does not use"
    host = host.lower()
    if not host or host.endswith(".") or len(host) > 253:
        return "has no usable host"
    if _host_is_ip(host):
        return "is an IP address, not a vendor host"
    if not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
        return (
            "has a host that is not a lower-case DNS name (write an IDNA name "
            "as its xn-- form)"
        )
    if self_hosted:
        if "." not in host:
            return "must name a fully qualified domain name for a self-hosted instance"
        if _is_blocked_self_hosted_target(host):
            return (
                "targets a public demo, sandbox, or placeholder host and "
                "cannot receive credentials"
            )
    elif not any(host == h or host.endswith("." + h) for h in hosts):
        return f"is not on the vendor's domains ({', '.join(hosts)})"
    if not _HOST_PATH.fullmatch(path):
        return "has a path that is not made of unreserved characters"
    if any(seg in (".", "..") for seg in path.split("/")):
        return "has a path with a . or .. segment"
    return None


def rest_host_selector_problem(value, hosts, ports, *, self_hosted=False):
    """Why ``value`` is not an acceptable host of a REST provider, or None:
    ``host_selector_problem``'s rules, and the value is exactly
    ``https://<host>[:port]`` in lower case, with no path (a trailing slash
    is one too). The reason names the rule, never a part of the value."""
    reason = host_selector_problem(value, hosts, ports, self_hosted=self_hosted)
    if reason:
        return reason
    if value != value.lower():
        return "is not in lower case (write the host in lower case)"
    if "/" in value[len("https://") :]:
        return (
            "has a path: a REST host is https://<host> alone, with no path "
            "and no trailing slash"
        )
    return None


def _host_is_ip(host):
    """Whether ``host`` looks like an IP literal in any form a client could
    resolve: its last label is all digits or starts with 0x, or it has a
    colon (credtemplate's hostIsIP)."""
    if ":" in host:
        return True
    last = host.rsplit(".", 1)[-1]
    return last.startswith("0x") or (last != "" and last.isascii() and last.isdigit())


def _declaration_problem(declared, ref):
    """``(field, reason)`` for a provider whose record declares a customer-set
    part it cannot fill (credtemplate's checkDeclarations): one that is a
    secret or carries a value or a prefix, or a host selector that is not
    customer-set or names no vendor domain; None otherwise."""
    for d in declared:
        customer = d.source == CUSTOMER_SOURCE
        if customer and (d.secret or d.value or d.prefix):
            return (
                CATALOG_REF_FIELD,
                f"{ref} declares the customer-set part {d.where} {d.name} as a "
                "secret, or with a value or a prefix",
            )
        if d.kind == HOST_SELECTOR and (
            not customer or (not d.hosts and d.host_match != "self_hosted")
        ):
            return (
                CATALOG_REF_FIELD,
                f"{ref} declares the host selector {d.where} {d.name} as other "
                "than a customer-set part, or with no vendor domain",
            )
    return None


def _unknown_part_value(declared, part_values):
    """The first (sorted) name in ``part_values`` that the provider does not
    declare as a customer-set part (unknown, a secret or a constant), as text
    safe to put in a reason: a name that is no part name is not echoed
    (credtemplate's checkPartValueNames); None when every name is one."""
    if not isinstance(part_values, dict):
        return None
    customer = {d.name for d in declared if d.source == CUSTOMER_SOURCE}
    for name in sorted(part_values, key=str):
        if name not in customer:
            if isinstance(name, str) and HEADER_NAME.fullmatch(name):
                return name
            return "a name that is not a part name"
    return None


def _declared_prefix(part, declared, typ):
    """Whether the pushed secret's own part goes after the prefix its
    provider declares for it instead of the one its type gives
    (credtemplate's declaredPrefix): a key typed api_key in Authorization
    whose provider declares a prefix there. A bearer always goes as
    "Bearer ", and a key declared there with no prefix is not sent bare."""
    return (
        typ == "api_key"
        and bool(declared.prefix)
        and part.where == "header"
        and part.name.lower() == "authorization"
    )


def _basic_declaration_problem(d):
    """(sub-field, reason) for a declared scheme the gateway cannot place, or
    None (credtemplate's declareBasic): only "basic", on a secret
    Authorization header part with no prefix of its own and a bounded
    printable password without ':'."""
    if d.scheme != SCHEME_BASIC:
        return "scheme", "is not basic"
    if d.where != "header" or d.name.lower() != "authorization":
        return "scheme", "is basic on a part that is not the Authorization header"
    if not d.secret or d.value:
        return "scheme", "is basic on a part that is not a secret"
    if d.prefix:
        return "prefix", "is set with scheme basic"
    if not BASIC_PASSWORD.fullmatch(d.basic_password or ""):
        return (
            "basicPassword",
            "is not 1 to 16 printable characters without ':'",
        )
    return None


def _resolve(pushed, declared, ref, typ=None, part_values=None):
    """The pushed parts matched to the declared ones, with the declared
    constants added, in declared order (credtemplate's resolve): [_Part], or
    (field, reason). ``typ`` is the pushed secret's type: its own part, an
    api_key in Authorization, takes the prefix its provider declares."""
    matched = [False] * len(pushed)
    out = []
    for d in declared:
        constant = _Part(
            d.where, d.name, d.value, prefix=d.prefix, fixed=CATALOG_REF_FIELD
        )
        if d.scheme:
            bad = _basic_declaration_problem(d)
            if bad:
                return (
                    CATALOG_REF_FIELD,
                    f"{ref} declares the secret part {d.where} {d.name}, whose "
                    f"{bad[0]} {bad[1]}",
                )
            constant = constant._replace(prefix=BASIC_PREFIX, basic=d.basic_password)
        i = next((n for n, p in enumerate(pushed) if p.key() == constant.key()), -1)
        if d.secret and i < 0:
            return (
                "parts",
                f"does not carry the secret part {d.where} {d.name} that {ref} "
                "declares, so the credential would be sent in part",
            )
        if d.secret:
            part = pushed[i]
            if (
                i == 0
                and d.scheme == SCHEME_BASIC
                and typ == "api_key"
                and part.where == "header"
                and part.name.lower() == "authorization"
            ):
                part = part._replace(prefix=constant.prefix, basic=constant.basic)
                bad = _check_part(
                    part.where, part.name, part.value, part.prefix, part.basic
                )
                if bad:
                    sub, reason = bad
                    return part.field(sub), reason
            if i == 0 and _declared_prefix(part, d, typ):
                part = part._replace(prefix=d.prefix)
                bad = _check_part(part.where, part.name, part.value, part.prefix)
                if bad:
                    return (
                        CATALOG_REF_FIELD,
                        f"{ref} declares the secret part {d.where} {d.name}, whose "
                        f"{bad[0]} {bad[1]}",
                    )
            if part.prefix != constant.prefix or part.basic != constant.basic:
                return (
                    part.field("name"),
                    f"is sent with the prefix {part.prefix!r}, and {ref} "
                    f"declares {constant.prefix!r}",
                )
            matched[i] = True
            out.append(part)
        elif i >= 0 and d.source == CUSTOMER_SOURCE:
            return (
                pushed[i].field("name"),
                f"is a customer-set part that {ref} takes from part_values, which "
                "is never pushed",
            )
        elif i >= 0:
            return (
                pushed[i].field("name"),
                f"is a constant part that {ref} supplies, which is never pushed",
            )
        elif d.source == CUSTOMER_SOURCE:
            values = part_values if isinstance(part_values, dict) else {}
            if d.name not in values:
                return (
                    PART_VALUES_FIELD,
                    f"has no value for {d.name}, the {d.where} {d.name} part that "
                    f"{ref} has each customer set",
                )
            value = values[d.name]
            if not isinstance(value, str) or not CUSTOMER_VALUE.fullmatch(value):
                return (
                    PART_VALUES_FIELD,
                    f"the value of {d.name} is not 1 to {MAX_CUSTOMER_VALUE_CHARS} "
                    "printable ASCII characters without a space",
                )
            if d.kind == HOST_SELECTOR:
                reason = host_selector_problem(
                    value,
                    d.hosts,
                    d.ports,
                    self_hosted=(d.host_match == "self_hosted"),
                )
                if reason:
                    return PART_VALUES_FIELD, f"the value of {d.name} {reason}"
            bad = _check_part(d.where, d.name, value, d.prefix)
            if bad:
                return (
                    PART_VALUES_FIELD,
                    f"the customer-set part {d.where} {d.name}: its {bad[0]} {bad[1]}",
                )
            out.append(
                _Part(d.where, d.name, value, prefix=d.prefix, fixed=PART_VALUES_FIELD)
            )
        elif d.value == "":
            return (
                CATALOG_REF_FIELD,
                f"{ref} declares the non-secret part {d.where} {d.name} with no "
                "value, which nothing supplies",
            )
        else:
            bad = _check_part(d.where, d.name, d.value, d.prefix)
            if bad:
                return (
                    CATALOG_REF_FIELD,
                    f"{ref} declares the constant part {d.where} {d.name}, whose "
                    f"{bad[0]} {bad[1]}",
                )
            out.append(constant)
    for n, ok in enumerate(matched):
        if not ok:
            return pushed[n].field("name"), f"is a part {ref} does not declare"
    return out


def authorization_prefix(secret, catalog_ref, catalog):
    """The prefix the gateway places before ``secret``'s own value in
    Authorization when it is not "Bearer ": the one the provider
    ``catalog_ref`` names declares for a key typed api_key there, read from
    ``catalog`` (a connector_catalog_parts.CatalogParts; None is no catalog).
    "" for any other secret, a server with no catalog_ref, a provider the
    catalog does not have or has at another major version, and a provider
    that declares "Bearer " or no prefix. A prefix the secret names itself is
    never read. Never raises."""
    if not isinstance(secret, dict) or secret.get("type") != "api_key":
        return ""
    if catalog is None or not isinstance(catalog_ref, str):
        return ""
    first = _first_part(secret, "")
    if isinstance(first[0], str):
        return ""
    (where, name, _), _ = first
    if where != "header" or name.lower() != "authorization":
        return ""
    match = CATALOG_REF.fullmatch(catalog_ref)
    if match is None:
        return ""
    app, provider, version = match.groups()
    found = catalog.credential_parts(app, provider)
    if found is None or _major(found[0]) != _major(version):
        return ""
    for d in found[1]:
        if d.secret and d.where == "header" and d.name.lower() == "authorization":
            if d.scheme == SCHEME_BASIC:
                return BASIC_PREFIX
            return d.prefix if d.prefix != "Bearer " else ""
    return ""


def authorization_basic_password(secret, catalog_ref, catalog):
    """The Basic password the provider ``catalog_ref`` names declares for a
    key typed api_key in Authorization (``authorization_prefix`` is then
    "Basic "), read from ``catalog`` alone; "" for anything else, and for a
    declaration the gateway would refuse. Never raises."""
    if not authorization_prefix(secret, catalog_ref, catalog) == BASIC_PREFIX:
        return ""
    match = CATALOG_REF.fullmatch(catalog_ref)
    if match is None:
        return ""
    app, provider, _ = match.groups()
    for d in catalog.credential_parts(app, provider)[1]:
        if d.secret and d.where == "header" and d.name.lower() == "authorization":
            if d.scheme == SCHEME_BASIC and not _basic_declaration_problem(d):
                return d.basic_password
    return ""


def prefixed_value(prefix, value, basic_password=""):
    """``prefix + value``, the header value a key goes in after a declared
    prefix, as the gateway sends it: the prefix as credentialPrefix allows
    (no control character, quote or stray space) and the key as the vault
    stores it (no control character or surrounding space), so CR, LF or any
    other control character never reaches the header. Raises ValueError,
    naming neither."""
    if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
        raise ValueError("the declared prefix is not one a header can carry")
    reason = _check_value(value)
    if reason:
        raise ValueError(f"the key {reason}")
    if basic_password:
        # Built from bytes, never by splicing text: base64(<key>:<password>).
        if prefix != BASIC_PREFIX or not BASIC_PASSWORD.fullmatch(basic_password):
            raise ValueError("the declared Basic auth is not one a header can carry")
        if ":" in value:
            raise ValueError("the key has a colon, which Basic auth cannot carry")
        raw = value.encode() + b":" + basic_password.encode()
        return prefix + base64.b64encode(raw).decode("ascii")
    return prefix + value


def applies(secret, catalog_ref=None):
    """Whether the gateway places an org server's secret by a credential
    template (credtemplate.Applies): it states a placement (in, name or
    parts), or the server was added from the catalog. Any other secret keeps
    the gateway's header path (secret_header), unchanged and unchecked, as
    before CN7."""
    return bool(
        secret.get("in") or secret.get("name") or secret.get("parts") or catalog_ref
    )


def pushed_placement_problem(
    secret,
    server_url,
    reference_header=None,
    catalog_ref=None,
    catalog=None,
    part_values=None,
):
    """``(field, reason)`` for a pushed secret the gateway cannot place, or
    None, as the gateway's admin PUT decides it: an org server's
    (``server_url`` its url, ``catalog_ref`` its catalog_ref, ``catalog`` the
    connector catalog's parts) by ``check_catalog_secret`` when ``applies``,
    else unchanged; a managed tool credential's (``server_url`` None) by
    ``header_only_problem``. A field naming the server's url or catalog_ref is
    "url" or "catalog_ref"; every other field is under the secret. With no
    ``catalog``, a catalog_ref is refused (the gateway's rule with no
    catalog loaded)."""
    if not isinstance(secret, dict):
        return None
    if server_url is None:
        return header_only_problem(secret, reference_header)
    if not applies(secret, catalog_ref):
        return None
    return check_catalog_secret(
        server_url, secret, reference_header or "", catalog_ref, catalog, part_values
    )
