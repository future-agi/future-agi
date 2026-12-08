"""Best-effort per-version admission. Cache outages deliberately fail open."""

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from threading import Event, Lock, Thread
from typing import Any, cast
from uuid import uuid4

import structlog
from asgiref.sync import sync_to_async
from django.core.cache import cache, caches
from django.core.cache.backends.locmem import LocMemCache

logger = structlog.get_logger(__name__)

LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 30
# Longer than the workbench's polling window. Receipts contain no prompt data.
RECEIPT_SECONDS = 600
RUN_EXPIRED = "Prompt run lease expired. Please run it again."
RUN_UNAVAILABLE = "This run's result is unavailable. Please check the version history."
PROMPT_RUN_IN_PROGRESS = "PROMPT_RUN_IN_PROGRESS"
PROMPT_RUN_IN_PROGRESS_MESSAGE = "A run is already in progress for this version."

_local_lock = Lock()

# Return the owner at the instant of refusal, even if it finishes immediately.
_ADD_OR_GET = """
local owner = redis.call('GET', KEYS[1])
if owner then return owner end
redis.call('SETEX', KEYS[1], ARGV[2], ARGV[1])
return 1
"""
_IF_OWNER = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] == '0' then return redis.call('DEL', KEYS[1]) end
return redis.call('EXPIRE', KEYS[1], ARGV[2])
"""
_SET_LATEST_IF_OWNER = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('SETEX', KEYS[2], ARGV[3], ARGV[2])
"""


def _update_if_value(key, expected, timeout):
    try:
        if isinstance(caches["default"], LocMemCache):
            with _local_lock:
                if cache.get(key) != expected:
                    return False
                if timeout:
                    return cache.touch(key, timeout)
                return cache.delete(key)
        client = cast(Any, cache).client
        return client.get_client(write=True).eval(
            _IF_OWNER,
            1,
            str(client.make_key(key)),
            client.encode(expected),
            timeout,
        )
    except Exception:  # noqa: BLE001 - lease updates fail open on cache errors
        logger.warning("prompt_run_lease_cache_error", operation="update")
        return True


def prompt_output_revision(execution):
    # update_fields/bulk writes need not advance updated_at. Bind the receipt
    # to the saved answers too, without caching a second copy of prompt data.
    encoded = json.dumps(
        [execution.updated_at.isoformat(), execution.output],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass
class PromptRunLease:
    key: str
    token: str
    client_prefix: str
    handoff_id: str | None = field(init=False, default=None)
    _tracking: bool = field(init=False, default=False)
    _record_lock: Lock = field(init=False, default_factory=Lock, repr=False)
    _terminal_receipt: tuple[str, str | dict] | None = field(init=False, default=None)
    _terminal_published: bool = field(init=False, default=False)
    _saved_output: dict | None = field(init=False, default=None)
    _error: str = field(init=False, default=RUN_UNAVAILABLE)
    _uncertain: bool = field(init=False, default=False)
    _stop: Event = field(init=False, default_factory=Event)
    _thread: Thread | None = field(init=False, default=None)

    @property
    def attempt_id(self):
        return self.token.rsplit(":", 1)[-1]

    def _observe_owner(self, owner):
        if (
            self.client_prefix
            and isinstance(owner, str)
            and owner.startswith(self.client_prefix)
        ):
            self.handoff_id = owner[len(self.client_prefix) :]

    def _write_receipt(self, receipt):
        try:
            cache.set(_receipt_key(self.key, self.attempt_id), receipt, RECEIPT_SECONDS)
        except Exception:  # noqa: BLE001 - receipt writes are best effort
            logger.warning("prompt_run_lease_cache_error", operation="record")
            return False
        return True

    def _record_heartbeat(self):
        with self._record_lock:
            if not self._tracking or self._terminal_receipt is not None:
                return
            self._write_receipt(("running", time.time()))
            _update_if_value(_latest_key(self.key), self.attempt_id, RECEIPT_SECONDS)

    def _publish_latest_if_owner(self):
        latest = _latest_key(self.key)
        try:
            if isinstance(caches["default"], LocMemCache):
                with _local_lock:
                    if cache.get(self.key) == self.token:
                        cache.set(latest, self.attempt_id, RECEIPT_SECONDS)
                return
            client = cast(Any, cache).client
            client.get_client(write=True).eval(
                _SET_LATEST_IF_OWNER,
                2,
                str(client.make_key(self.key)),
                str(client.make_key(latest)),
                client.encode(self.token),
                client.encode(self.attempt_id),
                RECEIPT_SECONDS,
            )
        except Exception:  # noqa: BLE001 - publishing the latest attempt is best effort
            logger.warning("prompt_run_lease_cache_error", operation="begin")

    def begin_attempt(self, *, queued=False):
        with self._record_lock:
            if self._terminal_receipt is not None:
                return
            self._tracking = True
            receipt = (
                ("queued", None)
                if queued and not self._uncertain
                else ("running", time.time())
            )
            self._write_receipt(receipt)
            self._publish_latest_if_owner()

    def output_saved(self, execution, output_indices):
        if not output_indices:
            # The version can contain persisted provider errors, not answers.
            # Do not cache raw exceptions: they can include prompt data.
            self._error = "Prompt generation failed: no rows produced an answer."
            return
        # Bind the successful rows to the whole snapshot from the write.
        try:
            self._saved_output = {
                "revision": prompt_output_revision(execution),
                "output_indices": list(output_indices),
            }
        except (TypeError, ValueError):
            logger.warning("prompt_run_receipt_unavailable")

    def acquire(self):
        """Return None only for contention; cache outages admit the run."""
        self.handoff_id = None
        added: bool | None
        try:
            if isinstance(caches["default"], LocMemCache):
                with _local_lock:
                    owner = cache.get(self.key)
                    if owner is not None:
                        self._observe_owner(owner)
                        return None
                    added = cache.add(self.key, self.token, timeout=LEASE_SECONDS)
            else:
                client = cast(Any, cache).client
                owner = client.get_client(write=True).eval(
                    _ADD_OR_GET,
                    1,
                    str(client.make_key(self.key)),
                    client.encode(self.token),
                    LEASE_SECONDS,
                )
                added = owner == 1 if owner is not None else None
                if added is False and self.client_prefix:
                    try:
                        self._observe_owner(client.decode(owner))
                    except Exception:  # noqa: BLE001 - decode errors do not invalidate contention
                        logger.warning("prompt_run_lease_owner_unreadable")
            if added is None:
                raise RuntimeError("Cache add returned no result")
            return self if added else None
        except Exception:  # noqa: BLE001 - cache outages must not block admission
            logger.warning("prompt_run_lease_cache_error", operation="acquire")
            # An add may have succeeded before its reply was lost. Keep the nonce
            # for owner-checked renewal/cleanup, but don't require proof of ownership.
            self._uncertain = True
            return self

    def renew(self):
        renewed = _update_if_value(self.key, self.token, LEASE_SECONDS)
        if not renewed and not self._uncertain:
            raise RuntimeError(RUN_EXPIRED)

    def heartbeat_tick(self):
        # Once generation has started, losing the lease must not discard its output.
        try:
            self.renew()
        except Exception:  # noqa: BLE001 - renewal failures must not interrupt generation
            logger.warning("prompt_run_lease_renewal_failed")
        self._record_heartbeat()

    def start_worker_heartbeat(self):
        try:
            self.renew()
        except RuntimeError:
            self._error = RUN_EXPIRED
            raise

        self._record_heartbeat()

        def heartbeat():
            while not self._stop.wait(HEARTBEAT_SECONDS):
                self.heartbeat_tick()

        thread = Thread(target=heartbeat, name="prompt-run-heartbeat", daemon=True)
        thread.start()
        self._thread = thread

    async def socket_heartbeat(self):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            tick = asyncio.create_task(
                sync_to_async(self.heartbeat_tick, thread_sensitive=False)()
            )
            try:
                await asyncio.shield(tick)
            except asyncio.CancelledError:
                # Finish the receipt write before release records the result.
                await tick
                raise

    def release(self):
        try:
            if self._thread is not None:
                self._stop.set()
                self._thread.join()
            with self._record_lock:
                if self._terminal_receipt is None:
                    self._terminal_receipt = (
                        ("failed", self._error)
                        if self._saved_output is None
                        else ("completed", self._saved_output)
                    )
                if self._tracking and not self._terminal_published:
                    self._terminal_published = self._write_receipt(
                        self._terminal_receipt
                    )
        finally:
            _update_if_value(self.key, self.token, 0)

    def release_when_done(self, future):
        future.add_done_callback(lambda _: self.release())


def _lease_key(template_id, version):
    return f"prompt_run_lease:{template_id}:{version}"


def _receipt_key(lease_key, attempt_id):
    return f"receipt:{attempt_id}:{lease_key}"


def _latest_key(lease_key):
    return f"latest:{lease_key}"


def prompt_run_outcome(template_id, version, attempt_id):
    """(status, saved output receipt or error); None for an untracked version."""
    key = _lease_key(template_id, version)
    try:
        # Read admissions and receipts from the same primary that accepted them.
        get = cache.get
        if not isinstance(caches["default"], LocMemCache):
            client = cast(Any, cache).client
            get = partial(client.get, client=client.get_client(write=True))
        owner = get(key)
        active_id = owner.rsplit(":", 1)[-1] if isinstance(owner, str) else None
        attempt_id = attempt_id or active_id or get(_latest_key(key))
        if not attempt_id:
            return None
        if active_id == attempt_id:
            return "running", None
        receipt = get(_receipt_key(key, attempt_id))
        if receipt:
            if receipt[0] == "running":
                stamp = receipt[1]
                if (
                    isinstance(stamp, (int, float))
                    and stamp >= time.time() - LEASE_SECONDS
                ):
                    return "running", None
                return "failed", RUN_UNAVAILABLE
            # A confirmed queued worker cannot start once its owner key is gone.
            return ("failed", RUN_EXPIRED) if receipt[0] == "queued" else receipt
    except Exception:  # noqa: BLE001 - cache read errors make the status unavailable
        logger.warning("prompt_run_lease_cache_error", operation="status")
    return "failed", RUN_UNAVAILABLE


def prompt_run_lease(template_id, version, *, client_run_id=None, user_id=None):
    # Correlate transports, not ownership: each admission attempt gets a fresh nonce.
    prefix = f"{user_id}:{client_run_id}:" if user_id and client_run_id else ""
    return PromptRunLease(
        _lease_key(template_id, version), f"{prefix}{uuid4()}", prefix
    )


@asynccontextmanager
async def socket_prompt_run_lease(candidate):
    # If cancellation interrupts acquire, queue owner-checked cleanup after its add.
    lease = candidate
    heartbeat = None
    try:
        lease = await sync_to_async(candidate.acquire)()
        if lease is not None:
            heartbeat = asyncio.create_task(lease.socket_heartbeat())
        yield lease
    finally:
        try:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
        finally:
            if lease is not None:
                await sync_to_async(lease.release)()
