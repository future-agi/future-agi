"""Outbound requests and saved-config checks for dataset API-call columns.

Every request goes through ``safe_fetch``: the host is resolved, every answer
is checked, and the connection goes to the checked address, so a later DNS
answer cannot move it to an internal address. Redirects are not followed; a
3xx is the response. Secrets are looked up only within the dataset's
organization and workspace, and a secret owned elsewhere reads exactly like a
missing one.
"""

import ipaddress
import json
import re
import socket
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

import idna
import structlog
from django.core.exceptions import ValidationError
from django.db.models import Q
from requests.utils import requote_uri

from model_hub.models.api_key import SecretModel
from model_hub.models.choices import SourceChoices
from tfc.utils.api_call_policy import (
    is_always_refused_hostname,
    private_api_call_urls_allowed,
)
from tfc.utils.ssrf_guard import (
    HostNotResolved,
    IPClass,
    SsrfBlocked,
    assert_url_host_public,
    classify_ip,
    safe_fetch,
)

logger = structlog.get_logger(__name__)

ADDRESS_REFUSED_MESSAGE = "This address cannot be called from a dataset column."
HOST_NOT_RESOLVED_MESSAGE = "The API host could not be resolved."
URL_CREDENTIALS_MESSAGE = (
    "The API URL cannot contain a user name or password; send them in a header."
)
SECRET_NOT_FOUND_MESSAGE = "The selected secret was not found."
INVALID_CONFIG_MESSAGE = "Invalid API call configuration."
INVALID_URL_MESSAGE = "The API URL must be an http or https address with a host."
INVALID_HEADER_MESSAGE = "A header name or value contains a line break."
_BREAKS = re.compile(r"[\r\n\x00]")
# Characters URL parsers treat differently: a backslash ends the host part
# for urllib3 but not for urllib.parse, and urllib.parse drops tabs and line
# breaks that other parsers keep. Any whitespace or control character counts.
_PARSER_SPLIT_CHARS = re.compile(r"[\\\s\x00-\x1f\x7f-\x9f]")
# A host name every URL parser reads the same way.
_PLAIN_HOST = re.compile(r"[A-Za-z0-9._-]+")
# A {{column}} variable in an API-call config, filled in per row.
_VARIABLE = re.compile(r"\{\{.*?\}\}")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
# Vector-DB kinds whose client connects to a URL the user sets.
VECTOR_DB_URL_SUB_TYPES = ("qdrant", "weaviate")
VECTOR_DB_UNAVAILABLE_MESSAGE = (
    "Qdrant and Weaviate retrieval columns are not available at the moment."
)
INVALID_METHOD_MESSAGE = f"The API method must be one of: {', '.join(METHODS)}."
REQUEST_TIMEOUT_SECONDS = 30
# How long a vendor client's host names may take to resolve, all together.
CLIENT_LOOKUP_TIMEOUT_SECONDS = 10
# Framing headers come from the transport; a configured value could only clash.
_TRANSPORT_HEADERS = frozenset(
    {"host", "content-length", "transfer-encoding", "connection"}
)
# Characters of the shorthand IPv4 forms a resolver accepts (127.1, 0x7f.1).
_IPV4_SHORTHAND_CHARS = frozenset("0123456789abcdefx.")


class ApiColumnError(ValueError):
    """A message that is safe to show in a cell or in a 400 response."""


def dataset_for_cell(cell):
    """The dataset a cell belongs to, through its row when it has no dataset."""
    if cell is None:
        return None
    if cell.dataset_id:
        return cell.dataset
    if cell.row_id:
        return cell.row.dataset
    return None


def scoped_secrets(dataset):
    """Secrets ``dataset`` may use: its organization's, limited to its
    workspace when it is not the default one. A dataset in the default
    workspace, or with no workspace, sees the secrets of the organization's
    default workspace and those with no workspace (the rows a default-workspace
    member sees); a dataset in another workspace sees only that workspace's."""
    organization_id = getattr(dataset, "organization_id", None)
    if not organization_id:
        return SecretModel.no_workspace_objects.none()
    secrets = SecretModel.no_workspace_objects.filter(organization_id=organization_id)
    default_workspace = Q(
        workspace__is_default=True, workspace__organization_id=organization_id
    )
    shared = default_workspace | Q(workspace__isnull=True)
    if not dataset.workspace_id:
        return secrets.filter(shared)
    workspace = dataset.workspace
    if not workspace.is_default:
        return secrets.filter(workspace_id=workspace.id)
    return secrets.filter(Q(workspace_id=workspace.id) | shared)


def resolve_secret_value(secret_id, dataset):
    """The value of a secret ``dataset`` may use. A missing secret and one
    owned by another organization or workspace raise the same error."""
    try:
        secret = scoped_secrets(dataset).filter(id=secret_id).first()
    except (ValidationError, ValueError, TypeError):
        secret = None
    if secret is None:
        raise ApiColumnError(SECRET_NOT_FOUND_MESSAGE)
    return secret.actual_key


def _ip_literal(name):
    try:
        return ipaddress.ip_address(name)
    except ValueError:
        pass
    if name and set(name) <= _IPV4_SHORTHAND_CHARS:
        try:
            return ipaddress.IPv4Address(socket.inet_aton(name))
        except OSError:
            return None
    return None


def refused_host(host, *, allow_private=False):
    """True when ``host`` names a refused address without any lookup: a
    metadata or localhost name, or an IP literal that may not be called.
    When ``allow_private`` is true, private/LAN literals (``IPClass.PRIVATE``)
    are allowed; loopback, link-local, metadata, multicast, and unspecified
    addresses stay refused."""
    if is_always_refused_hostname(host):
        return True
    address = _ip_literal(host.rstrip(".").lower())
    if address is None:
        return False
    ip_class = classify_ip(address)
    if ip_class is IPClass.PUBLIC:
        return False
    return not (allow_private and ip_class is IPClass.PRIVATE)


def _ascii_host(host):
    """``host`` in the ASCII form an HTTP client connects to. A non-ASCII name
    is IDNA-encoded here once, so the address check and the connection use
    the same name. Raises ``ValueError`` when the name has no such form."""
    if host.isascii():
        return host
    return idna.encode(host, uts46=True).decode("ascii")


def ascii_host_url(url):
    """``url`` with its host name in ASCII form (``_ascii_host``); returned
    unchanged when the host is already ASCII. Raises ``ValueError`` when the
    URL cannot be parsed or the host name has no ASCII form."""
    parts = urlsplit(url)
    host = parts.hostname
    if not host or host.isascii():
        return url
    userinfo, at, host_port = parts.netloc.rpartition("@")
    _, colon, port = host_port.partition(":")
    netloc = f"{userinfo}{at}{_ascii_host(host)}{colon}{port}"
    return urlunsplit(parts._replace(netloc=netloc))


def _plain_host(host: str) -> bool:
    """True when ``host`` is an IPv6 literal without a zone, or holds only
    letters, digits, '-', '.' and '_'; every URL parser reads such a host the
    same way."""
    if ":" in host:
        if "%" in host:
            return False
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return True
    return _PLAIN_HOST.fullmatch(host) is not None


def url_address_error(url, *, strict=True, allow_private=False):
    """The 400 message for a URL a dataset column connects to, or None. Makes
    no DNS lookup: http or https with a host, no user name or password, and
    not a metadata or localhost name or a refused IP literal. A non-ASCII
    host name is checked in the ASCII form the connection uses.

    ``allow_private`` defaults to ``False`` so vector-DB clients remain public
    only; API-call column checks pass the self-hosted private-address setting.

    ``strict`` is for URLs handed to a vendor client, which parses them
    itself: the URL may not hold a backslash, whitespace or a control
    character, its port must be a number, and its host must be plain
    (``_plain_host``), so the client reads the same host as this check.
    API-call URLs pass ``strict=False``: ``send_api_request`` quotes such
    characters, and ``safe_fetch`` connects to the host it parsed and checked
    itself, so a space or backslash in their path keeps working."""
    if not isinstance(url, str):
        return INVALID_URL_MESSAGE
    text = url.strip()
    # Checked on the raw text: urlsplit drops tabs and line breaks.
    if strict and _PARSER_SPLIT_CHARS.search(text):
        return INVALID_URL_MESSAGE
    try:
        parsed = urlsplit(text)
        if strict:
            # Raises ValueError for a port that is not a number.
            parsed.port  # noqa: B018
    except ValueError:
        return INVALID_URL_MESSAGE
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return INVALID_URL_MESSAGE
    # Clients join the path onto the base URL, where "//" starts a new host,
    # and some only recognise a scheme written in lower case.
    if strict and (not text.startswith(f"{parsed.scheme}://") or "//" in parsed.path):
        return INVALID_URL_MESSAGE
    if parsed.username is not None or parsed.password is not None:
        return URL_CREDENTIALS_MESSAGE
    try:
        host = _ascii_host(parsed.hostname)
    except ValueError:
        return INVALID_URL_MESSAGE
    if refused_host(host, allow_private=allow_private):
        return ADDRESS_REFUSED_MESSAGE
    if strict and not _plain_host(host):
        return INVALID_URL_MESSAGE
    return None


def api_url_error(url):
    """``url_address_error`` for an API-call URL, which may hold ``{{column}}``
    variables that are filled in per row. When a variable sits in the scheme
    or host part, the address is only known per row and is checked when each
    request is made, after the variables are filled in. Otherwise the literal
    text before the first variable gets the checks of a whole URL."""
    if not isinstance(url, str):
        return INVALID_URL_MESSAGE
    allow_private = private_api_call_urls_allowed()
    text = url.strip()
    variable = _VARIABLE.search(text)
    if variable is None:
        return url_address_error(text, strict=False, allow_private=allow_private)
    literal = text[: variable.start()]
    scheme, separator, rest = literal.partition("://")
    if not separator:
        # A path, query or fragment already started, so no scheme can follow.
        if any(mark in literal for mark in "/?#"):
            return INVALID_URL_MESSAGE
        return None
    if any(mark in rest for mark in "/?#"):
        return url_address_error(literal, strict=False, allow_private=allow_private)
    if scheme.lower() not in ("http", "https"):
        return INVALID_URL_MESSAGE
    if "@" in rest:
        return URL_CREDENTIALS_MESSAGE
    return None


def api_config_error(config, dataset):
    """The 400 message for an API-call column config, or None when it can be
    saved. Makes no DNS lookup; every connection is checked again when made."""
    if not isinstance(config, dict):
        return INVALID_CONFIG_MESSAGE
    url_error = api_url_error(config.get("url"))
    if url_error:
        return url_error
    if str(config.get("method", "")).upper() not in METHODS:
        return INVALID_METHOD_MESSAGE
    for section in ("params", "headers"):
        entries = config.get(section) or {}
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if isinstance(entry, dict) and entry.get("type") == "Secret":
                try:
                    resolve_secret_value(entry.get("value"), dataset)
                except ApiColumnError as exc:
                    return str(exc)
    return None


def sanitize_operation_metadata(column):
    """A column's metadata without its vector-DB ``api_key``, for responses.

    Applies to VECTOR_DB columns, top level and the nested
    ``vector_db_config``; other columns' metadata is returned unchanged."""
    metadata = column.metadata
    if column.source != SourceChoices.VECTOR_DB.value or not isinstance(metadata, dict):
        return metadata
    sanitized = {k: v for k, v in metadata.items() if k != "api_key"}
    nested = sanitized.get("vector_db_config")
    if isinstance(nested, dict) and "api_key" in nested:
        sanitized["vector_db_config"] = {
            k: v for k, v in nested.items() if k != "api_key"
        }
    return sanitized


# What an agent may read of a column that sends a request or runs code. The rest
# (path and query, headers, params, body, conditional branches, the code) can hold a
# key that was typed in as plain text.
_AGENT_REQUEST_FIELDS = {
    SourceChoices.API_CALL.value: ("method", "output_type", "concurrency"),
    SourceChoices.VECTOR_DB.value: (
        "sub_type",
        "collection_name",
        "index_name",
        "namespace",
        "top_k",
        "limit",
        "column_id",
        "concurrency",
    ),
    SourceChoices.CONDITIONAL.value: ("concurrency",),
    SourceChoices.PYTHON_CODE.value: ("concurrency",),
}


def agent_operation_metadata(column):
    """A column's metadata for an agent (MCP or in-app): which host the column
    calls and how, never what it sends. The web app reads the saved request through
    ``sanitize_operation_metadata`` to show it in the edit form."""
    metadata = column.metadata
    fields = _AGENT_REQUEST_FIELDS.get(column.source)
    if fields is None or not isinstance(metadata, dict):
        return metadata
    shown = {key: metadata[key] for key in fields if key in metadata}
    try:
        host = urlsplit(str(metadata.get("url") or "")).hostname
    except ValueError:
        host = None
    if host:
        shown["host"] = host
    return shown


def vector_db_config_error(config):
    """The 400 message for a vector-DB column config, or None. Qdrant and
    Weaviate columns are not available: their config gets
    ``VECTOR_DB_UNAVAILABLE_MESSAGE`` whatever its URL, and no address is
    looked up. Pinecone takes only a key and an index name and passes."""
    if not isinstance(config, dict):
        return None
    if config.get("sub_type") in VECTOR_DB_URL_SUB_TYPES:
        return VECTOR_DB_UNAVAILABLE_MESSAGE
    return None


def weaviate_cluster_url(url):
    """A Weaviate cluster may be saved as a bare host name (the cloud client's
    cluster URL is documented as a host name); ``https://`` is added so it
    gets the same checks as a URL, and the client strips it again as it does
    for any https cluster URL. Anything else is returned unchanged."""
    if isinstance(url, str) and url.strip() and "://" not in url:
        return f"https://{url.strip()}"
    return url


def weaviate_grpc_url(cluster_url):
    """The second address the Weaviate cloud client connects to, derived from
    the cluster URL's host part the way its ``connect_to_wcs`` does:
    ``<id>.grpc.<domain>`` for ``*.weaviate.network``, else ``grpc-<host>``.
    The rule is not confirmed against the pinned client version, so a derived
    name that does not resolve is let through (``check_weaviate_address``)."""
    netloc = urlsplit(cluster_url).netloc
    if netloc.endswith(".weaviate.network"):
        ident, domain = netloc.split(".", 1)
        return f"https://{ident}.grpc.{domain}"
    return f"https://grpc-{netloc}"


def conditional_api_config_error(branches, dataset):
    """``api_config_error`` for each API-call branch of a conditional column,
    and ``vector_db_config_error`` for each retrieval branch."""
    if not isinstance(branches, list):
        return None
    for branch in branches:
        node = branch.get("branch_node_config") if isinstance(branch, dict) else None
        if not isinstance(node, dict):
            continue
        node_config = node.get("config")
        if node.get("type") == "retrieval":
            error = vector_db_config_error(node_config)
            if error:
                return error
            continue
        if node.get("type") != "api_call":
            continue
        api_config = (
            node_config.get("config") if isinstance(node_config, dict) else None
        )
        if isinstance(api_config, dict):
            error = api_config_error(api_config, dataset)
            if error:
                return error
    return None


def _check_resolved_host(url, deadline, *, unresolved_ok=False):
    """Raise ``ApiColumnError`` unless every address ``url``'s host resolves
    to before ``deadline`` is public. With ``unresolved_ok``, a host that does
    not resolve passes; a lookup past the deadline never does."""
    try:
        assert_url_host_public(url, deadline=deadline)
    except HostNotResolved as exc:
        if unresolved_ok:
            return
        logger.warning("vector_db_host_not_resolved", error_type=type(exc).__name__)
        raise ApiColumnError(HOST_NOT_RESOLVED_MESSAGE) from None
    except SsrfBlocked as exc:
        logger.warning("vector_db_address_refused", error_type=type(exc).__name__)
        raise ApiColumnError(ADDRESS_REFUSED_MESSAGE) from None
    except TimeoutError as exc:
        logger.warning("vector_db_host_lookup_timeout", error_type=type(exc).__name__)
        raise ApiColumnError(HOST_NOT_RESOLVED_MESSAGE) from None


def check_client_address(url, *, deadline=None):
    """Raise ``ApiColumnError`` unless ``url`` passes ``url_address_error`` and
    every address its host resolves to is public; return the checked URL, to
    be passed to the client as is. For vendor clients that open their own
    connections, so the checked address cannot be pinned: the client resolves
    the host again when it connects, which narrows but does not fully close a
    change of DNS answer between this check and the connection. The lookup
    ends at ``deadline`` (``time.monotonic()``), by default
    ``CLIENT_LOOKUP_TIMEOUT_SECONDS`` from now. A non-ASCII host name is
    looked up and returned in ASCII form, so the client connects to the name
    that was checked rather than encoding it again its own way."""
    error = url_address_error(url)
    if error:
        raise ApiColumnError(error)
    url = ascii_host_url(url.strip())
    if deadline is None:
        deadline = time.monotonic() + CLIENT_LOOKUP_TIMEOUT_SECONDS
    _check_resolved_host(url, deadline)
    return url


def check_weaviate_address(url):
    """``check_client_address`` for a Weaviate cluster, which may be a bare
    host name, and for the gRPC host its client derives from it. That derived
    host is refused when it resolves to an internal address; one that does not
    resolve passes, so a client version that derives another name keeps
    working. Returns the cluster URL to pass to the client."""
    deadline = time.monotonic() + CLIENT_LOOKUP_TIMEOUT_SECONDS
    cluster_url = check_client_address(weaviate_cluster_url(url), deadline=deadline)
    grpc_url = weaviate_grpc_url(cluster_url)
    grpc_error = url_address_error(grpc_url)
    if grpc_error == ADDRESS_REFUSED_MESSAGE:
        raise ApiColumnError(grpc_error)
    if grpc_error is None:
        _check_resolved_host(grpc_url, deadline, unresolved_ok=True)
    return cluster_url


def _with_params(url, params):
    """Add query params as requests does, then quote what must be quoted (a
    cell value substituted into the URL may contain spaces)."""
    pairs = [(key, value) for key, value in (params or {}).items() if value is not None]
    if pairs:
        parts = urlsplit(url)
        query = urlencode(pairs, doseq=True)
        if parts.query:
            query = f"{parts.query}&{query}"
        url = urlunsplit(parts._replace(query=query))
    return requote_uri(url)


def send_api_request(*, method, url, params=None, headers=None, body=None):
    """Make one API-call column request and return the ``SsrfResponse``.

    A dict or list body is sent as JSON and a non-empty string as is, as
    before. A 3xx is returned, not followed. Surrounding whitespace is
    dropped from the URL and a non-ASCII host name is sent in ASCII form, as
    the save-time check reads them. Raises ``ApiColumnError`` when the
    address is refused, the host does not resolve, or the URL carries a user
    name or password; only the error type is logged.
    """
    method = str(method).upper()
    if method not in METHODS:
        raise ApiColumnError(INVALID_METHOD_MESSAGE)
    try:
        target = _with_params(ascii_host_url(str(url).strip()), params)
        parts = urlsplit(target)
    except ValueError:
        raise ApiColumnError(INVALID_URL_MESSAGE) from None
    if parts.username is not None or parts.password is not None:
        raise ApiColumnError(URL_CREDENTIALS_MESSAGE)
    allow_private = private_api_call_urls_allowed()
    if allow_private and parts.hostname and is_always_refused_hostname(parts.hostname):
        logger.warning("api_column_address_refused", error_type="SsrfBlocked")
        raise ApiColumnError(ADDRESS_REFUSED_MESSAGE)
    request_headers = {
        # A value pasted with a trailing newline (a copied secret) still works.
        str(name).strip(): (value if isinstance(value, str) else str(value)).strip()
        for name, value in (headers or {}).items()
        if value is not None and str(name).strip().lower() not in _TRANSPORT_HEADERS
    }
    # A line break left inside a header would make the HTTP client raise an
    # error that quotes the value, which may be a secret.
    if any(_BREAKS.search(text) for item in request_headers.items() for text in item):
        raise ApiColumnError(INVALID_HEADER_MESSAGE)
    payload = None
    if isinstance(body, (dict, list)):
        payload = json.dumps(body).encode("utf-8")
        if not any(name.lower() == "content-type" for name in request_headers):
            request_headers["Content-Type"] = "application/json"
    elif isinstance(body, str) and body:
        payload = body.encode("utf-8")
    try:
        if allow_private:
            return safe_fetch(
                target,
                method=method,
                timeout=REQUEST_TIMEOUT_SECONDS,
                headers=request_headers,
                body=payload,
                follow_redirects=False,
                allow_private=True,
            )
        return safe_fetch(
            target,
            method=method,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=request_headers,
            body=payload,
            follow_redirects=False,
        )
    except HostNotResolved as exc:
        logger.warning("api_column_host_not_resolved", error_type=type(exc).__name__)
        raise ApiColumnError(HOST_NOT_RESOLVED_MESSAGE) from None
    except SsrfBlocked as exc:
        logger.warning("api_column_address_refused", error_type=type(exc).__name__)
        raise ApiColumnError(ADDRESS_REFUSED_MESSAGE) from None


def redirect_message(status_code):
    return (
        f"The API answered with a redirect (HTTP {status_code}); "
        "redirects are not followed."
    )


def response_text(response):
    """The response body as text, in its declared charset (UTF-8 if none)."""
    charset = "utf-8"
    for part in response.headers.get("Content-Type", "").split(";")[1:]:
        key, _, value = part.partition("=")
        if key.strip().lower() == "charset" and value.strip(" \"'"):
            charset = value.strip(" \"'")
    try:
        return response.content.decode(charset, errors="replace")
    except LookupError:
        return response.content.decode("utf-8", errors="replace")
