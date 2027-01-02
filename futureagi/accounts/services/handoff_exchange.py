"""One-time codes that carry a freshly minted session from a redirect to the app.

CR-07: a bearer,
access or refresh token must never travel in a URL, where browser history,
proxy and CDN access logs and every page-URL analytics or error SDK would keep
it. Every login handoff (OAuth SSO, SAML, SOS and AWS Marketplace)
redirects with an opaque code instead. The app redeems the code once, by a
JSON POST from its own origin, and receives the tokens only in that response
body.

The record lives in the Django cache under a digest of the code, never the
code itself, and is bound to the handoff kind it was issued for. Single use
requires an atomic delete that reports the winner (Redis DEL, Memcached
DELETE, or LocMemCache under its lock). A prior read never authorizes a
redeem: only the caller that actually deletes the live record may return it.
Backends without an unambiguous delete result fail closed. Every refusal is
the same ``HandoffRefused``: a caller cannot tell a spent code from an expired,
unknown or wrong-kind one. The one exception to single use is an onboarding
code whose sign-up failed or was refused for a reason the buyer can correct: its
redeemer may put it back inside its original deadline (``restore``).

An OAuth (Google, GitHub, Microsoft), SAML or AWS Marketplace login code is
also bound to the browser it was issued to. The issuing response sets a short-lived HttpOnly cookie holding a
random binder, and the record keeps only the binder's digest. Redeeming such a
code requires that cookie, so a code copied out of one browser's redirect
cannot sign another browser into that account.

Over HTTPS the binder cookie is named with the __Host- prefix, so the browser
keeps it only when it is Secure, host-only (no Domain) and Path=/: a sibling
subdomain cannot plant or overwrite it. Local http development sends it without
Secure, and browsers drop a __Host- cookie that is not Secure, so there it
keeps the plain name. The redeem endpoint reads it from the raw Cookie header
by that exact name.
"""

import hashlib
import hmac
import math
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache

logger = structlog.get_logger(__name__)

# At most 60 seconds for a login or socket code; this also bounds a pasted SOS
# copy-link.
HANDOFF_CODE_TTL_SECONDS = 60
# An onboarding code mints no session. The previous release's web app does not
# exchange it on page load: it sends the code itself once the buyer has filled in
# the sign-up form. So it lives as long as the purchase session behind it
# (accounts.aws_marketplace_utils.create_onboarding_token).
AWS_ONBOARDING_CODE_TTL_SECONDS = 15 * 60
# 32 bytes from the OS CSPRNG (256 bits); the security floor is 128.
HANDOFF_CODE_BYTES = 32

KIND_SSO = "sso"
KIND_SAML = "saml"
KIND_SOS = "sos"
KIND_AWS_MARKETPLACE = "aws_marketplace"
KIND_AWS_ONBOARDING = "aws_marketplace_onboarding"
KIND_WS = "ws"
LOGIN_HANDOFF_KINDS = frozenset({KIND_SSO, KIND_SAML, KIND_SOS, KIND_AWS_MARKETPLACE})
# Login kinds whose code is redeemed only by the browser it was issued to.
BROWSER_BOUND_KINDS = frozenset({KIND_SSO, KIND_SAML, KIND_SOS, KIND_AWS_MARKETPLACE})
HANDOFF_KINDS = LOGIN_HANDOFF_KINDS | {KIND_WS, KIND_AWS_ONBOARDING}
# An onboarding code mints no session: its consumer still has to finish
# sign-up, so a refusal the buyer can correct may hand it back (``restore``).
RESTORABLE_KINDS = frozenset({KIND_AWS_ONBOARDING})
WS_QUERY_FIELDS = {
    "/ws/connect/": frozenset({"organization_id"}),
    "/ws/simulation-updates/": frozenset({"test_id", "organization_id"}),
    "/ws/prompt-stream/": frozenset({"workspace_id"}),
    "/ws/falcon-ai/": frozenset({"workspace_id"}),
}

_CODE_SHAPE = re.compile(r"[A-Za-z0-9_-]{43}")
_BINDER_SHAPE = re.compile(r"[A-Za-z0-9_-]{43}")
_RECORD_PREFIX = "handoff_exchange:record:"
BINDER_COOKIE_PREFIX = "fai_handoff_b_"
BINDER_COOKIE_HOST_PREFIX = "__Host-"
BINDER_COOKIE_PATH = "/"
_INSECURE_COOKIE_ENVS = frozenset({"local", "test", "development"})


class HandoffPayload(TypedDict):
    access: str
    refresh: str | None


class WebSocketPayload(TypedDict):
    user_id: str
    session_id: str
    path: str
    query: dict[str, str]


class OnboardingPayload(TypedDict):
    onboarding_token: str


ExchangePayload = HandoffPayload | WebSocketPayload | OnboardingPayload


class HandoffRefused(Exception):
    """The one categorical refusal for any code that cannot be redeemed."""


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def binder_cookie_secure() -> bool:
    """Whether the binder cookie is sent Secure (HTTPS outside local/test/dev)."""
    if getattr(settings, "ENV_TYPE", "") in _INSECURE_COOKIE_ENVS:
        return False
    base_url = getattr(settings, "BASE_URL", "") or ""
    if base_url:
        return urlsplit(base_url).scheme.lower() == "https"
    return True


def binder_cookie_name(code: str) -> str:
    """The cookie that binds ``code`` to its browser.

    Named per code so parallel sign-ins in one browser keep their own binder.
    The label is domain-separated from the record key's digest. A Secure
    binder carries the __Host- prefix.
    """
    label = hashlib.sha256(f"handoff-binder:{code}".encode()).hexdigest()[:16]
    name = f"{BINDER_COOKIE_PREFIX}{label}"
    if binder_cookie_secure():
        return f"{BINDER_COOKIE_HOST_PREFIX}{name}"
    return name


def _bound_payload(kind: str, payload: Mapping[str, Any]) -> ExchangePayload:
    if kind not in HANDOFF_KINDS or not isinstance(payload, dict):
        raise ValueError("Invalid handoff payload.")
    if kind == KIND_WS:
        # No bearer is stored, even as an optional/extra field. Only the live
        # session identity is carried; the socket revalidates its database row.
        if set(payload) != {"user_id", "session_id", "path", "query"}:
            raise ValueError("Invalid socket ticket payload.")
        user_id = str(UUID(str(payload["user_id"])))
        session_id = str(UUID(str(payload["session_id"])))
        path, query = payload["path"], payload["query"]
        if not isinstance(path, str) or path not in WS_QUERY_FIELDS:
            raise ValueError("Invalid socket path.")
        if not isinstance(query, dict) or set(query) - WS_QUERY_FIELDS[path]:
            raise ValueError("Invalid socket parameters.")
        if any(
            not isinstance(value, str) or not value or len(value) > 256
            for value in query.values()
        ):
            raise ValueError("Invalid socket parameters.")
        normalized_query = dict(query)
        if "organization_id" in normalized_query:
            normalized_query["organization_id"] = str(
                UUID(normalized_query["organization_id"])
            )
        return {
            "user_id": user_id,
            "session_id": session_id,
            "path": path,
            "query": normalized_query,
        }
    if kind == KIND_AWS_ONBOARDING:
        token = payload.get("onboarding_token")
        if not isinstance(token, str) or not token:
            raise ValueError("Invalid onboarding handoff.")
        return {"onboarding_token": token}
    access, refresh = payload.get("access"), payload.get("refresh")
    if not isinstance(access, str) or not access:
        raise ValueError("A handoff must carry a minted session.")
    if refresh is not None and (not isinstance(refresh, str) or not refresh):
        raise ValueError("A handoff refresh token must be a non-empty string.")
    return {"access": access, "refresh": refresh}


def issue(kind: str, payload: Mapping[str, Any], *, binder: str | None = None) -> str:
    """Store a kind-bound login, onboarding capability or socket identity once.

    With ``binder`` (``new_binder``), the record keeps the binder's digest and
    the code redeems only when the same binder is presented.
    """
    bound_payload = _bound_payload(kind, payload)
    if binder is not None and (
        kind not in BROWSER_BOUND_KINDS
        or not isinstance(binder, str)
        or not _BINDER_SHAPE.fullmatch(binder)
    ):
        raise ValueError("Invalid handoff binder.")
    code = secrets.token_urlsafe(HANDOFF_CODE_BYTES)
    ttl = (
        AWS_ONBOARDING_CODE_TTL_SECONDS
        if kind == KIND_AWS_ONBOARDING
        else HANDOFF_CODE_TTL_SECONDS
    )
    record = {
        "kind": kind,
        "payload": bound_payload,
        "expires_at": time.time() + ttl,
    }
    if binder is not None:
        record["binder_digest"] = binder_digest(binder)
    if not cache.add(f"{_RECORD_PREFIX}{_digest(code)}", record, timeout=ttl):
        # A 256-bit collision is not a real event; refuse rather than overwrite.
        raise RuntimeError("Handoff code could not be stored.")
    logger.info("handoff_code_issued", kind=kind)
    return code


def new_binder() -> str:
    """A fresh browser binder for ``issue(..., binder=...)``.

    The caller sets it on the issuing response with
    ``accounts.views.handoff_exchange.set_binder_cookie``.
    """
    return secrets.token_urlsafe(HANDOFF_CODE_BYTES)


def _binder_matches(record: dict, kind: str, binder: object) -> bool:
    """Whether the presented binder satisfies the record's browser binding.

    ``binder`` is one value or a tuple of the values the browser sent under
    the binder cookie's name; any one of them may match.
    """
    expected = record.get("binder_digest")
    if expected is None:
        # A browser-bound kind fails closed when its record carries no binding.
        return kind not in BROWSER_BOUND_KINDS
    return binder_matches_digest(expected, binder)


def binder_digest(binder: str) -> str:
    """The stored form of a browser binder; the binder itself is never stored."""
    return _digest(binder)


def binder_matches_digest(expected_digest: object, presented: object) -> bool:
    """Whether any presented binder hashes to ``expected_digest``.

    ``presented`` is one value or a tuple of the values the browser sent under
    the binder cookie's name; any one of them may match.
    """
    if not isinstance(expected_digest, str):
        return False
    candidates = presented if isinstance(presented, tuple) else (presented,)
    shaped = [
        candidate
        for candidate in candidates
        if isinstance(candidate, str) and _BINDER_SHAPE.fullmatch(candidate)
    ]
    return any(
        hmac.compare_digest(_digest(candidate), expected_digest) for candidate in shaped
    )


def redeem(code: object, kind: object, *, binder: object = None) -> ExchangePayload:
    """Return the payload behind ``code`` exactly once, or raise HandoffRefused.

    A code is spent by the first redeem that reaches it, whatever the kind
    named or binder presented, so a wrong-kind or unbound attempt cannot be
    retried. An OAuth, SAML or AWS Marketplace login code also needs the binder
    its issuing response set in the browser.
    """
    return redeem_with_deadline(code, kind, binder=binder)[0]


def redeem_with_deadline(
    code: object, kind: object, *, binder: object = None
) -> tuple[ExchangePayload, float]:
    """``redeem``, also returning the code's original deadline for ``restore``."""
    if not isinstance(code, str) or not _CODE_SHAPE.fullmatch(code):
        raise HandoffRefused()
    if not isinstance(kind, str) or kind not in HANDOFF_KINDS:
        raise HandoffRefused()

    digest = _digest(code)
    record_key = f"{_RECORD_PREFIX}{digest}"
    record = cache.get(record_key)
    if record is None:
        raise HandoffRefused()
    # The delete, not the earlier read, selects exactly one winner. Accept
    # only a true boolean or the integer count 1, never a truthy sentinel.
    deleted: object = cache.delete(record_key)
    if not (deleted is True or (type(deleted) is int and deleted == 1)):
        raise HandoffRefused()
    # LocMemCache can delete an expired-but-not-yet-purged entry. Also refuse
    # a reader paused past expiry even if its delete won. Old envelopes with
    # no deadline fail closed rather than bypassing this check.
    expires_at = record.get("expires_at", 0)
    if expires_at <= time.time():
        raise HandoffRefused()

    if record.get("kind") != kind:
        logger.warning("handoff_code_kind_mismatch", kind=kind)
        raise HandoffRefused()
    if not _binder_matches(record, kind, binder):
        logger.warning("handoff_code_browser_unbound", kind=kind)
        raise HandoffRefused()
    try:
        payload = _bound_payload(kind, record["payload"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise HandoffRefused() from exc
    logger.info("handoff_code_redeemed", kind=kind)
    return payload, expires_at


def restore(
    code: str, kind: str, payload: Mapping[str, Any], expires_at: float
) -> bool:
    """Put back an onboarding code its redeemer refused for a fixable reason.

    Only for the caller that won ``redeem_with_deadline`` and then created no
    user, for example because the email it was given already has an account or
    a server error undid the sign-up. The record keeps its original deadline, so this
    never extends a code's life, and ``cache.add`` never overwrites a live
    record. Login and socket codes stay strictly single use. Returns whether
    the code can be redeemed again.
    """
    if kind not in RESTORABLE_KINDS:
        raise ValueError("Only an onboarding code can be restored.")
    if not isinstance(code, str) or not _CODE_SHAPE.fullmatch(code):
        return False
    remaining = expires_at - time.time()
    if remaining <= 0:
        return False
    record = {
        "kind": kind,
        "payload": _bound_payload(kind, payload),
        "expires_at": expires_at,
    }
    restored = bool(
        cache.add(
            f"{_RECORD_PREFIX}{_digest(code)}",
            record,
            timeout=math.ceil(remaining),
        )
    )
    if restored:
        logger.info("handoff_code_restored", kind=kind)
    return restored
