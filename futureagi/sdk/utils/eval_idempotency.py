"""Idempotency-Key support for ``POST /sdk/api/v1/new-eval/``.

A retried eval POST that carries the same ``Idempotency-Key`` must never run or
bill twice. The key is claimed in the default cache (Redis in deployments)
before any metering row or eval run, scoped to organization + workspace +
route + sha256(key), for ``IDEMPOTENCY_TTL_SECONDS``. The raw key is never
stored.

The cache record holds only what a replay needs:

* ``state``: ``in_progress`` or ``done``
* ``body_hash``: sha256 of the canonical JSON of the validated request body
* ``owner`` and ``started_at`` (in_progress only): the claiming request's
  random token and its claim time. An in_progress claim older than
  ``IDEMPOTENCY_LEASE_SECONDS`` is reported as stale (409
  ``idempotency_stale``: use a new key), but it is still kept for the full TTL,
  so the old key never runs again.
* ``eval_ids``: the Evaluation row ids the request created, in order
* ``value_types`` (sync only): the Python type name of each eval output, so the
  output can be restored from ``Evaluation.value`` (a text column). Only the
  type name is stored, never the value.
* ``refused_indices`` (sync only, when present): positions in the response list
  that were refused as too large to grade (not sent, not charged, no Evaluation
  row), plus ``eval_template_id`` when every item was refused so replay can
  rebuild those entries without storing template names or exception text.
* ``http_status`` (done only)
* ``error`` (done after a failure that already created rows): a denial's
  policy metadata, or only the error code for other failures.

A replay re-reads the Evaluation rows in the caller's organization and
workspace (the scope ``GET new-eval/?eval_id=`` reads) and rebuilds the
original response. Eval inputs and outputs are never written to the cache.

A request that fails before any run is billed or any row is created
(validation, metering refusal, engine failure) deletes its claim so a corrected
retry can proceed. After that point the outcome is stored as ``done`` and
replayed; nothing runs twice. That delete is the only one, and it goes through
``compare_and_delete_claim``: one atomic step (a Lua script on django_redis, a
process-local lock elsewhere) that deletes only the caller's own in_progress
record and only within its release window. Past that window a failure is
stored as a terminal ``done`` record instead.

Clocks: ``started_at`` and every "now" come from the app clock (never Redis
TIME). A release is allowed only while now - started_at <=
IDEMPOTENCY_LEASE_SECONDS - IDEMPOTENCY_RELEASE_MARGIN_SECONDS; replays call
a claim stale only when now - started_at > IDEMPOTENCY_LEASE_SECONDS. The
margin keeps the two apart: a claim a replay may already have reported stale
can never be released, even with a few seconds of skew between app hosts.
Near the boundary a release fails closed (no delete; the claim goes stale).
"""

import ast
import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import structlog
from django.core.cache import cache, caches
from django.db.models import Q
from django.utils.connection import ConnectionProxy
from drf_yasg import openapi
from rest_framework.response import Response

logger = structlog.get_logger(__name__)

IDEMPOTENCY_HEADER = "Idempotency-Key"
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
# How long a claim may stay in_progress before a replay calls it stale. The
# longest sync path found is a 3-item batch (the serializer caps input lists
# at 3) of engine runs behind a 600 s ingress read timeout
# (deploy/helm/futureagi/examples/ingress.yaml); granian sets no request
# timeout. Past the lease the claim is reported stale but still never re-runs.
IDEMPOTENCY_LEASE_SECONDS = 15 * 60
# One clock (the app's) for started_at and now, with a safety margin: a claim
# may be released (deleted) only while now - started_at <= LEASE - MARGIN,
# while replays call it stale only past LEASE. Between the two, a release fails
# closed (nothing deleted; the claim goes stale and never re-runs).
IDEMPOTENCY_RELEASE_MARGIN_SECONDS = 5
IDEMPOTENCY_RELEASE_WINDOW_SECONDS = (
    IDEMPOTENCY_LEASE_SECONDS - IDEMPOTENCY_RELEASE_MARGIN_SECONDS
)
NEW_EVAL_ROUTE = "new-eval"
NO_WORKSPACE = "none"

STATE_IN_PROGRESS = "in_progress"
STATE_DONE = "done"

CODE_IN_PROGRESS = "idempotency_in_progress"
CODE_STALE = "idempotency_stale"
CODE_KEY_REUSED = "idempotency_key_reused"
CODE_UNAVAILABLE = "idempotency_unavailable"
CODE_REPLAY_UNAVAILABLE = "idempotency_replay_unavailable"
CODE_ORIGINAL_FAILED = "idempotency_original_failed"

IDEMPOTENCY_KEY_MAX_LENGTH = 255
CODE_KEY_INVALID = "idempotency_key_invalid"

# A batch stopped by an item that could not be evaluated carries
# completed_results like a policy denial, but its message is the evaluator's
# own text, which could echo inputs. The view marks such a response so only
# its code and failed_index are stored.
_BATCH_ERROR_ATTR = "_idempotency_batch_error"


def mark_batch_error(response):
    setattr(response, _BATCH_ERROR_ATTR, True)
    return response


# Atomic compare-and-delete of a claim on Redis. KEYS[1] is the full key as
# Django stores it (prefix and version included). ARGV: owner token, the
# claim's started_at, now, and the release window (LEASE - MARGIN). started_at
# and now both come from the app clock, never Redis TIME.
#
# SERIALIZER ASSUMPTION: django_redis pickles the record (DefaultClient, no
# compressor in settings), and pickle writes the 32-hex owner token verbatim,
# so a plain (non-pattern) find of it in the stored bytes identifies this
# claim's own in_progress record: done records carry no owner, and another
# request's claim has a different token. An owner match means the stored
# started_at is this claim's, so the window is checked from ARGV in the same
# atomic step. A compressing serializer (e.g. OPTIONS COMPRESSOR zlib) makes
# the find fail, which fails closed: no delete, the claim goes stale, and the
# key is never re-run.
#
# sdk/tests/test_eval_idempotency.py holds a Python mirror of these steps, a
# text check that both implement the same ones, and a byte-for-byte pinned
# copy of this script. Change the script, the pinned copy and the mirror
# together.
COMPARE_AND_DELETE_LUA = """
local value = redis.call('GET', KEYS[1])
if not value then
  return 0
end
if not string.find(value, ARGV[1], 1, true) then
  return 0
end
if tonumber(ARGV[3]) - tonumber(ARGV[2]) > tonumber(ARGV[4]) then
  return 0
end
return redis.call('DEL', KEYS[1])
"""

# Non-Redis backends (LocMem in tests, local dev): the same check and delete
# under one process-local lock.
_COMPARE_AND_DELETE_LOCK = threading.Lock()

# Optional on new-eval: without it the route behaves as before. The key is
# opaque (any client-chosen string, not only a UUID).
IDEMPOTENCY_HEADER_PARAMETER = openapi.Parameter(
    IDEMPOTENCY_HEADER,
    openapi.IN_HEADER,
    type=openapi.TYPE_STRING,
    required=False,
    description=(
        "Optional opaque key: 1 to 255 printable ASCII characters (0x20-0x7E; "
        "spaces allowed inside, leading and trailing spaces ignored), for "
        'example a UUID or "order-42/retry". Keys are case-sensitive. An '
        "empty or whitespace-only value is treated as no key. A retry with "
        "the same key and body within 24 hours returns the original result "
        "without running or billing again. Any other value is a 400 "
        "idempotency_key_invalid."
    ),
)


class InvalidIdempotencyKey(Exception):
    def __init__(self, code, message, status):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class IdempotencyUnavailable(Exception):
    """The claim store could not be read or written."""


def idempotency_key_digest(key):
    """sha256 hex of the key: the raw key never reaches the cache."""
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def read_idempotency_key(request):
    """Return the sha256 digest of the request's Idempotency-Key, or None.

    An absent, empty or whitespace-only header is no key (the route behaves
    exactly as before and the cache is never touched). Otherwise the key,
    with leading and trailing spaces/tabs ignored, must be 1-255 printable
    ASCII characters (0x20-0x7E), or it is a 400 ``idempotency_key_invalid``.
    """
    raw = request.headers.get(IDEMPOTENCY_HEADER)
    if raw is None:
        return None
    key = raw.strip(" \t")
    if not key.strip():
        return None
    if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise InvalidIdempotencyKey(
            CODE_KEY_INVALID,
            f"{IDEMPOTENCY_HEADER} must be at most "
            f"{IDEMPOTENCY_KEY_MAX_LENGTH} characters.",
            400,
        )
    if any(not (0x20 <= ord(char) <= 0x7E) for char in key):
        raise InvalidIdempotencyKey(
            CODE_KEY_INVALID,
            f"{IDEMPOTENCY_HEADER} must contain only printable ASCII characters.",
            400,
        )
    return idempotency_key_digest(key)


def request_body_hash(validated_data, workspace_id):
    """sha256 of the canonical (sorted-key) JSON of the validated body and the
    caller's workspace, so the same key and body in another workspace never
    match even if the cache keys were ever to collide."""
    canonical = json.dumps(
        {"body": validated_data, "workspace": workspace_id or NO_WORKSPACE},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def expected_item_count(inputs):
    """How many Evaluation rows the request creates when it completes."""
    if inputs and isinstance(list(inputs.values())[0], list):
        return len(list(inputs.values())[0])
    return 1


def workspace_scope_id(workspace):
    return str(workspace.id) if workspace is not None else NO_WORKSPACE


def idempotency_cache_key(organization_id, workspace_id, route, key):
    workspace_id = workspace_id or NO_WORKSPACE
    return f"sdk:idempotency:{route}:{organization_id}:{workspace_id}:{key}"


def value_type_name(value):
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return "literal"


def restore_value(text, type_name):
    """Restore an eval output from ``Evaluation.value``, saved as ``str(value)``."""
    if text is None or type_name == "none":
        return None
    try:
        if type_name == "bool":
            return text == "True"
        if type_name == "int":
            return int(text)
        if type_name == "float":
            return float(text)
        if type_name == "literal":
            return ast.literal_eval(text)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return text
    return text


def _redis_cache_backend():
    """The django_redis backend behind ``cache``, or None for any other
    backend (or when ``cache`` has been replaced, as tests do)."""
    if not isinstance(cache, ConnectionProxy):
        return None
    try:
        from django_redis.cache import RedisCache
    except ImportError:
        return None
    backend = caches["default"]
    return backend if isinstance(backend, RedisCache) else None


def compare_and_delete_claim(cache_key, owner, started_at):
    """Delete the claim at ``cache_key`` only if, in one atomic step, it is
    still the in_progress record of ``owner`` and now - started_at <=
    IDEMPOTENCY_RELEASE_WINDOW_SECONDS (LEASE - MARGIN, app clock).

    Returns True when it deleted. Every claim delete goes through here.
    """
    now = time.time()
    backend = _redis_cache_backend()
    if backend is not None:
        from django_redis import get_redis_connection

        connection = get_redis_connection("default")
        deleted = connection.eval(
            COMPARE_AND_DELETE_LUA,
            1,
            backend.make_key(cache_key),
            owner,
            repr(float(started_at)),
            repr(float(now)),
            str(IDEMPOTENCY_RELEASE_WINDOW_SECONDS),
        )
        return bool(deleted)

    with _COMPARE_AND_DELETE_LOCK:
        current = cache.get(cache_key)
        if not isinstance(current, dict):
            return False
        if current.get("state") != STATE_IN_PROGRESS:
            return False
        if current.get("owner") != owner:
            return False
        stored_start = current.get("started_at")
        if not isinstance(stored_start, int | float) or isinstance(stored_start, bool):
            return False
        if now - stored_start > IDEMPOTENCY_RELEASE_WINDOW_SECONDS:
            return False
        cache.delete(cache_key)
        return True


@dataclass
class EvalIdempotencyClaim:
    organization_id: str
    key: str
    body_hash: str
    workspace_id: str = NO_WORKSPACE
    is_async: bool = False
    expected_items: int = 1
    route: str = NEW_EVAL_ROUTE
    eval_ids: list = field(default_factory=list)
    value_types: list = field(default_factory=list)
    eval_template_id: str | None = None
    charged: bool = False
    owner: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Looked up at call time (not bound to time.time at import) so every
    # clock read in this module goes through the same ``time`` reference.
    started_at: float = field(default_factory=lambda: time.time())

    @property
    def cache_key(self):
        return idempotency_cache_key(
            self.organization_id, self.workspace_id, self.route, self.key
        )

    def _in_progress_record(self):
        record: dict[str, Any] = {
            "state": STATE_IN_PROGRESS,
            "body_hash": self.body_hash,
            "owner": self.owner,
            "started_at": self.started_at,
        }
        if self.eval_ids and self.is_async:
            record["eval_ids"] = list(self.eval_ids)
        return record

    def acquire(self):
        """Claim the key atomically (SET NX).

        Returns None when this request now owns the key, else the stored
        record. Raises IdempotencyUnavailable when the store can't answer; the
        caller must then refuse rather than run.

        The claim is kept for the full TTL, not only the lease: if it expired
        at the lease, a retry with the old key could run (and bill) a second
        time. The lease only decides when a replay reports it stale.
        """
        record = self._in_progress_record()
        try:
            if cache.add(self.cache_key, record, timeout=IDEMPOTENCY_TTL_SECONDS):
                return None
            existing = cache.get(self.cache_key)
        except Exception as exc:
            raise IdempotencyUnavailable(str(type(exc).__name__)) from exc
        if not isinstance(existing, dict):
            # The claim vanished between add and get, or is unreadable. Never
            # run on a guess: the client retries later.
            raise IdempotencyUnavailable("claim record missing after add")
        return existing

    def record_charged(self):
        """Hook for a sync run that was logged as a success and billed.

        Its Evaluation row is created next; if that insert fails, the key must
        still not be freed, or a retry would bill again.
        """
        self.charged = True

    def record_created(self, evaluation):
        """Hook for each Evaluation row the request creates.

        Never raises: the row already exists, so failing the request here would
        be worse than a stale progress record.
        """
        try:
            value = getattr(evaluation, "value", None)
            self.eval_ids.append(str(evaluation.id))
            self.value_types.append(value_type_name(value))
            if self.is_async:
                # An in-flight async replay can return the eval ids once known.
                cache.set(
                    self.cache_key,
                    self._in_progress_record(),
                    timeout=IDEMPOTENCY_TTL_SECONDS,
                )
        except Exception:
            logger.exception(
                "sdk_eval_idempotency_progress_write_failed",
                organization_id=self.organization_id,
            )

    def finish(self, response):
        """Store the outcome, or free the key when nothing was created or billed.

        Once a run is billed or a row exists the claim is never deleted: a
        failed write leaves it in_progress, so a retry gets 409 rather than a
        second run. Past the release window (LEASE - MARGIN) the key is never
        freed either: a failure with nothing created is stored as a terminal
        done record (``idempotency_original_failed``), since a retry may
        already have been told the key will not run again.
        """
        status = getattr(response, "status_code", None)
        try:
            if status is not None and status < 400:
                self._store_done(status, response=response)
            elif not self.eval_ids and not self.charged:
                if self._past_release_window():
                    # A retry may already have been told idempotency_stale
                    # ("will not run again under this key"). Freeing the key
                    # now would let the next same-key request run and bill,
                    # so the failure becomes the key's terminal result.
                    self._store_done(
                        status or 500,
                        error={"kind": "error", "code": CODE_ORIGINAL_FAILED},
                    )
                else:
                    self._release()
            else:
                self._store_done(
                    status or 500, error=_error_record(response), response=response
                )
        except Exception:
            logger.exception(
                "sdk_eval_idempotency_finish_failed",
                organization_id=self.organization_id,
                http_status=status,
                created=len(self.eval_ids),
                charged=self.charged,
            )

    def _past_release_window(self):
        elapsed = time.time() - self.started_at
        return elapsed > IDEMPOTENCY_RELEASE_WINDOW_SECONDS

    def _release(self):
        """Free the key through the atomic compare-and-delete: only this
        request's own in_progress record, only within its release window. If
        the window closes between finish()'s check and the delete, nothing is
        deleted and the claim goes stale; it never runs again."""
        if not compare_and_delete_claim(self.cache_key, self.owner, self.started_at):
            logger.warning(
                "sdk_eval_idempotency_release_refused",
                organization_id=self.organization_id,
                past_release_window=self._past_release_window(),
            )

    def _store_done(self, status, error=None, response=None):
        record: dict[str, Any] = {
            "state": STATE_DONE,
            "body_hash": self.body_hash,
            "http_status": status,
            "eval_ids": list(self.eval_ids),
        }
        if not self.is_async:
            record["value_types"] = list(self.value_types)
            entries = _sync_response_entries(response)
            if entries is not None:
                from sdk.utils.evaluations import (
                    SKIPPED_STEP_KEY,
                    SKIPPED_STEP_VALUES,
                )

                refused_indices: list[int] = []
                stored_entries: list[dict[str, Any]] = []
                unreplayable = False
                for index, entry in enumerate(entries):
                    if _is_refused_too_large_entry(entry):
                        refused_indices.append(index)
                    elif not isinstance(entry, dict) or entry.get("eval_id") is None:
                        unreplayable = True
                    else:
                        stored_entries.append(entry)

                if (
                    unreplayable
                    or len(stored_entries) != len(self.eval_ids)
                    or (
                        refused_indices
                        and not self.eval_ids
                        and not self.eval_template_id
                    )
                ):
                    record["replay_unavailable"] = True
                else:
                    if refused_indices:
                        record["refused_indices"] = refused_indices
                        if not self.eval_ids:
                            record["eval_template_id"] = self.eval_template_id
                    skipped_steps = [
                        entry.get(SKIPPED_STEP_KEY)
                        if entry.get(SKIPPED_STEP_KEY) in SKIPPED_STEP_VALUES
                        else None
                        for entry in stored_entries
                    ]
                    if any(step is not None for step in skipped_steps):
                        record["skipped_steps"] = skipped_steps
        if error is not None:
            record["error"] = error
        cache.set(self.cache_key, record, timeout=IDEMPOTENCY_TTL_SECONDS)


def _is_refused_too_large_entry(entry):
    from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
    from sdk.utils.evaluations import NOT_GRADED

    return (
        isinstance(entry, dict)
        and entry.get("status") == NOT_GRADED
        and entry.get("eval_id") is None
        and entry.get("error_code") == INPUT_TOO_LARGE_NOT_SENT
    )


def _sync_response_entries(response):
    """Sync evaluation result entries carried by ``response``, or None."""
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        return None
    status = getattr(response, "status_code", None)
    if status is not None and status < 400:
        result = data.get("result")
        if (
            isinstance(result, list)
            and len(result) == 1
            and isinstance(result[0], dict)
            and isinstance(result[0].get("evaluations"), list)
        ):
            return result[0]["evaluations"]
        return None
    completed = data.get("completed_results")
    if isinstance(completed, list):
        return completed
    return None


def _error_record(response):
    data = getattr(response, "data", None)
    if (
        isinstance(data, dict)
        and "completed_results" in data
        and getattr(response, _BATCH_ERROR_ATTR, False)
    ):
        code = data.get("code")
        failed_index = data.get("failed_index")
        return {
            "kind": "batch_error",
            "code": code if isinstance(code, str) else None,
            "failed_index": failed_index if isinstance(failed_index, int) else None,
        }
    if isinstance(data, dict) and "completed_results" in data:
        # A denial part-way through a batch: policy metadata only (code,
        # message, window/limit/reset_at or usage stats, failed_index). The
        # completed results are rebuilt from the rows on replay.
        return {
            "kind": "denial",
            "body": {k: v for k, v in data.items() if k != "completed_results"},
        }
    # Other failures keep only the code. Engine error text is not controlled
    # and could echo inputs, so it is not stored.
    code = data.get("code") if isinstance(data, dict) else None
    return {"kind": "error", "code": code if isinstance(code, str) else None}


def _workspace_scope(workspace):
    """The rows a caller in ``workspace`` may read.

    The same rule BaseModelManager applies from the workspace context that
    GET new-eval/?eval_id= reads through: a default workspace also sees the
    org's workspace-less rows, any other workspace sees only its own.
    """
    if workspace is None:
        return Q()
    if getattr(workspace, "is_default", False):
        return (
            Q(workspace=workspace)
            | Q(
                workspace__is_default=True,
                workspace__organization_id=workspace.organization_id,
            )
            | Q(workspace__isnull=True, organization_id=workspace.organization_id)
        )
    return Q(workspace=workspace)


def _load_rows(eval_ids, organization, workspace):
    """The stored rows, in the stored order, or None if any is missing.

    Read as GET new-eval/?eval_id= reads them: ``Evaluation.objects`` (soft
    delete and the request's workspace context) and the caller's organization.
    The workspace rule is also applied from ``request.workspace`` itself, so
    the scope never depends on the thread-local alone.
    """
    from model_hub.models.evaluation import Evaluation

    if not eval_ids:
        return []
    rows = (
        Evaluation.objects.select_related("eval_template")
        .filter(id__in=eval_ids, organization=organization)
        .filter(_workspace_scope(workspace))
    )
    by_id = {str(row.id): row for row in rows}
    ordered = [by_id.get(str(eval_id)) for eval_id in eval_ids]
    if any(row is None for row in ordered):
        return None
    return ordered


def _sync_results(rows, value_types, skipped_steps=None):
    from sdk.utils.evaluations import _format_standalone_eval_result

    results = []
    for index, row in enumerate(rows):
        type_name = value_types[index] if index < len(value_types) else "str"
        skipped_step = (
            skipped_steps[index]
            if skipped_steps and index < len(skipped_steps)
            else None
        )
        entry = {
            "reason": row.reason,
            "runtime": row.runtime,
            "value": restore_value(row.value, type_name),
            "output": row.output_type,
        }
        if isinstance(row.data, dict) and row.data:
            entry["data"] = row.data
        results.append(
            _format_standalone_eval_result(
                row.eval_template,
                entry,
                row.id,
                skipped_step=skipped_step,
            )
        )
    return results


def _load_template_for_replay(template_id, organization, workspace):
    if not isinstance(template_id, str) or not template_id:
        return None
    from django.core.exceptions import ValidationError

    from model_hub.models.evals_metric import EvalTemplate

    try:
        return (
            EvalTemplate.no_workspace_objects.filter(id=template_id, deleted=False)
            .filter(
                (Q(organization=organization) & _workspace_scope(workspace))
                | Q(organization__isnull=True)
            )
            .first()
        )
    except (ValueError, ValidationError):
        return None


def _replayed_refused_batch_entry(eval_template):
    from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
    from sdk.utils.evaluations import NOT_GRADED, REFUSED_IN_BATCH_NOTE

    return {
        "status": NOT_GRADED,
        "name": eval_template.name,
        "reason": f"{_REPLAYED_REFUSED_REASON}{REFUSED_IN_BATCH_NOTE}",
        "runtime": 0,
        "output": None,
        "output_type": (eval_template.config or {}).get("output", "score"),
        "eval_id": None,
        "error_code": INPUT_TOO_LARGE_NOT_SENT,
    }


def _replay_sync_entries(rows, stored, organization, workspace):
    skipped_steps = stored.get("skipped_steps") or []
    graded = _sync_results(
        rows, stored.get("value_types") or [], skipped_steps=skipped_steps
    )
    raw_refused = stored.get("refused_indices")
    if raw_refused is None:
        return graded
    if not isinstance(raw_refused, list):
        return None
    if not raw_refused:
        return graded

    total = len(graded) + len(raw_refused)
    refused_set: set[int] = set()
    for idx in raw_refused:
        if (
            not isinstance(idx, int)
            or isinstance(idx, bool)
            or idx < 0
            or idx >= total
            or idx in refused_set
        ):
            return None
        refused_set.add(idx)

    if rows:
        eval_template = rows[0].eval_template
    else:
        eval_template = _load_template_for_replay(
            stored.get("eval_template_id"), organization, workspace
        )
        if eval_template is None:
            return None

    refused_entry = _replayed_refused_batch_entry(eval_template)
    graded_iter = iter(graded)
    return [
        dict(refused_entry) if position in refused_set else next(graded_iter)
        for position in range(total)
    ]


def _async_results(rows):
    from sdk.utils.async_evaluations import _format_async_eval_result

    return [_format_async_eval_result(row.eval_template, row.id) for row in rows]


def unavailable_response(gm):
    return gm.custom_error_response(
        503,
        "The Idempotency-Key could not be checked, so nothing ran. Retry later "
        "with the same Idempotency-Key. If that retry reports "
        "idempotency_in_progress or idempotency_stale, a new Idempotency-Key "
        "will work.",
        code=CODE_UNAVAILABLE,
    )


def _in_progress_response(gm):
    return gm.custom_error_response(
        409,
        "A request with this Idempotency-Key is still in progress. Retry later "
        "with the same key to get its result. A new Idempotency-Key will work, "
        "but starts a separate, separately billed run.",
        code=CODE_IN_PROGRESS,
    )


def _stale_response(gm):
    return gm.custom_error_response(
        409,
        "The request with this Idempotency-Key started too long ago and never "
        "finished, so it will not run again under this key. A new "
        "Idempotency-Key will work.",
        code=CODE_STALE,
    )


def _is_stale(stored, now=None):
    started_at = stored.get("started_at")
    if not isinstance(started_at, int | float) or isinstance(started_at, bool):
        return False
    now = time.time() if now is None else now
    return now - started_at > IDEMPOTENCY_LEASE_SECONDS


def _replay_unavailable_response(gm):
    return gm.custom_error_response(
        409,
        "The result for this Idempotency-Key can no longer be returned. Use a "
        "new Idempotency-Key to run the evaluation again.",
        code=CODE_REPLAY_UNAVAILABLE,
    )


def replay_response(gm, claim, stored, organization, workspace):
    """The response for a request whose key was already claimed.

    Never runs, meters or emits usage.
    """
    if stored.get("body_hash") != claim.body_hash:
        return gm.custom_error_response(
            409,
            "This Idempotency-Key was already used with a different request "
            "body. Use a new key for a different request.",
            code=CODE_KEY_REUSED,
        )

    eval_ids = stored.get("eval_ids") or []
    state = stored.get("state")

    if state == STATE_IN_PROGRESS:
        # Async: once every row exists, the client gets the original eval ids.
        if claim.is_async and eval_ids and len(eval_ids) == claim.expected_items:
            rows = _load_rows(eval_ids, organization, workspace)
            if rows is not None:
                return gm.success_response([{"evaluations": _async_results(rows)}])
        if _is_stale(stored):
            return _stale_response(gm)
        return _in_progress_response(gm)

    if state != STATE_DONE:
        return _in_progress_response(gm)

    if stored.get("replay_unavailable"):
        return _replay_unavailable_response(gm)

    rows = _load_rows(eval_ids, organization, workspace)
    if rows is None:
        return _replay_unavailable_response(gm)

    status = stored.get("http_status") or 200
    if status < 400:
        if claim.is_async:
            return gm.success_response([{"evaluations": _async_results(rows)}])
        results = _replay_sync_entries(rows, stored, organization, workspace)
        if results is None:
            return _replay_unavailable_response(gm)
        return gm.success_response([{"evaluations": results}])

    error = stored.get("error") or {}
    if error.get("kind") == "denial" and isinstance(error.get("body"), dict):
        results = _replay_sync_entries(rows, stored, organization, workspace)
        if results is None:
            return _replay_unavailable_response(gm)
        body = dict(error["body"])
        body["completed_results"] = results
        return Response(body, status=status)

    if error.get("kind") == "batch_error":
        results = _replay_sync_entries(rows, stored, organization, workspace)
        if results is None:
            return _replay_unavailable_response(gm)
        response = gm.custom_error_response(
            status,
            _BATCH_ERROR_MESSAGE,
            code=error.get("code") or CODE_ORIGINAL_FAILED,
        )
        response.data.update(
            completed_results=results,
            failed_index=error.get("failed_index"),
        )
        return response

    if error.get("code") == CODE_ORIGINAL_FAILED and not eval_ids:
        # The terminal record of a request that failed past its release
        # window with nothing created. A stored 5xx must not replay as a
        # generic 500 (clients would keep retrying a key that never runs
        # again for 24 h): it is a non-retryable 409 that says a new key
        # works. A stored 4xx keeps its own status.
        return gm.custom_error_response(
            409 if status >= 500 else status,
            _ORIGINAL_FAILED_MESSAGE,
            code=CODE_ORIGINAL_FAILED,
        )

    if status >= 500:
        from tfc.utils.error_codes import get_error_message

        return gm.internal_server_error_response(
            get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
        )
    return gm.custom_error_response(
        status,
        _ORIGINAL_FAILED_MESSAGE,
        code=error.get("code") or CODE_ORIGINAL_FAILED,
    )


_REPLAYED_REFUSED_REASON = "Input is too large to grade and was not sent to the model. "

_BATCH_ERROR_MESSAGE = (
    "The original request with this Idempotency-Key stopped at failed_index "
    "because that item could not be evaluated, so it is not run again under "
    "this key. completed_results holds the earlier items; send the items from "
    "failed_index on with a new Idempotency-Key."
)

_ORIGINAL_FAILED_MESSAGE = (
    "The original request with this Idempotency-Key failed, so it is not run "
    "again under this key. A new Idempotency-Key will work."
)
