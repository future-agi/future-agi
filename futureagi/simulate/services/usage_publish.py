"""Verify stream publication when the emitter cannot report success."""

import json
from collections.abc import Mapping

from redis.exceptions import ResponseError

_SCAN_LIMIT = 1000


class PublishUnacknowledged(RuntimeError):
    """The publisher's event could not be confirmed in the usage stream."""


def _envelope_event_id(fields: Mapping[str | bytes, str | bytes]) -> str | None:
    # Prefer the ID field of a flat envelope. Otherwise look for a serialized
    # usage envelope, not a substring or a value nested inside its properties.
    if "event_id" in fields or b"event_id" in fields:
        value = fields.get("event_id", fields.get(b"event_id"))
        return (
            value.decode("ascii", errors="replace")
            if isinstance(value, bytes)
            else value
        )

    event_ids = set()
    for value in fields.values():
        try:
            envelope = json.loads(value)
        except (ValueError, TypeError):
            continue
        if (
            isinstance(envelope, dict)
            and {"org_id", "event_type", "amount"} <= envelope.keys()
        ):
            event_id = envelope.get("event_id")
            if isinstance(event_id, str):
                event_ids.add(event_id)
    # An ambiguous entry is not an acknowledgement of either ID.
    return event_ids.pop() if len(event_ids) == 1 else None


def publish_acknowledged(event) -> None:
    from ee.usage.services import emitter

    try:
        client = emitter.get_redis()
        key = emitter.STREAM_KEY
        try:
            last_id = client.xinfo_stream(key)["last-generated-id"]
        except ResponseError as error:
            if str(error).lower() != "no such key":
                raise
            last_id = "0-0"
        if isinstance(last_id, bytes):
            last_id = last_id.decode("ascii")

        emitter.emit(event)
        event_id = str(event.event_id)
        for _, fields in client.xrange(key, min=f"({last_id}", count=_SCAN_LIMIT):
            if _envelope_event_id(fields) == event_id:
                return
    except Exception as error:
        raise PublishUnacknowledged("Usage stream acknowledgement failed") from error
    raise PublishUnacknowledged("Usage event not found in stream")
