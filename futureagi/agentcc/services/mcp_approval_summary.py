"""What an approval asks for: the arguments its fingerprint binds, as sent.

The gateway's approval record carries the call's binding only: the tool, the
virtual server, the run, the requesting principal and a SHA-256 fingerprint of
the canonical arguments (CanonicalApprovalArgs: Go's json.Marshal). The
arguments themselves are stored only on the tool-call rows the gateway sends
under content mode ``full``. The record does not name its approval, so a call
is joined to an approval by its organization and binding (virtual server,
server and upstream tool, principal, run), and its stored arguments are used
only when they hash to the approval's own fingerprint. Nothing is guessed:
with no matching stored arguments the console says they were not recorded.

The matching arguments are listed whole, one line per leaf (every string,
number, boolean, null, empty object and empty array): its JSON path and its
value as a JSON literal, in the canonical key order. Nothing is parsed,
summarised, cut short or left out. A string is quoted and a number, boolean or
null is not, so ``"3"`` and ``3`` read differently. Every character that
prints nothing, moves text or draws on the character before it (control,
format, bidi, zero-width, combining marks, separators other than the space,
unassigned and private-use code points, and the other default-ignorable code
points) is written as a visible ``\\uXXXX`` escape here, in keys and values
alike, so ``"e"`` followed by U+0301 reads differently from the precomposed
U+00E9, which is shown as is. The console renders the text as text, never as
HTML, and writes any such character that still reaches it raw the same way.

A call whose lines are too large to show (see ``LEAF_LIMIT`` and
``TOTAL_LIMIT``) is listed with no lines and ``over_limit``; the console
offers only Deny for it.

Numbers are compared as the console reads them back: the webhook parses the
record with Python's json (an integer as an int, any other number as a
float), the row's jsonb column keeps that, and json.dumps writes it here, so
10.50 reads as 10.5, 1e2 as 100.0 and -0 as 0. The gateway spells each number
of the canonical arguments that same way whenever it is exactly the same
value (canonicalNumber in approval_bindings.go), and sends that spelling, so
such a call matches. A number read back as another value (0.1 for
0.10000000000000000001) keeps its own spelling at the gateway and never
matches: Deny only. The shared cases are
api_contracts/gateway/mcp-approval-number-cases.json.

With the organization's redactor on, the gateway's meter stores a call's
arguments with the strings it matches redacted (meter/content.go), so the
stored arguments no longer hash to the approval's fingerprint: the call is
listed as ``not_matched``, not approvable, and can only be denied. That is
deliberate. The approval binds, and the gateway sends, the unredacted
arguments; the redacted ones are not what would be sent, so they are never
shown as such, and the fingerprint is never recomputed from them.

``call_view`` is the one display decision: the list shows its result, and the
decision view recomputes it from the stored call before an approve reaches
the gateway. Its ``approvable`` is true only when the arguments that hash to
the approval's fingerprint are listed whole; a call too large to show, or
whose arguments are not shown at all (not recorded, recorded but not
matching, still on their way), is not approvable, and the decision view
refuses to approve it.
"""

import json
import math
import re
import unicodedata
import uuid
from datetime import timedelta
from hashlib import sha256

from accounts.models.organization_membership import OrganizationMembership

VALUE_LIMIT = 160
NAME_LIMIT = 80
# The size of a line is the UTF-8 byte length of its displayed text: the
# leaf's JSON path plus its displayed value (the JSON literal with its
# escapes), as returned in "name" and "value". A call is too large to show
# when any one line is over LEAF_LIMIT bytes, or when its lines together are
# over TOTAL_LIMIT bytes.
LEAF_LIMIT = 2 * 1024
TOTAL_LIMIT = 16 * 1024
CANDIDATE_LIMIT = 20
# A call is recorded when it finishes, a little after its approval was made.
LOOKBACK = timedelta(minutes=5)
# The approval is listed from the gateway at once, but its call's row arrives
# through the gateway's log webhook, flushed every few seconds. Until then a
# new request says its arguments are on their way, not that they were lost.
RECORD_WAIT = timedelta(seconds=30)
APPROVAL_REQUIRED = "approval_required"

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]")
# Characters that print nothing but are not whitespace: read as a space.
_BLANK = re.compile("[\u115f\u1160\u3164\uffa0\u2800]")
# Default_Ignorable_Code_Point characters that are not blanks.
_IGNORABLE = re.compile(
    "[\u00ad\u034f\u061c\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\ufe00-\ufe0f\ufeff\ufff0-\ufff8\U0001bca0-\U0001bca3"
    "\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
_SPACE = re.compile(r"\s+")
# Unicode categories written as escapes: control, format (bidi controls and
# zero-width characters among them), surrogate, private use, unassigned,
# line and paragraph separators, and nonspacing and enclosing combining marks
# (which draw on the character before them: U+0338 strikes through a digit,
# U+0301 after "e" reads as U+00E9, a stack of them covers the text around).
# Space separators other than U+0020 too.
_ESCAPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Mn", "Me"})
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_MESSAGE_ID = ("id", "message_id", "messageid", "message-id")
_RESULT_TEXT = ("message", "status", "detail")


def _plain(text):
    """One line of what a person sees: no control, format or other
    default-ignorable characters, invisible separators read as spaces."""
    text = _CONTROL.sub("", str(text))
    if not text.isascii():
        text = _IGNORABLE.sub("", _BLANK.sub(" ", text))
        text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return _SPACE.sub(" ", text).strip()


def clip(value, limit):
    """One line of plain text, at most ``limit`` characters with an ellipsis.
    Used for names and results, never for the arguments."""
    text = _plain(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _canonical_float(value):
    """Match the gateway's ``consoleFloat`` spelling for finite floats.

    ``-0.0`` normalizes to ``0.0`` (matching Postgres ``jsonb`` and Go's
    ``consoleFloat``). Finite floats with magnitude ``>= 1e16`` expand their
    shortest round-trip decimal representation into an exact integer without an
    exponent, matching Go's ``strconv.FormatFloat(f, 'e', -1, 64)`` expansion.
    Non-finite values are left unchanged so ``json.dumps(..., allow_nan=False)``
    rejects them.
    """
    if not math.isfinite(value):
        return value
    if value == 0.0:
        return 0.0
    if abs(value) >= 1e16:
        rendered = repr(value)
        negative = rendered.startswith("-")
        body = rendered[1:] if negative else rendered
        mantissa, exp_text = body.split("e")
        exp = int(exp_text)
        digits = mantissa.replace(".", "")
        integer = int(digits + "0" * (exp + 1 - len(digits)))
        return -integer if negative else integer
    return value


def _canonicalize_numbers(value, _seen=None):
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        return _canonical_float(value)
    if isinstance(value, (dict, list)):
        if _seen is None:
            _seen = set()
        obj_id = id(value)
        if obj_id in _seen:
            raise ValueError("Circular reference detected")
        _seen.add(obj_id)
        try:
            if isinstance(value, dict):
                return {k: _canonicalize_numbers(v, _seen) for k, v in value.items()}
            return [_canonicalize_numbers(v, _seen) for v in value]
        finally:
            _seen.remove(obj_id)
    return value


def args_fingerprint(arguments):
    """The gateway's CanonicalApprovalArgs: SHA-256 of Go's json.Marshal."""
    if not isinstance(arguments, dict):
        return None
    try:
        text = json.dumps(
            _canonicalize_numbers(arguments),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None
    for char, escaped in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escaped)
    return sha256(text.encode()).hexdigest()


def _hidden(ch):
    """Whether a character prints nothing, moves text around it or is a
    combining mark drawn on the character before it."""
    if ch == " ":
        return False
    if ch.isascii():
        return not ch.isprintable()
    category = unicodedata.category(ch)
    return (
        category in _ESCAPED_CATEGORIES
        or category == "Zs"
        or bool(_IGNORABLE.match(ch) or _BLANK.match(ch))
    )


def _escape(ch):
    code = ord(ch)
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    code -= 0x10000
    return f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}"


def visible(text):
    """``text`` with every character that prints nothing, moves text or is a
    combining mark written as its JSON escape (U+200B as ``\\u200b``, U+0301
    as ``\\u0301``; outside the basic plane, its surrogate pair as two
    escapes). The one place the server escapes the arguments, keys and values."""
    if text.isascii() and text.isprintable():
        return text
    return "".join(_escape(ch) if _hidden(ch) else ch for ch in text)


def _literal(value):
    """A leaf's value as its JSON literal and its JSON type."""
    if isinstance(value, str):
        return visible(json.dumps(value, ensure_ascii=False)), "string"
    if isinstance(value, bool):
        return ("true" if value else "false"), "boolean"
    if value is None:
        return "null", "null"
    if isinstance(value, float):
        return json.dumps(_canonical_float(value), allow_nan=False), "number"
    if isinstance(value, int):
        return json.dumps(value, allow_nan=False), "number"
    if isinstance(value, dict):
        return "{}", "object"
    if isinstance(value, list):
        return "[]", "array"
    raise TypeError("Not a JSON value")


def _key(path, key):
    if _IDENTIFIER.match(key):
        return f"{path}.{key}" if path else key
    return f"{path}[{visible(json.dumps(key, ensure_ascii=False))}]"


def _leaves(arguments):
    """Each leaf as (JSON path, value), in canonical (sorted key) order."""
    stack = [("", arguments)]
    while stack:
        path, value = stack.pop()
        if len(path) > LEAF_LIMIT:
            # A path longer than a line may be (a deep or cyclic value): the
            # call is too large to show, whatever lies below.
            yield path, None
            return
        if isinstance(value, dict) and value:
            stack.extend(
                (_key(path, str(key)), value[key])
                for key in sorted(value, key=str, reverse=True)
            )
        elif isinstance(value, list) and value:
            stack.extend(
                (f"{path}[{index}]", value[index])
                for index in range(len(value) - 1, -1, -1)
            )
        else:
            yield path or "$", value


def _size(name, value):
    return len(name.encode("utf-8", "surrogatepass")) + len(
        value.encode("utf-8", "surrogatepass")
    )


def fields_view(arguments):
    """The arguments as lines of text: every leaf's JSON path and its value,
    whole, or no lines and ``over_limit`` when they are too large to show."""
    fields = []
    total = 0
    over = False
    for name, raw in _leaves(arguments):
        value, kind = _literal(raw)
        size = _size(name, value)
        total += size
        if size > LEAF_LIMIT or total > TOTAL_LIMIT:
            over = True
            break
        field = {"name": name, "value": value, "type": kind}
        if kind == "string" and "@" in value and not value.isascii():
            # An address-like value with a character a lookalike could hide in.
            field["non_ascii"] = True
        fields.append(field)
    view = {
        "kind": "fields",
        "args_hash": args_fingerprint(arguments),
        "over_limit": over,
        "fields": [] if over else fields,
    }
    if not over:
        view["size"] = total
    return view


def summarize_arguments(arguments):
    """What a person reads before deciding: every leaf of the arguments."""
    return fields_view(arguments)


def _approval_id_candidates(rec):
    raw = rec.get("approval_id") or rec.get("id") or ""
    if not isinstance(raw, str):
        return set()
    raw = raw.strip()
    if not raw:
        return set()
    return {raw, sha256(raw.encode()).hexdigest()}


def _row_approval_id(row):
    direct = getattr(row, "approval_id", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    evidence = getattr(row, "evidence", None)
    if isinstance(evidence, dict):
        ev_id = evidence.get("approval_id")
        if isinstance(ev_id, str) and ev_id.strip():
            return ev_id.strip()
    return ""


def _row_end_user(row):
    direct = getattr(row, "end_user", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    evidence = getattr(row, "evidence", None)
    if not isinstance(evidence, dict):
        return ""
    ev_eu = evidence.get("end_user")
    if isinstance(ev_eu, str) and ev_eu.strip():
        return ev_eu.strip()
    identity = evidence.get("identity")
    if isinstance(identity, dict):
        for key in ("end_user", "external_user_id", "end_user_id"):
            val = identity.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _filter_binding_rows(rows, rec):
    """Narrow candidate tool-call rows to this approval's exact id and end_user.

    When ``rec`` binds an ``end_user``, only rows recorded for that exact
    ``end_user`` may match (never another end user's call or an unbound call).
    Conversely, an unbound approval never matches a call scoped to an end user.
    When ``rec`` carries an approval id, rows tagged with a different approval
    id are excluded, and exact approval-id matches take precedence over
    untagged legacy rows.
    """
    rec_end_user = rec.get("end_user")
    rec_end_user = rec_end_user.strip() if isinstance(rec_end_user, str) else ""
    if rec_end_user:
        rows = [row for row in rows if _row_end_user(row) == rec_end_user]
    else:
        rows = [row for row in rows if not _row_end_user(row)]

    approval_ids = _approval_id_candidates(rec)
    if approval_ids:
        rows = [
            row
            for row in rows
            if not _row_approval_id(row) or _row_approval_id(row) in approval_ids
        ]
        exact = [row for row in rows if _row_approval_id(row) in approval_ids]
        if exact:
            rows = exact

    return rows


def _binding(organization, rec):
    """The organization's tool-call rows with the approval's binding.

    The principal is matched whole (its kind, key, user and OAuth client),
    for a gateway record and for an audit row (the decision view's copy of
    the binding the console listed) alike: a call of another user, client or
    principal kind made with the same key is never this approval's call.
    Neither the gateway's principal nor a tool-call row names a workspace:
    the principal's key and user determine it, so matching them matches it.
    """
    from django.db.models import Q

    from agentcc.models import AgentccToolCall

    server, _, upstream = rec.get("tool", "").partition("/")
    principal = rec.get("principal") or {}
    qs = AgentccToolCall.objects.filter(
        organization=organization,
        virtual_server_id=rec.get("virtual_server_id", ""),
        server_id=server,
        upstream_tool=upstream,
        agent_run_id=rec.get("agent_run_id", ""),
        principal_kind=principal.get("kind", ""),
        api_key_id=principal.get("key_id", ""),
        user_id=principal.get("user_id", ""),
        client_id=principal.get("client_id", ""),
    )
    approval_ids = _approval_id_candidates(rec)
    if approval_ids:
        qs = qs.filter(Q(approval_id__in=approval_ids) | Q(approval_id=""))
    return qs


def _matching(rows, args_hash):
    return next(
        (
            row
            for row in rows
            if row.arguments is not None
            and args_fingerprint(row.arguments) == args_hash
        ),
        None,
    )


def _when(value):
    from django.utils.dateparse import parse_datetime

    return parse_datetime(value) if isinstance(value, str) else value


def _requested_call(organization, rec):
    requested = _when(rec.get("requested_at"))
    expires = _when(rec.get("expires_at"))
    rows = _binding(organization, rec).filter(
        error_code=APPROVAL_REQUIRED, started_at__gte=requested - LOOKBACK
    )
    if expires is not None:
        rows = rows.filter(started_at__lte=expires)
    rows = _filter_binding_rows(
        list(rows.order_by("started_at", "pk")[:CANDIDATE_LIMIT]),
        rec,
    )
    return rows, _matching(rows, rec.get("args_hash"))


def call_view(organization, rec):
    """What the console shows of an approval's call, and whether it may be
    approved: ``(view, rows, call)``, the view as the list returns it in
    ``call``, the candidate rows and the stored call whose arguments it lists.

    The one display decision. ``approvable`` is true only when the stored
    arguments that hash to the approval's fingerprint are listed whole: every
    other case (too large to show, not recorded, not matching, still on its
    way) shows less than the call binds, so it is false.
    """
    rows, call = _requested_call(organization, rec)
    if call is not None:
        # Every leaf of the arguments that hash to the approval's
        # fingerprint; the row's id links to them in Tool calls.
        view = {
            "recorded": True,
            "reason": "recorded",
            "call_id": call.pk,
            **summarize_arguments(call.arguments),
        }
        view["approvable"] = (
            not view["over_limit"]
            and bool(view["fields"])
            and view["args_hash"] is not None
            and view["args_hash"] == rec.get("args_hash")
        )
    elif any(_truncated(row.arguments) for row in rows):
        # The gateway stored only its meter's wrapper for arguments over its
        # content cap: the arguments were never stored, so they are too
        # large to show and there is nothing to link to (no call_id).
        view = {
            "recorded": True,
            "reason": "too_large",
            "kind": "fields",
            "args_hash": rec.get("args_hash"),
            "over_limit": True,
            "fields": [],
            "approvable": False,
        }
    elif any(row.arguments is not None for row in rows):
        # Stored arguments that do not hash to the approval's fingerprint
        # (redacted when recorded, or another call) are never shown.
        view = {"recorded": False, "reason": "not_matched", "approvable": False}
    elif not rows and _recent(rec):
        # No row for this call yet: it is still on its way from the
        # gateway's log webhook. The console asks again shortly.
        view = {"recorded": False, "reason": "awaiting_record", "approvable": False}
    else:
        view = {"recorded": False, "reason": "not_recorded", "approvable": False}
    return view, rows, call


_TRUNCATED_KEYS = frozenset({"truncated", "original_bytes", "prefix"})


def _truncated(arguments):
    """Whether stored arguments are the gateway meter's wrapper for content
    over its cap: {"truncated": true, "original_bytes": n, "prefix": ...}
    (agentcc-gateway internal/mcp/meter/content.go), and nothing else."""
    return (
        isinstance(arguments, dict)
        and set(arguments) == _TRUNCATED_KEYS
        and arguments["truncated"] is True
    )


def _recent(rec):
    from django.utils import timezone

    requested = _when(rec.get("requested_at"))
    if requested is None:
        return False
    return timezone.now() - requested < RECORD_WAIT


def _used_call(organization, rec):
    since = _when(rec.get("decided_at")) or _when(rec.get("requested_at"))
    rows = _filter_binding_rows(
        list(
            _binding(organization, rec)
            .filter(outcome__in=("success", "is_error"), started_at__gte=since)
            .order_by("started_at", "pk")[:CANDIDATE_LIMIT]
        ),
        rec,
    )
    return _matching(rows, rec.get("args_hash"))


def _find(value, keys, depth=0):
    if depth > 4:
        return None
    if isinstance(value, dict):
        lower = {str(k).lower(): v for k, v in value.items()}
        for key in keys:
            found = lower.get(key)
            if isinstance(found, (str, int)) and not isinstance(found, bool):
                if str(found):
                    return str(found)
        items = value.values()
    elif isinstance(value, list):
        items = value  # type: ignore[assignment]
    else:
        return None
    for item in items:
        found = _find(item, keys, depth + 1)
        if found:
            return found
    return None


def _result_payload(result):
    """The tool's answer: structured content, or its text parsed as JSON."""
    if not isinstance(result, dict):
        return result, None
    if isinstance(result.get("structuredContent"), (dict, list)):
        return result["structuredContent"], None
    texts = [
        item.get("text")
        for item in result.get("content") or []
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]
    if not texts:
        return result, None
    try:
        return json.loads(texts[0]), texts[0]  # type: ignore[arg-type]
    except ValueError:
        return None, texts[0]


def summarize_result(row):
    summary = {"call_id": row.pk, "outcome": row.outcome or "success"}
    if row.result is None:
        summary["recorded"] = False
        return summary
    summary["recorded"] = True
    payload, text = _result_payload(row.result)
    message_id = _find(payload, _MESSAGE_ID)
    if message_id:
        summary["message_id"] = clip(message_id, VALUE_LIMIT)
    line = _find(payload, _RESULT_TEXT) or text
    if line:
        summary["summary"] = clip(line, VALUE_LIMIT)
    return summary


def _person(user):
    if user is None:
        return ""
    return clip(user.name or user.email or "", NAME_LIMIT)


def _uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _members(organization, ids):
    """Names of the organization's members among ``ids``; others name nobody."""
    from accounts.models import User

    ids = {value: _uuid(value) for value in ids if value}
    wanted = {value for value in ids.values() if value}
    if not wanted:
        return {}
    member_ids = set(
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization, user_id__in=wanted
        ).values_list("user_id", flat=True)
    )
    names = {
        str(user.pk): _person(user) for user in User.objects.filter(pk__in=member_ids)
    }
    return {raw: names[found] for raw, found in ids.items() if names.get(found)}


def _keys(organization, key_ids):
    from agentcc.models import AgentccAPIKey

    key_ids = {value for value in key_ids if value}
    if not key_ids:
        return {}
    keys = AgentccAPIKey.objects.filter(
        organization=organization, gateway_key_id__in=key_ids, deleted=False
    )
    return {key.gateway_key_id: key for key in keys}


def _clients(client_ids):
    """Display names of the OAuth clients among ``client_ids``. The client
    chose its name itself, so it is cut and cleaned like every other name."""
    from agentcc.models.mcp_oauth import AgentccMCPOAuthClient

    wanted = {value for value in client_ids if value}
    if not wanted:
        return {}
    return {
        row.client_id: clip(row.metadata.get("client_name") or "", NAME_LIMIT)
        for row in AgentccMCPOAuthClient.objects.filter(client_id__in=wanted)
        if isinstance(row.metadata, dict)
    }


def _requester(rec, keys, members, clients, call):
    principal = rec.get("principal") or {}
    out = {}
    key = keys.get(principal.get("key_id", ""))
    if key is not None:
        out["key_name"] = clip(key.name, NAME_LIMIT)
        # Only a member of the organization is named, as on the keys page.
        owner = members.get(str(key.user_id)) or clip(key.owner, NAME_LIMIT)
        if owner:
            out["key_owner"] = owner
    user_name = members.get(principal.get("user_id", ""))
    if user_name:
        out["user_name"] = user_name
    client_name = clients.get(principal.get("client_id", ""))
    if client_name:
        out["client_name"] = client_name
    if call is not None:
        agent = call.agent_id or call.agent_workflow
        if agent:
            out["agent_name"] = clip(agent, NAME_LIMIT)
    return {name: value for name, value in out.items() if value}


def summarize(organization, records):
    """Each approval record with its call, requester, decider and result."""
    records = list(records)
    principals = [rec.get("principal") or {} for rec in records]
    keys = _keys(organization, (p.get("key_id", "") for p in principals))
    members = _members(
        organization,
        [p.get("user_id", "") for p in principals]
        + [rec.get("decided_by", "") for rec in records]
        + [str(key.user_id) for key in keys.values() if key.user_id],
    )
    clients = _clients(p.get("client_id", "") for p in principals)
    out = []
    for rec in records:
        rec = dict(rec)
        rec["call"], rows, call = call_view(organization, rec)
        source = call or (rows[0] if rows else None)
        rec["requested_by"] = _requester(rec, keys, members, clients, source)
        decider = members.get(rec.get("decided_by", ""))
        if decider:
            rec["decided_by_name"] = decider
        if rec.get("status") in ("approved", "used"):
            used = _used_call(organization, rec)
            if used is not None:
                rec["used_call"] = summarize_result(used)
        out.append(rec)
    return out


# Why the console cannot approve: word for word as the decision view sends it.
STALE = (
    "The arguments shown are not the ones this request is bound to. Refresh"
    " before deciding."
)
TOO_LARGE = (
    "These arguments are too large to show here, so this request cannot be"
    " approved here."
)
NOT_SHOWN = (
    "The arguments of this request are not shown here, so it cannot be approved here."
)


def approve_refusal(organization, approval_id, args_hash):
    """Why an approve decision must not reach the gateway, or None.

    ``args_hash`` is the fingerprint of the arguments the person was shown.
    It must be the approval's own (its audit row holds the binding the console
    listed, its whole principal among it; a binding never changes), and
    ``call_view`` recomputed from that binding and the stored calls must find
    the call approvable: the arguments of that principal's own call listed
    whole. Anything else is refused, whatever the console showed.
    """
    from agentcc.models import AgentccMCPApproval

    digest = sha256(approval_id.encode()).hexdigest()
    audit = AgentccMCPApproval.objects.filter(
        organization=organization, approval_digest=digest
    ).first()
    if audit is None or audit.args_hash != args_hash:
        return STALE
    if not audit.principal_kind:
        # Projected before its whole principal was recorded: its key alone
        # would match another user's or client's call. A refresh records it.
        return STALE
    rec = {
        "virtual_server_id": audit.virtual_server_id,
        "tool": audit.tool,
        "agent_run_id": audit.agent_run_id,
        "principal": {
            "kind": audit.principal_kind,
            "key_id": audit.api_key_id,
            "user_id": audit.user_id,
            "client_id": audit.client_id,
        },
        "args_hash": audit.args_hash,
        "requested_at": audit.requested_at,
        "expires_at": audit.expires_at,
    }
    try:
        view, _, _ = call_view(organization, rec)
    except (ValueError, TypeError, RecursionError):
        # Arguments that cannot be listed are not shown.
        return NOT_SHOWN
    if view["approvable"]:
        return None
    if view.get("over_limit"):
        return TOO_LARGE
    return NOT_SHOWN
