"""Console-run signer for ``POST /agentcc/console-run/sign/``.

The agent service calls this route for each delegated model call in a Console
run, authenticated exclusively by an Ed25519 client assertion in the
``X-Omega-EE-Assertion`` header and presenting the person's run authorization.
The signer returns a gateway grant (``fe1c``) and per-call request envelope
(``fe1``) bound to the SHA-256 digest of the gateway request body, without
receiving prompts or exposing the gateway admin token.

Validation order: feature switch, body size, client assertion (algorithm pinned
before parsing, signature verified before spending the one-time jti), body
shape, run authorization (registry row, deployment match, not revoked, not
expired), live workspace membership, route/method check, model allowlist,
grant re-derivation or mint, and envelope signing. Every refusal is typed and
audit-logged without tokens, assertions, or request content.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import re
import time
from typing import TypedDict

import structlog
from cryptography.exceptions import InvalidSignature
from django.db import DatabaseError, transaction
from django.http import HttpRequest
from rest_framework.request import Request

try:
    from accounts.models.service_grant import ServiceGrant
except ImportError:
    from agentcc._compat.external import ServiceGrant
try:
    from accounts.services.envelope_keys import current_kid, pair_keys
except ImportError:
    from agentcc._compat.external import current_kid, pair_keys
try:
    from accounts.services.envelope_principals import live_person
except ImportError:
    from agentcc._compat.external import live_person
try:
    from accounts.services.envelope_store import DurableNonceStore
except ImportError:
    from agentcc._compat.external import DurableNonceStore
try:
    from accounts.services.service_grants import issue_person_grant
except ImportError:
    from agentcc._compat.external import issue_person_grant
from agentcc._compat.external import DelegationUnavailable
from agentcc.services.console_run_signer_keys import active_key
from agentcc.services.delegated_availability import console_run_enabled
from tfc.service_envelope import (
    EnvelopeRejected,
    derive_grant,
    sign_request,
    verify_grant,
)

audit = structlog.get_logger("agentcc.console_run.audit")

ASSERTION_HEADER = "X-Omega-EE-Assertion"
AUDIENCE = "fa-console-run-signer"
SIGN_ROUTE = "/agentcc/console-run/sign/"
CHAT_ROUTE = "/-/delegated/v1/chat/completions"
ASSERTION_TYP = "omega-ee-assertion+jwt"
ASSERTION_HEADER_KEYS = frozenset({"alg", "kid", "typ"})
ASSERTION_CLAIMS = frozenset(
    {"iss", "aud", "htu", "htm", "iat", "exp", "jti", "bodyhash"}
)
BODY_KEYS = frozenset({"run_authorization", "route", "method", "body_sha256", "model"})
MAX_BODY_BYTES = 8192
MAX_ASSERTION_LENGTH = 4096
ASSERTION_LIFE = 60
IAT_AHEAD = 30
GRANT_TTL = 3600
GRANT_REUSE_MARGIN = 120
ENVELOPE_LIFE = 60
_JTI = re.compile(r"[A-Za-z0-9_-]{22}")
# Shared durable nonce table keyed by (aud, id) with one audience; prefix
# separates assertion jtis from 32-hex gateway envelope ids.
NONCE_AUDIENCE = "fa-eval"
NONCE_PREFIX = "ccr:"
_HEX64 = re.compile(r"[0-9a-f]{64}")


class ConsoleRunSignResult(TypedDict):
    grant: str
    grant_exp: int
    envelope: str
    envelope_exp: int


class SignRefused(Exception):
    """A typed refusal: HTTP status and code; the message is fixed per code."""

    MESSAGES = {
        "assertion_rejected": "The agent service's assertion was not accepted.",
        "authorization_rejected": "The run authorization was not accepted.",
        "authorization_expired": "The run authorization has expired. Start a new chat.",
        "authorization_revoked": "The run authorization was revoked. Start a new chat.",
        "member_removed": "The person is no longer a member of this workspace.",
        "console_run_disabled": "Console model calls are off on this deployment.",
        "model_not_in_cap": "The model is not one this run may call.",
        "route_rejected": "Only the delegated chat route can be signed.",
        "sign_request_invalid": "The sign request is not valid.",
        "signer_unavailable": "The signer is temporarily unavailable. Please retry.",
    }

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = self.MESSAGES[code]


def _unb64(segment: object) -> bytes:
    if not isinstance(segment, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", segment):
        raise ValueError("not base64url")
    raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != segment:
        raise ValueError("not canonical base64url")
    return raw


def _canonical_jti(jti: object) -> bool:
    if not isinstance(jti, str) or not _JTI.fullmatch(jti):
        return False
    try:
        return len(_unb64(jti)) == 16
    except (ValueError, binascii.Error):
        return False


def _assertion_deployment(
    assertion: object, raw_body: bytes, now: int
) -> tuple[str, str]:
    """Return (deployment_id, kid) for a valid Ed25519 client assertion, or raise SignRefused."""
    rejected = SignRefused(401, "assertion_rejected")
    if not isinstance(assertion, str) or len(assertion) > MAX_ASSERTION_LENGTH:
        raise rejected
    parts = assertion.split(".")
    if len(parts) != 3:
        raise rejected
    try:
        header = json.loads(_unb64(parts[0]))
    except (ValueError, binascii.Error, RecursionError):
        raise rejected from None
    # Pin algorithm before reading claims or touching the nonce store.
    if not isinstance(header, dict) or header.get("alg") != "EdDSA":
        raise rejected
    if set(header) != ASSERTION_HEADER_KEYS or header.get("typ") != ASSERTION_TYP:
        raise rejected
    kid = header.get("kid")
    registered = active_key(kid)
    if registered is None or not isinstance(kid, str):
        raise rejected
    public_key, deployment = registered
    try:
        signature = _unb64(parts[2])
        public_key.verify(signature, f"{parts[0]}.{parts[1]}".encode("ascii"))
        claims = json.loads(_unb64(parts[1]))
    except (ValueError, binascii.Error, InvalidSignature, RecursionError):
        raise rejected from None
    if not isinstance(claims, dict) or set(claims) != ASSERTION_CLAIMS:
        raise rejected
    iat, exp = claims["iat"], claims["exp"]
    if not all(type(v) is int for v in (iat, exp)) or not all(
        isinstance(claims[k], str) for k in ("iss", "aud", "htu", "htm", "jti")
    ):
        raise rejected
    if (
        claims["iss"] != deployment
        or claims["aud"] != AUDIENCE
        or claims["htu"] != SIGN_ROUTE
        or claims["htm"] != "POST"
        or not 0 < exp - iat <= ASSERTION_LIFE
        or iat > now + IAT_AHEAD
        or exp <= now
        or not _canonical_jti(claims["jti"])
        or not isinstance(claims["bodyhash"], str)
        or not hmac.compare_digest(
            claims["bodyhash"], hashlib.sha256(raw_body).hexdigest()
        )
    ):
        raise rejected
    try:
        fresh = DurableNonceStore().consume(
            NONCE_AUDIENCE, NONCE_PREFIX + claims["jti"], iat, exp, now
        )
    except DatabaseError:
        raise SignRefused(503, "signer_unavailable") from None
    if not fresh:
        raise rejected
    return deployment, kid


def _sign_body(raw_body: bytes) -> dict[str, str]:
    invalid = SignRefused(400, "sign_request_invalid")
    try:
        body = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise invalid from None
    if not isinstance(body, dict) or set(body) != BODY_KEYS:
        raise invalid
    if not all(isinstance(body[k], str) for k in BODY_KEYS):
        raise invalid
    if not _HEX64.fullmatch(body["body_sha256"]) or not body["model"]:
        raise invalid
    return {k: str(body[k]) for k in BODY_KEYS}


def _authorization_id(token: str) -> str | None:
    try:
        version, raw, _ = token.split(".")
        lines = _unb64(raw).decode("utf-8").split("\n")
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return lines[9] if version == "fe1r" and len(lines) == 21 else None


def _run_authorization(token: str, deployment: str, now: int) -> dict[str, str]:
    rejected = SignRefused(401, "authorization_rejected")
    manager = getattr(ServiceGrant, "objects", None)
    if manager is None:
        raise SignRefused(503, "signer_unavailable")
    jti = _authorization_id(token)
    row = manager.filter(pk=jti, kind="console-run-auth").first() if jti else None
    if row is None:
        raise rejected
    # Verify authenticity before revocation/expiry so tampered tokens cannot probe state.
    try:
        auth_keys = pair_keys("fa", AUDIENCE)
    except (EnvelopeRejected, DelegationUnavailable):
        raise SignRefused(503, "signer_unavailable") from None
    try:
        claims = verify_grant(
            token,
            keys=auth_keys,
            audience=AUDIENCE,
            row={**row.registry_row(), "revoked_at": None},
            now=int(row.iat),
        )
    except EnvelopeRejected:
        raise rejected from None
    if claims["ee"] != deployment:
        raise rejected
    if row.revoked_at is not None:
        raise SignRefused(403, "authorization_revoked")
    if now > int(claims["exp"]):
        raise SignRefused(403, "authorization_expired")
    return {str(k): str(v) for k, v in claims.items()}


def _grant(claims: dict[str, str], now: int) -> tuple[str, int]:
    """Re-derive the run's active console-run grant or mint a new one within remaining life."""
    manager = getattr(ServiceGrant, "objects", None)
    if manager is None:
        raise SignRefused(503, "signer_unavailable")
    try:
        keys = pair_keys("fa", "fa-eval-grant")
    except (EnvelopeRejected, DelegationUnavailable):
        raise SignRefused(503, "signer_unavailable") from None
    deadline = int(claims["exp"])
    with transaction.atomic():
        authorization = (
            manager.select_for_update()
            .filter(pk=claims["id"], kind="console-run-auth")
            .first()
        )
        if authorization is None or authorization.revoked_at is not None:
            raise SignRefused(403, "authorization_revoked")
        current = (
            manager.filter(
                kind="console-run",
                sub=claims["sub"],
                org=claims["org"],
                user=claims["user"],
                model_ids=claims["models"],
                revoked_at__isnull=True,
                exp__gt=now + GRANT_REUSE_MARGIN,
                exp__lte=deadline,
            )
            .order_by("-exp")
            .first()
        )
        if current is not None:
            return derive_grant(current.registry_row(), keys=keys), int(current.exp)
        ttl = min(GRANT_TTL, deadline - now)
        if ttl <= 0:
            raise SignRefused(403, "authorization_expired")
        try:
            token, _, row = issue_person_grant(
                kind="console-run",
                org=claims["org"],
                user=claims["user"],
                workspace=None if claims["workspace"] == "-" else claims["workspace"],
                sub=claims["sub"],
                ttl=ttl,
                models=claims["models"].split(","),
                now=now,
            )
        except DelegationUnavailable:
            raise SignRefused(503, "signer_unavailable") from None
    return str(token), int(getattr(row, "exp", now + ttl))


def sign_console_run(
    request: HttpRequest | Request, now: int | None = None
) -> ConsoleRunSignResult:
    """Return signed grant and envelope fields for one gateway call, or raise SignRefused."""
    now_ts = int(time.time() if now is None else now)
    decision: dict[str, str] = {"code": "signed"}
    try:
        return _sign(request, now_ts, decision)
    except DatabaseError:
        decision["code"] = "signer_unavailable"
        audit.info("console_run_sign", **decision)
        raise SignRefused(503, "signer_unavailable") from None


def _sign(
    request: HttpRequest | Request, now: int, decision: dict[str, str]
) -> ConsoleRunSignResult:
    try:
        if not console_run_enabled():
            raise SignRefused(403, "console_run_disabled")
        raw_len = getattr(request, "META", {}).get("CONTENT_LENGTH")
        if isinstance(raw_len, (int, str)) and raw_len != "":
            with contextlib.suppress(TypeError, ValueError):
                if int(raw_len) > MAX_BODY_BYTES:
                    raise SignRefused(400, "sign_request_invalid")
        raw_body = request.body
        if len(raw_body) > MAX_BODY_BYTES:
            raise SignRefused(400, "sign_request_invalid")
        deployment, kid = _assertion_deployment(
            request.headers.get(ASSERTION_HEADER), raw_body, now
        )
        decision.update(kid=kid, deployment=deployment)
        body = _sign_body(raw_body)
        decision["body_sha256"] = body["body_sha256"]
        claims = _run_authorization(body["run_authorization"], deployment, now)
        decision.update(run=claims["sub"], org_id=claims["org"], user_id=claims["user"])
        try:
            live_person(claims["org"], claims["user"], claims["workspace"])
        except EnvelopeRejected:
            raise SignRefused(403, "member_removed") from None
        if body["route"] != CHAT_ROUTE or body["method"] != "POST":
            raise SignRefused(403, "route_rejected")
        if body["model"] not in claims["models"].split(","):
            raise SignRefused(403, "model_not_in_cap")
        grant, grant_exp = _grant(claims, now)
        try:
            kid_now = current_kid()
            gateway_keys = pair_keys("fa", "gw-delegated")
        except (EnvelopeRejected, DelegationUnavailable):
            raise SignRefused(503, "signer_unavailable") from None
        grant_id = _grant_id(grant)
        envelope = sign_request(
            keys=gateway_keys,
            kid=kid_now,
            issuer="fa",
            audience="gw-delegated",
            method="POST",
            route=CHAT_ROUTE,
            body=None,
            body_sha256=body["body_sha256"],
            org=claims["org"],
            workspace=claims["workspace"],
            user=claims["user"],
            via="grant:" + grant_id,
            scope="console-run",
            grant=grant,
            now=now,
        )
    except SignRefused as refusal:
        decision["code"] = refusal.code
        audit.info("console_run_sign", **decision)
        raise
    audit.info("console_run_sign", **decision)
    return {
        "grant": grant,
        "grant_exp": int(grant_exp),
        "envelope": envelope,
        "envelope_exp": now + ENVELOPE_LIFE,
    }


def _grant_id(grant: str) -> str:
    _, raw, _ = grant.split(".")
    return _unb64(raw).decode("utf-8").split("\n")[9]
