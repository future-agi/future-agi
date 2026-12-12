"""Fingerprint of the key behind the end user's id tokens, shared through the cache.

Ingestion gives a redacting project's end user ids keyed tokens
(``create_otel_span._id_signer``): an HMAC keyed from ``ID_TOKEN_SECRET``. With
that setting empty, ingestion signs nothing: an end user whose id redaction
changed is not stored (``create_otel_span.drops_end_user``). A process that
derives those tokens away from ingestion, such as the resolver that gives
collector spans their end users (Users-view parity for collector spans), must
hold the same key, or the same user gets two ids. This module lets it check
that at run time:

* While ``TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED`` is on, every web and
  worker process publishes a fingerprint of its key under a cache key named
  for its role (``start_fingerprint_publisher``): ``web`` for a web process,
  ``ingest`` for a worker that polls the trace ingestion queue and ``worker``
  for any other worker. It publishes at start and every 600 s, with up to 60 s
  of jitter, whatever the redaction setting. With the flag off, nothing is
  published.
* A process that finds a different fingerprint under any role key marks a
  conflict instead of overwriting it.
* ``id_signer_parity`` is ``ok`` only when the checking process holds a key, a
  process of a signing role (web or ingest) that is not a role of the checking
  process itself has published, and every published fingerprint equals the
  checking process's own. A process never confirms its key against its own
  publication, so a resolver whose cache no signing process shares is never
  ``ok``. A process without a key publishes a fixed marker that no fingerprint
  equals, so a keyed resolver never matches an unkeyed ingesting process.

Each key, the conflict key included, expires 1800 s after it was last written
or refreshed. After a key rotation, a stale fingerprint expires within 1800 s of
the last process holding the old key stopping, and the conflict within 1800 s
after that, so within about an hour. Nothing needs cleaning up by hand.

The fingerprint is an HMAC under a purpose of its own over a constant: it
reveals neither the key nor any token, and it is never logged. Errors are
logged by exception class name only. The cache keys carry a version, so a
fingerprint published by an earlier release, which hashed another key, never
confirms parity.

This module imports no PII engine, model or database code, so the process entry
points can import it cheaply. It is started from the entry points only, never
from an app config, which management commands also run.
"""

import hmac
import random
import threading
from collections.abc import Iterable

import structlog
from django.conf import settings
from django.core.cache import cache
from django.utils.crypto import salted_hmac

logger = structlog.get_logger(__name__)

# The purpose label of the id token key. Must equal
# ``create_otel_span._ID_TOKEN_PURPOSE``; it is repeated here so this module stays
# light, and a test pins the two together.
_ID_TOKEN_PURPOSE = "tracer.span-row.id-token.v1"
# A salt of its own: the fingerprint is never one of the tokens.
_FINGERPRINT_SALT = f"{_ID_TOKEN_PURPOSE}:fingerprint"
_FINGERPRINT_VALUE = b"v1"
_FINGERPRINT_LENGTH = 16
# Published by a process without a key. Not hex, so no fingerprint equals it.
UNKEYED_MARKER = "unkeyed"

# v2: fingerprints of ID_TOKEN_SECRET. v1 keys held fingerprints of SECRET_KEY
# and are never read.
ID_SIGNER_FP_KEY = "tracer:id-signer-fp:v2"
ID_SIGNER_FP_CONFLICT_KEY = f"{ID_SIGNER_FP_KEY}:conflict"

ROLE_WEB = "web"
ROLE_INGEST = "ingest"
ROLE_WORKER = "worker"
PUBLISHER_ROLES = (ROLE_WEB, ROLE_INGEST, ROLE_WORKER)
# The roles whose processes sign ids at ingestion.
SIGNER_ROLES = frozenset({ROLE_WEB, ROLE_INGEST})

FP_TTL_SECONDS = 1800
PUBLISH_INTERVAL_SECONDS = 600
PUBLISH_JITTER_SECONDS = 60

PARITY_OK = "ok"
PARITY_UNKEYED = "unkeyed"
PARITY_ABSENT = "absent"
PARITY_ABSENT_PEER = "absent_peer"
PARITY_MISMATCH = "mismatch"
PARITY_CONFLICT = "conflict"
PARITY_UNSHARED = "unshared"
PARITY_READ_FAILED = "read_failed"

_lock = threading.Lock()
_wake = threading.Event()
_process_roles: set[str] = set()
# The publisher thread, once started: at most one entry per process.
_publisher: list[threading.Thread] = []


def id_signer_fp_key(role: str) -> str:
    """The cache key a process of *role* publishes its fingerprint under."""
    if role not in PUBLISHER_ROLES:
        raise ValueError("unknown fingerprint publisher role")
    return f"{ID_SIGNER_FP_KEY}:{role}"


def id_signer_fingerprint() -> str:
    """This process's fingerprint of ``ID_TOKEN_SECRET``, the key ingestion signs
    end user ids with (``create_otel_span._id_signer``): 16 hex digits of an
    HMAC under the token key's purpose with a salt of its own, over a constant.
    ``UNKEYED_MARKER`` when the setting is empty, as ingestion then signs
    nothing. Reveals no key and no token."""
    secret = settings.ID_TOKEN_SECRET
    if not secret:
        return UNKEYED_MARKER
    # The secret is passed explicitly: salted_hmac falls back to SECRET_KEY
    # only for None, and SECRET_KEY is not the token key.
    digest = salted_hmac(
        _FINGERPRINT_SALT, _FINGERPRINT_VALUE, secret=secret, algorithm="sha256"
    )
    return digest.hexdigest()[:_FINGERPRINT_LENGTH]


def _same(stored: object, fingerprint: str) -> bool:
    """Whether *stored*, a value read from the cache, is *fingerprint*, compared
    in constant time. A value that is not ASCII text never matches."""
    if not isinstance(stored, str) or not stored.isascii():
        return False
    return hmac.compare_digest(stored, fingerprint)


def _shared_cache() -> bool:
    """Whether the cache is shared between processes: django-redis exposes its
    client, a local memory cache does not."""
    return hasattr(cache, "client")


def _mark_conflict() -> None:
    cache.set(ID_SIGNER_FP_CONFLICT_KEY, 1, FP_TTL_SECONDS)


def publish_once(role: str) -> None:
    """Publish this process's fingerprint under *role*'s key.

    The first process to publish stores it; a later process with the same
    fingerprint refreshes the key's expiry, and one with a different fingerprint
    marks a conflict and leaves the stored value alone. The other roles' keys
    are compared too, so two processes with different keys mark a conflict
    whichever role and order they publish in. Never raises.
    """
    try:
        key = id_signer_fp_key(role)
        fingerprint = id_signer_fingerprint()
        if not cache.add(key, fingerprint, FP_TTL_SECONDS):
            stored = cache.get(key)
            if stored is None:
                # Expired since the add: the next run publishes it.
                return
            if not _same(stored, fingerprint):
                _mark_conflict()
                return
            cache.touch(key, FP_TTL_SECONDS)
        others = [id_signer_fp_key(other) for other in PUBLISHER_ROLES if other != role]
        for stored in cache.get_many(others).values():
            if stored is not None and not _same(stored, fingerprint):
                _mark_conflict()
                return
    except Exception as exc:  # noqa: BLE001 - publishing is best effort
        logger.warning("id_signer_fp_publish_failed", error_type=type(exc).__name__)


def process_publisher_roles() -> frozenset[str]:
    """The roles this process publishes its fingerprint under."""
    with _lock:
        return frozenset(_process_roles)


def id_signer_parity(*, own_roles: Iterable[str] | None = None) -> str:
    """Whether this process signs ids with the key the ingesting processes use.

    Returns one of:

    * ``unkeyed``: this process has no ``ID_TOKEN_SECRET``, so ingestion keeps
      no end user whose id redaction changed and nothing may be derived;
    * ``unshared``: the cache is not shared between processes (a local memory
      cache), so no other process's key can be seen;
    * ``read_failed``: the cache could not be read;
    * ``conflict``: two processes published different fingerprints within the
      last 1800 s;
    * ``absent``: no process has published one;
    * ``mismatch``: a published fingerprint differs from this process's own;
    * ``absent_peer``: no process of a signing role (web or ingest) other than
      the roles of this process (*own_roles*, by default the roles it publishes
      under) has published, so nothing confirms the key but this process itself;
    * ``ok``: otherwise.

    Only ``ok`` allows deriving a redacting project's tokens. Never raises and
    never logs a fingerprint.
    """
    roles = process_publisher_roles() if own_roles is None else frozenset(own_roles)
    keys = {id_signer_fp_key(role): role for role in PUBLISHER_ROLES}
    try:
        fingerprint = id_signer_fingerprint()
        if fingerprint == UNKEYED_MARKER:
            return PARITY_UNKEYED
        if not _shared_cache():
            return PARITY_UNSHARED
        if cache.get(ID_SIGNER_FP_CONFLICT_KEY) is not None:
            return PARITY_CONFLICT
        stored = cache.get_many(list(keys))
    except Exception as exc:  # noqa: BLE001 - an unreadable cache is not parity
        logger.warning("id_signer_fp_read_failed", error_type=type(exc).__name__)
        return PARITY_READ_FAILED
    present = {keys[key]: value for key, value in stored.items() if value is not None}
    if not present:
        return PARITY_ABSENT
    if not all(_same(value, fingerprint) for value in present.values()):
        return PARITY_MISMATCH
    if not any(role in SIGNER_ROLES and role not in roles for role in present):
        return PARITY_ABSENT_PEER
    return PARITY_OK


def _next_interval() -> float:
    jitter = random.uniform(-PUBLISH_JITTER_SECONDS, PUBLISH_JITTER_SECONDS)
    return PUBLISH_INTERVAL_SECONDS + jitter


def _publish_forever() -> None:
    """Publish under each of this process's roles, then wait for the next turn
    or for a role to be added."""
    while True:
        try:
            for role in sorted(process_publisher_roles()):
                publish_once(role)
        except Exception as exc:  # noqa: BLE001 - the publisher keeps running
            logger.warning("id_signer_fp_publish_failed", error_type=type(exc).__name__)
        _wake.wait(_next_interval())
        _wake.clear()


def start_fingerprint_publisher(role: str) -> None:
    """Publish this process's fingerprint under *role* (``ROLE_WEB``,
    ``ROLE_INGEST`` or ``ROLE_WORKER``) from a daemon thread: at once, then
    every 600 s with up to 60 s of jitter.

    Idempotent per process: one thread publishes every role the process was
    started with. The role is recorded before the thread starts, so
    ``id_signer_parity`` never counts this process's own publication as a
    signing peer's. Does no cache call on the caller's thread and never raises.

    Does nothing while ``TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED`` is off:
    only the resolver reads the fingerprints. Turning the flag on takes a
    restart of the web and worker processes, as for any setting.
    """
    try:
        if not getattr(settings, "TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED", False):
            return
        id_signer_fp_key(role)
        with _lock:
            added = role not in _process_roles
            _process_roles.add(role)
            if not _publisher:
                publisher = threading.Thread(
                    target=_publish_forever,
                    name="id-signer-fp-publisher",
                    daemon=True,
                )
                publisher.start()
                _publisher.append(publisher)
            elif added:
                _wake.set()
    except Exception as exc:  # noqa: BLE001 - publishing is best effort
        logger.warning(
            "id_signer_fp_publisher_start_failed", error_type=type(exc).__name__
        )
