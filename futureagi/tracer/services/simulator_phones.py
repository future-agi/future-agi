"""Shared simulator-call identity configuration."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable

from django.conf import settings

_PHONE_SEP_RE = re.compile(r"[\s\-().]+")

SIMULATOR_PHONE_NUMBERS: tuple[str, ...] = (
    tuple(getattr(settings, "SIMULATOR_PHONE_NUMBERS", ()))
    if settings.configured
    else ()
)

_EXTRA_SIMULATOR_PHONE_SETTINGS = (
    "PSTN_CALLER_NUMBER",
    # Caller id of hosted phone runs on the Telnyx carrier (TELEPHONY_PROVIDER).
    "PSTN_CALLER_NUMBER_TELNYX",
    "SIP_OUTBOUND_FROM_NUMBER",
)


def normalize_phone_number(value: object) -> str:
    """Strip common formatting characters so E.164 and formatted numbers compare equally."""
    if not isinstance(value, str):
        return ""
    return _PHONE_SEP_RE.sub("", value.strip())


def all_simulator_phone_numbers(
    base: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Return all configured simulator caller numbers without mutating ``SIMULATOR_PHONE_NUMBERS``.

    Unions ``base`` (defaulting to ``SIMULATOR_PHONE_NUMBERS``) with any configured
    PSTN / SIP outbound caller numbers used by hosted voice simulations.
    """
    if base is None:
        configured = (
            getattr(settings, "SIMULATOR_PHONE_NUMBERS", SIMULATOR_PHONE_NUMBERS)
            if settings.configured
            else SIMULATOR_PHONE_NUMBERS
        )
        raw: list[str] = list(configured)
    else:
        raw = list(base)
    for name in _EXTRA_SIMULATOR_PHONE_SETTINGS:
        setting_val = getattr(settings, name, None) if settings.configured else None
        value = setting_val or os.getenv(name, "")
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                raw.append(cleaned)
    out: list[str] = []
    for num in raw:
        cleaned = num.strip()
        if not cleaned:
            continue
        out.append(cleaned)
        normalized = normalize_phone_number(cleaned)
        if normalized and normalized != cleaned:
            out.append(normalized)
    return tuple(dict.fromkeys(out))


__all__ = [
    "SIMULATOR_PHONE_NUMBERS",
    "all_simulator_phone_numbers",
    "normalize_phone_number",
]
