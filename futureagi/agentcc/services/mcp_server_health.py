"""Whether an organization's MCP servers work, as the gateway reports it."""

import re
from typing import Any
from urllib.parse import urlsplit

import structlog

from agentcc.services.gateway_admin import mcp as gateway_mcp_admin
from agentcc.services.gateway_client import GatewayClientError

logger = structlog.get_logger(__name__)

_TOTALS = ("sessions", "tools", "resources", "prompts")
_REPORTED = ("tool_count", "last_refreshed_at", "era", "transport")

# In seconds. The page waits 15 for its answer, and the settings are read first.
_STATUS_TIMEOUT = 4.0

# What follows are the gateway's own words for a server that fails
# (agentcc-gateway/internal/mcp/upstream_failure.go), and how a gateway wrote
# them before it kept the server's words to itself. No other text is shown.

_SIGN_IN_AGAIN = (
    "not connected: the organization's account must be signed in again;"
    " an Owner or Admin signs it in"
)
# How a gateway wrote that before.
_ACCOUNT_REFUSED = re.compile(
    r"mcp upstream token refused: (?:needs_reauth|revoked|expired|no_credential)"
)

# The whole error, as it is.
_SENTENCES = (
    "not connected: the organization's account is not signed in;"
    " an Owner or Admin signs it in",
    _SIGN_IN_AGAIN,
    "not connected",
    "the built-in server is not registered",
    "Connect your account for this server to use its tools.",
    *(
        f"{cause} An Owner or Admin can replace it in Connectors & MCP > Security &"
        " approvals > Credentials."
        for cause in (
            "This server refused its stored credential.",
            "The stored credential of this server has expired.",
            "The stored credential of this server was changed or removed.",
            "The gateway could not connect to this server with its stored credential.",
        )
    ),
    "This server has no stored credential. An Owner or Admin can add one in"
    " Connectors & MCP > Security & approvals > Credentials.",
    "The gateway has no connection to this server. The server may be down.",
    "This server was switched off or removed.",
    "mcp credentials: the upstream token service is unavailable",
    "mcp: this server signs in the organization's account over OAuth, and the gateway"
    " has no channel to fetch its token (mcp.django.base_url)",
    "mcp: this managed connector requires a Future AGI platform key, and the gateway"
    " has no channel to fetch it (mcp.django.base_url)",
)
_REFUSED_BY_THE_GATEWAY = re.compile(r"refused by the gateway \([a-z0-9_]{0,64}\)")

# How an error of a connection begins: the step, with the address that the newer
# gateway puts behind it.
_BEGIN = re.compile(
    r"(?:connect mcp server \"[^\"]*\": )?(?:create transport: )?"
    r"(?:(?P<step>connect|initialize|tools/list)(?: https?://[^\s/?#]+)?: )*"
    r"(?:(?P<refused_step>initialize|tools/list) error: )?"
)

# What happened, when it stands directly behind the step.
_STATUS = re.compile(
    r"(?:HTTP\+SSE stream: |HTTP\+SSE message endpoint: )?http (\d{3})\b"
)
_RPC = re.compile(r"JSON-RPC error(?: (-32[0-7]\d\d))?\Z")
_EGRESS = "egress refused: "
_WORDS = (
    "rate limited",
    "redirect refused",
    "too many redirects",
    "the answer is too large",
    "the gateway does not speak its protocol version",
    "timed out",
    "no such host",
    "connection refused",
    "network unreachable",
    "certificate not accepted",
    "TLS failed",
    "connection closed",
    "no readable answer",
    "failed",
)

# An older gateway puts the request before the fault. Its last words are the kind.
_REQUEST = re.compile(r"(?:http request: )?(?:Get|Post) \"")
_OLDER = (
    ("connection refused", "connection refused"),
    ("no such host", "no such host"),
    ("network is unreachable", "network unreachable"),
    ("no route to host", "network unreachable"),
    ("connection reset by peer", "connection closed"),
    ("EOF", "connection closed"),
    ("context deadline exceeded", "timed out"),
    ("i/o timeout", "timed out"),
    ("(Client.Timeout exceeded while awaiting headers)", "timed out"),
    ("certificate signed by unknown authority", "certificate not accepted"),
)
_EGRESS_REFUSALS = (
    "plaintext http is allowed only to an address in mcp.egress.private_allow;"
    " use https",
    *(
        f"a {kind} address{why}"
        for kind in (
            "public",
            "private",
            "loopback",
            "link-local, metadata, multicast or unspecified",
        )
        for why in (
            " that mcp.egress.private_allow does not list",
            ", which is never reachable",
        )
    ),
)

# A settings error is the gateway's own text. An address in it, also with its
# slashes escaped as in JSON, keeps its scheme and host.
_SETTINGS = "config_invalid: "
_ADDRESS = re.compile(
    r"([a-z][a-z0-9+.-]*):(?:\\*(?:/|u002f)){2}([^\s\"'<>]+)", re.IGNORECASE
)


def shown_error(text: str, address: object) -> str:
    """The error of a server, for every member to read.

    What the server itself wrote is not shown. The answer is put together here
    from the step that failed, the scheme and host of the server's ``address``,
    and "http" with the status or the kind of fault. A text that is not the
    gateway's is "failed".
    """
    for sentence in _SENTENCES:
        # An older gateway puts a code or a cause behind it.
        if text == sentence or text.startswith((f"{sentence} [", f"{sentence}: ")):
            return sentence
    if _REFUSED_BY_THE_GATEWAY.fullmatch(text):
        return text
    if _ACCOUNT_REFUSED.fullmatch(text):
        return _SIGN_IN_AGAIN
    if text.startswith(_SETTINGS):
        return _ADDRESS.sub(_scheme_and_host, text)
    step, what = "connect", "failed"
    if begin := _BEGIN.match(text):
        step = begin["refused_step"] or begin["step"] or step
        what = "JSON-RPC error"
        if not begin["refused_step"]:
            what = _what_happened(text[begin.end() :])
    return f"{step}{_place(address)}: {what}"


def _what_happened(text: str) -> str:
    if status := _STATUS.match(text):
        return f"http {status[1]}"
    if _RPC.match(text) or text in _WORDS:
        return text
    refusal = text.rpartition(_EGRESS)[2]
    if _EGRESS in text and refusal in _EGRESS_REFUSALS:
        return _EGRESS + refusal
    if _REQUEST.match(text):
        for end, word in _OLDER:
            if text.endswith(end):
                return word
    return "failed"


def _place(address: object) -> str:
    """Where the server is, or nothing when the host of ``address`` is not certain."""
    if not isinstance(address, str):
        return ""
    try:
        url = urlsplit(address)
    except ValueError:
        return ""
    host = url.netloc.rpartition("@")[2]
    if not host or "@" in f"{url.path}{url.query}{url.fragment}":
        return ""
    return f" {url.scheme}://{host}"


def _scheme_and_host(found: re.Match) -> str:
    address = found[2].rstrip(":.,;)]")
    host, *rest = re.split(r"[/\\?#]", address, maxsplit=1)
    # With an "@" behind the first slash, where the user part ends is not certain.
    shown = "…" if "@" in "".join(rest) else host.rpartition("@")[2]
    return f"{found[1]}://{shown}{found[2][len(address) :]}"


def reported_health(live: dict[str, Any], server_config: dict[str, Any]) -> bool | None:
    """True, False, or None when the gateway cannot tell yet.

    ``healthy`` is also false for a server that the gateway has not called: one
    that waits for a person's own credential, or one that was just saved. That
    is no failure. An error is, and so is a shared connection that was read
    before and is gone.
    """
    if live.get("healthy") is True:
        return True
    if str(live.get("last_error") or "").strip():
        return False
    credential = server_config.get("credential")
    mode = server_config.get("credential_mode") or (
        credential.get("mode") if isinstance(credential, dict) else None
    )
    # Only a person's own connection ends with their session.
    shared = str(mode or "none").strip().lower() != "per_user"
    if live.get("healthy") is False and live.get("last_refreshed_at") and shared:
        return False
    return None


def server_status(org_id: str, servers: dict[str, Any]) -> dict[str, Any]:
    """``servers`` and the totals of an MCP status answer. Without the gateway's
    answer only ``live_status_unavailable``, and {} when it has nothing to say of
    this organization.

    A server that the gateway does not list, or cannot judge yet, stays only
    "configured".
    """
    try:
        status = gateway_mcp_admin.get_status(org_id, timeout=_STATUS_TIMEOUT)
    except GatewayClientError as exc:
        code = exc.error_code or exc.plain_error_code
        if exc.status_code == 404 and code == "org_not_found":
            # The gateway has not loaded this organization's servers yet.
            return {}
        logger.warning(
            "mcp_status_gateway_unavailable",
            org_id=org_id,
            status_code=exc.status_code,
            error_code=code,
        )
        return {"live_status_unavailable": True}
    if not gateway_mcp_admin.is_org_scoped_status(status):
        # A gateway from before organizations had servers of their own answers
        # with the operator's.
        return {}
    listed: Any = status["servers"]
    by_id = {row.get("server_id"): row for row in listed}
    rows = []
    for server_id, config in servers.items():
        row: dict[str, Any] = {"id": server_id, "status": "configured"}
        live = by_id.get(server_id)
        if live is not None:
            config = config if isinstance(config, dict) else {}
            health = reported_health(live, config)
            if health is not None:
                row["healthy"] = health
            row |= {name: live[name] for name in _REPORTED if live.get(name)}
            if error := str(live.get("last_error") or "").strip():
                row["last_error"] = shown_error(error, config.get("url"))
            if health is not None:
                row.setdefault("tool_count", 0)
        rows.append(row)
    totals = {name: status.get(name) for name in _TOTALS}
    answer: dict[str, Any] = {
        "servers": rows,
        **{name: total for name, total in totals.items() if isinstance(total, int)},
    }
    if isinstance(access := status.get("access_default"), str):
        answer["access_default"] = access
    return answer
