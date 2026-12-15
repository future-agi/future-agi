"""Refusal envelope: FA declining on purpose, never counted as an error.

A refusal is FA saying no on purpose (a policy, setup, trust, limit, auth or
input check). A failure is something that broke. A refusal response keeps the
HTTP status and every legacy top-level field the route already returned
(``status``, ``type``, ``code``, ``detail``, ``message``, ``result``) and adds
``error: {type: "refusal", kind, code, cause, next, docs?, retryable?}``.

Only FA's own code marks a refusal: build one with :func:`refusal_response`
or raise :class:`RefusalError`. Provider, tool or model text that says
"refused" is never promoted to a refusal. The code table lives in
``docs/reference/refusal-codes.md``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from rest_framework.exceptions import APIException
from rest_framework.response import Response

try:
    from tfc.logging.credential_scrub import scrub_text
except ImportError:
    from agentcc._compat.credential_scrub import scrub_text
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.redaction import redact_url_credentials

REFUSAL_TYPE = "refusal"
PUBLIC_DOCS_PREFIX = "docs/public-docs/"
REFUSAL_KINDS = frozenset({"policy", "setup", "trust", "limit", "auth", "input"})
# SCREAMING_SNAKE with an area prefix: at least two segments, e.g. KEYS_NAME_TAKEN.
_CODE_PATTERN = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
# A home directory, shown as "~" so no user name or absolute path leaks.
# The lookbehind keeps /var/root and /srv/home/x intact; file:// still matches.
_HOME_PATH = re.compile(
    r"(?<![\w.~-])(?:/home/[^/\s'\"`]+|/Users/[^/\s'\"`]+|/root(?![\w.-]))"
    r"|\b[A-Za-z]:\\Users\\[^\\\s'\"`]+"
)
# docs: a repo-relative page under the public docs tree, optional #anchor.
_DOCS_PATTERN = re.compile(
    r"docs/public-docs/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*(?:#[A-Za-z0-9_-]+)?"
)


def scrub_refusal_text(text: str) -> str:
    """Mask secret-shaped values, URL credentials and home paths in prose."""
    text = scrub_text(text)
    text = redact_url_credentials(text)
    return _HOME_PATH.sub("~", text)


def refusal_envelope(
    *,
    kind: str,
    code: str,
    cause: str,
    next: str,  # noqa: A002 - the envelope field is named "next"
    docs: str | None = None,
    retryable: bool | None = None,
) -> dict[str, Any]:
    """Return the ``error`` object of a refusal body."""
    if kind not in REFUSAL_KINDS:
        raise ValueError(f"Unknown refusal kind {kind!r}.")
    if not isinstance(code, str) or not _CODE_PATTERN.fullmatch(code):
        raise ValueError(f"Refusal code {code!r} is not SCREAMING_SNAKE with a prefix.")
    for name, value in (("cause", cause), ("next", next)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Refusal {name} must be a non-empty sentence.")
    envelope: dict[str, Any] = {
        "type": REFUSAL_TYPE,
        "kind": kind,
        "code": code,
        "cause": scrub_refusal_text(cause.strip()),
        "next": scrub_refusal_text(next.strip()),
    }
    if docs:
        # Public text only: a repo-relative page under the public docs tree.
        if (
            not isinstance(docs, str)
            or not _DOCS_PATTERN.fullmatch(docs)
            or any(part in {".", ".."} for part in docs.split("#")[0].split("/"))
        ):
            raise ValueError(
                f"Refusal docs {docs!r} is not under {PUBLIC_DOCS_PREFIX}."
            )
        envelope["docs"] = docs
    if retryable is not None:
        if not isinstance(retryable, bool):
            raise ValueError("Refusal retryable must be True, False or None.")
        envelope["retryable"] = retryable
    return envelope


def refusal_body(
    *,
    kind: str,
    code: str,
    cause: str,
    next: str,  # noqa: A002
    status: int,
    docs: str | None = None,
    retryable: bool | None = None,
    legacy: Mapping[str, Any] | None = None,
    legacy_code: str | None = None,
    **legacy_fields: Any,
) -> dict[str, Any]:
    """Build a refusal body that keeps the route's legacy fields.

    ``legacy`` is the exact body the route returned before; ``legacy_fields``
    are merged on top of it. Without ``legacy`` the standard API error envelope
    (status, type, code, detail, message, result) is built from the scrubbed
    cause, with ``legacy_code`` as its top-level ``code`` when given, and
    ``legacy_fields`` merged on top. Only ``error`` is replaced, by the
    refusal object.
    """
    envelope = refusal_envelope(
        kind=kind,
        code=code,
        cause=cause,
        next=next,
        docs=docs,
        retryable=retryable,
    )
    if legacy is None:
        body = build_error_envelope(
            envelope["cause"], status_code=status, code=legacy_code
        )
    else:
        body = dict(legacy)
        body.setdefault("status", False)
    body.update(legacy_fields)
    body["error"] = envelope
    return body


def refusal_response(
    *,
    kind: str,
    code: str,
    cause: str,
    next: str,  # noqa: A002
    status: int,
    docs: str | None = None,
    retryable: bool | None = None,
    legacy: Mapping[str, Any] | None = None,
    legacy_code: str | None = None,
    headers: Mapping[str, str] | None = None,
    **legacy_fields: Any,
) -> Response:
    """Return a DRF response with the refusal envelope and the legacy fields."""
    body = refusal_body(
        kind=kind,
        code=code,
        cause=cause,
        next=next,
        status=status,
        docs=docs,
        retryable=retryable,
        legacy=legacy,
        legacy_code=legacy_code,
        **legacy_fields,
    )
    return Response(body, status=status, headers=dict(headers) if headers else None)


def is_refusal_body(body: Any) -> bool:
    """True when the body carries a refusal object (reads the type, never prose).

    It reads the shape only: callers must not relay an upstream body verbatim,
    or that body could claim to be a refusal.
    """
    if not isinstance(body, Mapping):
        return False
    error = body.get("error")
    return isinstance(error, Mapping) and error.get("type") == REFUSAL_TYPE


class RefusalError(APIException):
    """Raise from a view; the DRF exception handler returns the refusal body."""

    status_code = 409
    default_code = "refused"

    def __init__(
        self,
        *,
        kind: str,
        code: str,
        cause: str,
        next: str,  # noqa: A002
        status: int | None = None,
        docs: str | None = None,
        retryable: bool | None = None,
        legacy: Mapping[str, Any] | None = None,
        legacy_code: str | None = None,
        headers: Mapping[str, str] | None = None,
        **legacy_fields: Any,
    ):
        # Validate now so a malformed refusal fails where it is raised.
        self.envelope = refusal_envelope(
            kind=kind,
            code=code,
            cause=cause,
            next=next,
            docs=docs,
            retryable=retryable,
        )
        if status is not None:
            self.status_code = status
        self.legacy = legacy
        self.legacy_code = legacy_code
        self.headers = dict(headers or {})
        self.legacy_fields = legacy_fields
        super().__init__(detail=self.envelope["cause"], code=code)

    def __reduce__(self):
        return (_rebuild_refusal_error, (self._state(),))

    def _state(self) -> dict[str, Any]:
        envelope = self.envelope
        return {
            "kind": envelope["kind"],
            "code": envelope["code"],
            "cause": envelope["cause"],
            "next": envelope["next"],
            "status": self.status_code,
            "docs": envelope.get("docs"),
            "retryable": envelope.get("retryable"),
            "legacy": self.legacy,
            "legacy_code": self.legacy_code,
            "headers": self.headers,
            "legacy_fields": self.legacy_fields,
        }

    @property
    def refusal(self) -> dict[str, Any]:
        return dict(self.envelope)

    def response(self, headers: Mapping[str, str] | None = None) -> Response:
        envelope = self.envelope
        return refusal_response(
            kind=envelope["kind"],
            code=envelope["code"],
            cause=envelope["cause"],
            next=envelope["next"],
            status=self.status_code,
            docs=envelope.get("docs"),
            retryable=envelope.get("retryable"),
            legacy=self.legacy,
            legacy_code=self.legacy_code,
            headers={**self.headers, **dict(headers or {})} or None,
            **self.legacy_fields,
        )


def _rebuild_refusal_error(state: dict[str, Any]) -> RefusalError:
    state = dict(state)
    legacy_fields = state.pop("legacy_fields") or {}
    return RefusalError(**state, **legacy_fields)


def is_refusal(exc: BaseException) -> bool:
    """True only for a RefusalError raised by FA code, never by message text."""
    return isinstance(exc, RefusalError)
