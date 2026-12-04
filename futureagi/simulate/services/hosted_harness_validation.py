"""Non-mutating validation at hosted harness persistence boundaries."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.services.hosted_harness import HostedHarnessError


def validate_jsonb_strings(value: object, *, field: str) -> None:
    """Reject text JSONB cannot store, including keys, without exposing content.

    Check before hashing or encoding: lone surrogates also fail UTF-8 encoding.
    Never repair the input here, since callers may be verifying its digest.
    ``field`` must be a server-defined label, not a key taken from the input.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                raise HostedHarnessError(
                    "invalid_jsonb_string",
                    f"{field} contains U+0000; encode binary output before sending",
                    status_code=400,
                )
            if not item.isascii() and any(
                "\ud800" <= char <= "\udfff" for char in item
            ):
                raise HostedHarnessError(
                    "invalid_jsonb_string",
                    f"{field} contains an invalid Unicode surrogate",
                    status_code=400,
                )
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, float) and not math.isfinite(item):
            raise HostedHarnessError(
                "invalid_jsonb_number",
                f"{field} contains a non-finite number",
                status_code=400,
            )


def jsonb_keys_storable(value: object) -> bool:
    """Whether every key, at any depth, is text JSONB can store as sent.

    Cleaning a key could merge it with another (``"stage"`` and ``"stage\\0"``),
    so a payload whose keys need cleaning is refused rather than cleaned.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key in item:
                if isinstance(key, str) and (
                    "\x00" in key
                    or (
                        not key.isascii()
                        and any("\ud800" <= char <= "\udfff" for char in key)
                    )
                ):
                    return False
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return True


def storable_jsonb_strings(value: object) -> object:
    """A copy of ``value`` with text, keys included, that JSONB can store.

    U+0000 is dropped and a lone surrogate becomes U+FFFD. Only for derived copies
    of content already verified, such as a sealed transcript rendered into the call:
    the signed body and the artifact bytes are never changed. Iterative, like
    ``validate_jsonb_strings``, so deeply nested input cannot exhaust the stack.
    """

    def storable(text: str) -> str:
        if "\x00" in text:
            text = text.replace("\x00", "")
        if not text.isascii() and any("\ud800" <= char <= "\udfff" for char in text):
            text = "".join(
                "\N{REPLACEMENT CHARACTER}" if "\ud800" <= char <= "\udfff" else char
                for char in text
            )
        return text

    root: list[object] = [value]
    # Each entry names a slot of a new container that still holds an input value.
    pending: list[tuple[Any, Any]] = [(root, 0)]
    while pending:
        container, slot = pending.pop()
        item = container[slot]
        if isinstance(item, str):
            container[slot] = storable(item)
        elif isinstance(item, dict):
            copied = {
                storable(key) if isinstance(key, str) else key: child
                for key, child in item.items()
            }
            container[slot] = copied
            pending.extend((copied, key) for key in copied)
        elif isinstance(item, (list, tuple)):
            copied_list = list(item)
            container[slot] = copied_list
            pending.extend((copied_list, index) for index in range(len(copied_list)))
    return root[0]


def prepare_storable_jsonb_payload(
    value: object, *, field: str
) -> tuple[object, bool, bool]:
    """Validate finite JSON numbers and return ``(cleaned, changed, json_primitive)``.

    Single-pass equivalent to ``cleaned = storable_jsonb_strings(value)`` followed
    by ``validate_jsonb_strings(cleaned, field=field)``. Returns the original
    object without allocating copies when no NUL or lone surrogate is present.
    """
    needs_clean = False
    all_json_primitive = True
    pending: list[object] = [value]
    while pending:
        item = pending.pop()
        if item is None:
            continue
        if isinstance(item, str):
            if type(item) is not str:
                all_json_primitive = False
            if "\x00" in item or (
                not item.isascii()
                and any("\ud800" <= char <= "\udfff" for char in item)
            ):
                needs_clean = True
        elif isinstance(item, bool):
            continue
        elif isinstance(item, int):
            if type(item) is not int:
                all_json_primitive = False
        elif isinstance(item, float):
            if type(item) is not float:
                all_json_primitive = False
            if not math.isfinite(item):
                raise HostedHarnessError(
                    "invalid_jsonb_number",
                    f"{field} contains a non-finite number",
                    status_code=400,
                )
        elif isinstance(item, dict):
            if type(item) is not dict:
                all_json_primitive = False
            for key, child in item.items():
                if isinstance(key, str):
                    if type(key) is not str:
                        all_json_primitive = False
                    if "\x00" in key or (
                        not key.isascii()
                        and any("\ud800" <= char <= "\udfff" for char in key)
                    ):
                        needs_clean = True
                else:
                    all_json_primitive = False
                pending.append(child)
        elif isinstance(item, list):
            if type(item) is not list:
                all_json_primitive = False
            pending.extend(item)
        elif isinstance(item, tuple):
            all_json_primitive = False
            pending.extend(item)
        else:
            all_json_primitive = False
    if needs_clean:
        return storable_jsonb_strings(value), True, False
    return value, False, all_json_primitive


def receipt_timestamp(value: object, *, field: str) -> datetime:
    """Accept aware datetimes or timezone-bearing ISO timestamps, without coercing JSON."""
    parsed = value
    if isinstance(value, str):
        try:
            parsed = parse_datetime(value)
        except (ValueError, OverflowError):
            parsed = None
    if not isinstance(parsed, datetime) or timezone.is_naive(parsed):
        raise HostedHarnessError(
            "invalid_receipt_timestamp",
            f"{field} must be a valid timestamp with a timezone",
            status_code=400,
        )
    return parsed


def receipt_call_times(call_data: object) -> tuple[datetime, datetime]:
    """Validate the offline receipt's call before any of its fields are persisted."""
    if not isinstance(call_data, dict):
        raise HostedHarnessError(
            "invalid_receipt_timestamp",
            "call must contain started_at and ended_at timestamps with timezones",
            status_code=400,
        )
    return (
        receipt_timestamp(call_data.get("started_at"), field="call.started_at"),
        receipt_timestamp(call_data.get("ended_at"), field="call.ended_at"),
    )
