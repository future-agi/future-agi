"""Translate hosted (SDK) ``ended_reason`` codes to the platform's canonical
vocabulary.

The hosted voice path (Agent Learning Kit) emits snake_case reason codes, while
the native path and everything downstream (evals, analytics, filters) use the
Vapi-style hyphenated vocabulary — e.g. ``silence-timed-out``, which the native
call-execution workflow branches on. Applying this single mapping at the
ingestion boundary keeps the platform storing only canonical values.

To drop the translation entirely, delete ``to_canonical_ended_reason`` and its
one call site in ``services/alk_simulate_ingestion``.

``set_ended_reason`` and ``end_calls_with_reason`` also record where a call's
end reason came from, in ``call_metadata[ENDED_REASON_SOURCE_KEY]``, with a
digest of the reason it was recorded for. Only our code at the place a reason
is written sets it; it is never copied from a request or a provider payload.
"""

import hashlib

from django.db import transaction

# SDK reason code -> canonical (Vapi-style) ended_reason. Unknown codes pass
# through unchanged, so provider-native reasons and future codes are preserved.
_SDK_TO_CANONICAL = {
    "simulator_end_call": "customer-ended-call",
    "customer_end_call": "customer-ended-call",
    "assistant_end_call": "assistant-ended-call",
    "target_end_call": "assistant-ended-call",
    "completed": "assistant-ended-call",
    "session_closed": "assistant-ended-call",
    "insufficient_conversation": "assistant-ended-call",
    "conversation_silence_timeout": "silence-timed-out",
    "conversation_settled": "silence-timed-out",
    "conversation_timeout": "max-duration-reached",
    "agent_unavailable": "no-answer",
    "participant_disconnected": "customer-ended-call",
    "close_on_disconnect": "customer-ended-call",
    "target_disconnected": "customer-ended-call",
    "cancelled": "cancelled",
}

_TERMINATE_REASONS = frozenset({"assistant-ended-call", "customer-ended-call"})
_TRUNCATE_REASONS = frozenset(
    {"cancelled", "max-duration-reached", "no-answer", "silence-timed-out"}
)
_VOICE_ONLY_REASONS = frozenset({"no-answer", "silence-timed-out"})


def canonical_ended_reasons() -> list[str]:
    """Every canonical reason a hosted call can end with, sorted.

    The column is free-form, so this is the vocabulary a hosted run produces
    rather than an exhaustive set: a provider-native reason passes through
    untranslated and will not appear here.
    """
    return sorted(set(_SDK_TO_CANONICAL.values()))


def ended_reason_groups(*, voice: bool) -> dict[str, list[str]]:
    """Classify hosted end reasons by whether they settle or truncate a run."""
    truncate = _TRUNCATE_REASONS
    if not voice:
        truncate -= _VOICE_ONLY_REASONS
    return {
        "terminate_reasons": sorted(_TERMINATE_REASONS),
        "truncate_reasons": sorted(truncate),
    }


def to_canonical_ended_reason(value):
    """Return the canonical ended_reason for an SDK code.

    ``None``/empty is returned as-is; unknown values pass through unchanged
    (``ended_reason`` is a free-form column, so nothing is ever dropped).
    """
    if not value:
        return value
    return _SDK_TO_CANONICAL.get(str(value).strip().lower(), value)


# The call_metadata key that holds where a call's end reason came from, as
# "<source>:<digest of the reason>". No call answer sends it.
ENDED_REASON_SOURCE_KEY = "ended_reason_source"


class EndedReasonSource:
    """Where a call's stored end reason came from."""

    # A fixed sentence from our code.
    FIXED = "fixed"
    # The simulator's own end reason (its endCall tool's reason).
    SIMULATOR = "simulator"
    # A reason from the usage service or the usage check.
    USAGE = "usage"
    # A provider's enumerated end reason (Vapi endedReason, Retell
    # disconnection_reason, LiveKit's reason, the hosted harness stop_reason).
    PROVIDER = "provider"
    # A provider's free-text error message. Bland keeps its error message and
    # its end reason in one field, so every Bland end reason is this.
    PROVIDER_ERROR = "provider-error"
    # The organization's own text (a reason its client sends).
    ORGANIZATION = "organization"


_SOURCES = frozenset(
    {
        EndedReasonSource.FIXED,
        EndedReasonSource.SIMULATOR,
        EndedReasonSource.USAGE,
        EndedReasonSource.PROVIDER,
        EndedReasonSource.PROVIDER_ERROR,
        EndedReasonSource.ORGANIZATION,
    }
)


def _reason_digest(reason) -> str:
    """The first 16 hex digits of the reason's SHA-256; "" for no reason."""
    if not reason:
        return ""
    return hashlib.sha256(str(reason).encode("utf-8")).hexdigest()[:16]


def set_ended_reason(call, reason, source) -> list[str]:
    """Set ``call.ended_reason`` and record where it came from.

    ``source`` is an ``EndedReasonSource`` value chosen by the code that writes
    the reason. The record holds a digest of ``reason``, so it counts only
    while the call still holds that reason. Only the one key in
    ``call.call_metadata`` changes; every other key is kept. Returns the
    fields to save.
    """
    if source not in _SOURCES:
        raise ValueError(f"Unknown end reason source: {source!r}")
    call.ended_reason = reason
    if not isinstance(call.call_metadata, dict):
        call.call_metadata = {}
    call.call_metadata[ENDED_REASON_SOURCE_KEY] = f"{source}:{_reason_digest(reason)}"
    return ["ended_reason", "call_metadata"]


def end_calls_with_reason(calls, reason, source, **fields) -> int:
    """Set ``fields`` and the end reason, with its source, on every call in the
    queryset ``calls``, one locked row at a time. Returns how many it wrote.

    It stands in for a queryset ``update()``, which cannot set one key inside
    ``call_metadata``. The rows are locked when they are read, so ``calls``'s
    filter holds when they are written, as it did for the update.
    """
    written = 0
    with transaction.atomic():
        for call in calls.select_for_update():
            for name, value in fields.items():
                setattr(call, name, value)
            update_fields = set_ended_reason(call, reason, source)
            call.save(update_fields=[*fields, *update_fields])
            written += 1
    return written
