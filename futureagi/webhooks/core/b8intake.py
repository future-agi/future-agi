"""Validation of a B8 run notice (``POST .../run-events/``), step by step as ``conformance/b8/fixtures.json`` pins
it: parse, protocol, identity, context, schema, semantic. Framework-free, standard library plus ``jsonschema``.

:func:`validate_notice` takes the raw body bytes and returns ``(notice, None)`` for an acceptable notice or
``(None, IntakeError)`` with the status, code and field the contract names. Nothing in an error carries a value from
the notice: the messages are fixed text, so a caller can log and return them as they are.

:func:`store_refusal` is not the contract: it refuses an acceptable notice the outbox cannot hold, and runs after
:func:`validate_notice`, so the contract's answers stay as the fixtures pin them.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import ValidationError, best_match

from .ids import parse_iso_ms
from .payloads import canonical

CONTEXT_MAX_BYTES = 1024
_SCHEMA = (
    Path(__file__).parent / "conformance" / "schemas" / "b8" / "notice.v1.schema.json"
)
_PROTOCOL = re.compile(r"omega-deploy-run-event/v([1-9][0-9]*)")
_EVENTS = ("run.completed", "run.failed")
_TOP_IDENTITY = ("deployment", "organization_id", "workspace_id", "project_id", "relay")
_RUN_IDENTITY = ("deployment_id", "organization_id", "workspace_id", "project_id")


@dataclass(frozen=True)
class IntakeError:
    status: int
    code: str
    field: str | None = None

    @property
    def message(self) -> str:
        return _MESSAGES.get(self.code, "The notice was refused.")

    def as_expected(self) -> dict:
        out: dict[str, Any] = {"status": self.status, "code": self.code}
        if self.field is not None:
            out["field"] = self.field
        return out


_MESSAGES = {
    "invalid_field": "A field of the notice is missing or not valid.",
    "identity_not_allowed": "The notice names an identity; identity comes from the deployment.",
    "event_status_mismatch": "The event does not match the run status.",
    "protocol_unsupported": "This notice protocol or event is not supported.",
}


def _bad(field: str) -> IntakeError:
    return IntakeError(400, "invalid_field", field)


def _pattern_to_end(validator, patrn, instance, schema):
    """``pattern`` as JavaScript reads it: a trailing ``$`` is the end of the text, not before a final newline."""
    if not validator.is_type(instance, "string"):
        return
    if patrn.endswith("$") and not patrn.endswith("\\$"):
        patrn = patrn[:-1] + r"\Z"
    if not re.search(patrn, instance):
        yield ValidationError(f"does not match {patrn!r}")


_Validator = validators.extend(Draft202012Validator, {"pattern": _pattern_to_end})


@lru_cache(maxsize=1)
def _validator():
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    return _Validator(schema)


def _no_constant(name: str):
    raise ValueError(name)


def _parse(raw: bytes) -> dict | None:
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def _well_formed(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _context_broken(ctx: dict) -> bool:
    for key, value in ctx.items():
        if not _well_formed(key):
            return True
        if isinstance(value, str) and not _well_formed(value):
            return True
        if (
            isinstance(value, float)
            and not isinstance(value, bool)
            and not math.isfinite(value)
        ):
            return True
    return False


def _schema_error(doc: dict) -> IntakeError | None:
    err = best_match(_validator().iter_errors(doc))
    if err is None:
        return None
    path = [str(p) for p in err.absolute_path]
    if err.validator == "required" and isinstance(err.instance, dict):
        missing = [k for k in err.validator_value if k not in err.instance]
        if missing:
            path.append(missing[0])
    return _bad(".".join(path))


def _ms(value: str) -> int | None:
    try:
        return parse_iso_ms(value)
    except ValueError:
        return None


def _semantic_error(doc: dict) -> IntakeError | None:
    run = doc["run"]
    status = run["status"]
    if (doc["event"] == "run.completed") != (status == "succeeded"):
        return IntakeError(400, "event_status_mismatch", "event")
    if (status == "succeeded") != (run["error"] is None):
        return _bad("run.error")

    created, started, ended = run["created_at"], run["started_at"], run["ended_at"]
    created_ms, ended_ms = _ms(created), _ms(ended)
    started_ms = None if started is None else _ms(started)
    if created_ms is None:
        return _bad("run.created_at")
    if ended_ms is None:
        return _bad("run.ended_at")
    if started is not None:
        if started_ms is None:
            return _bad("run.started_at")
        if created_ms > started_ms:
            return _bad("run.started_at")
        if started_ms > ended_ms:
            return _bad("run.ended_at")
    if created_ms > ended_ms:
        return _bad("run.ended_at")

    webhook = run["webhook"]
    if isinstance(webhook, str) and not webhook.startswith("whep_"):
        try:
            parts = urlsplit(webhook)
            usable = (
                parts.scheme == "https"
                and bool(parts.hostname)
                and "@" not in parts.netloc
                and not parts.fragment
            )
        except ValueError:
            usable = False
        if not usable:
            return _bad("run.webhook")

    ctx = run["webhook_context"]
    if ctx is not None and len(canonical(ctx)) > CONTEXT_MAX_BYTES:
        return _bad("run.webhook_context")
    return None


def store_refusal(doc: dict) -> IntakeError | None:
    """400 for a notice :func:`validate_notice` accepted that the outbox cannot store.

    ``run.ended_at`` before 1970 has no event id: the id is a ULID of that time, which starts at the epoch. A NUL
    (U+0000) in ``run.webhook_context`` cannot go into Postgres ``jsonb``; the context's keys are refused by the
    schema already, and every other string the event stores is held to a pattern without one."""
    run = doc["run"]
    if parse_iso_ms(run["ended_at"]) < 0:
        return _bad("run.ended_at")
    ctx = run["webhook_context"]
    if ctx is not None and any(
        "\x00" in key or (isinstance(value, str) and "\x00" in value)
        for key, value in ctx.items()
    ):
        return _bad("run.webhook_context")
    return None


def validate_notice(raw: bytes) -> tuple[dict | None, IntakeError | None]:
    doc = _parse(raw)
    if doc is None:
        return None, _bad("")

    protocol, event = doc.get("protocol"), doc.get("event")
    major = _PROTOCOL.fullmatch(protocol) if isinstance(protocol, str) else None
    unknown_event = isinstance(event, str) and event not in _EVENTS
    if (major and major.group(1) != "1") or unknown_event:
        return None, IntakeError(503, "protocol_unsupported")

    for key in _TOP_IDENTITY:
        if key in doc:
            return None, IntakeError(400, "identity_not_allowed", key)
    run = doc.get("run")
    if isinstance(run, dict):
        for key in _RUN_IDENTITY:
            if key in run:
                return None, IntakeError(400, "identity_not_allowed", f"run.{key}")
        ctx = run.get("webhook_context")
        if isinstance(ctx, dict) and _context_broken(ctx):
            return None, _bad("run.webhook_context")

    error = _schema_error(doc) or _semantic_error(doc)
    if error is not None:
        return None, error
    return doc, None
