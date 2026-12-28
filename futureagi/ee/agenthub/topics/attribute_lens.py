"""Groupings split by an attribute: each unit's label is its stored value.

A grouping made from an attribute pick is a list lens with ``attribute``
naming the key (``summarise.resolve_lenses`` keeps it). Its labels are the
attribute's values; a unit's label is its own value when that is one of
them, else Other (``tracer.services.topics.lens_attribute``). No model reads
anything for it: whatever a reading said for the lens is replaced here, in
discovery, the sweep and a new grouping's first sort alike.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import structlog

logger = structlog.get_logger(__name__)

# The days a unit's attributes are looked for when it has no stored fact.
ATTRS_DAYS = 30


def of(lenses) -> list[dict]:
    """The lenses split by an attribute, among resolved lens specs."""
    return [
        lens
        for lens in lenses or []
        if isinstance(lens, dict)
        and lens.get("mode") == "list"
        and lens.get("attribute")
    ]


def only(lenses) -> bool:
    """Whether every lens is split by an attribute (and there is one), so
    nothing needs reading."""
    lenses = list(lenses or [])
    return bool(lenses) and len(of(lenses)) == len(lenses)


def answer(lens: dict, attrs) -> dict:
    """The reading of one attribute lens for a unit with ``attrs``: its
    value as the answer and its group as the label."""
    from tracer.services.topics import lens_attribute

    key = str(lens["attribute"])
    return {
        "answer": lens_attribute.value_text(attrs, key) or "",
        "label": lens_attribute.label_of(attrs, key, lens.get("labels") or []),
    }


def apply(readings: dict, lenses, attrs_by_unit: dict) -> None:
    """Sets every attribute lens's reading in ``readings`` ({unit id:
    reading}) from the units' attributes ({unit id: attrs}), in place."""
    attributed = of(lenses)
    if not attributed:
        return
    for unit_id, reading in readings.items():
        if not isinstance(reading, dict):
            continue
        attrs = attrs_by_unit.get(unit_id) or {}
        found = reading.setdefault("lenses", {})
        for lens in attributed:
            found[lens["id"]] = answer(lens, attrs)


def stored_attrs(
    project_id, unit: str, unit_ids, window: tuple[datetime, datetime] | None = None
) -> dict:
    """{unit id: attrs} for the units: as their facts store them, else as
    the sweep reads them from the units' spans (``unit_data``)."""
    from tracer.services.topics import store

    ids = [str(u) for u in unit_ids or []]
    if not ids:
        return {}
    by_canonical = {store.canonical_unit_id(u): u for u in ids}
    found: dict = {}
    facts = store.facts(project_id, unit=unit, unit_ids=set(by_canonical))
    for unit_id, attrs in facts.values_list("unit_id", "attrs"):
        original = by_canonical.get(store.canonical_unit_id(unit_id))
        if original is not None:
            found[original] = attrs if isinstance(attrs, dict) else {}
    missing = [u for u in ids if u not in found]
    if missing:
        from tracer.services.analysis_retention import AnalysisSourceExpired

        try:
            from tracer.services.topics import unit_data

            if window is None:
                from django.utils import timezone

                now = timezone.now()
                window = (now - timedelta(days=ATTRS_DAYS), now + timedelta(minutes=5))
            read = unit_data.attrs_for_units(str(project_id), unit, missing, window)
        except AnalysisSourceExpired:
            # What was deleted can't be told apart now: tried again, never
            # stored as units that have no value.
            raise
        except Exception:  # noqa: BLE001 - such a unit goes to Other
            logger.warning("topics_attribute_lens_attrs_unread", exc_info=True)
            read = {}
        for key, attrs in (read or {}).items():
            original = by_canonical.get(store.canonical_unit_id(key))
            if original is not None and original not in found:
                found[original] = attrs if isinstance(attrs, dict) else {}
    return found
