"""Erasure of Topics data for a customer's erasure request (CONTRACT §2.2.15).

Retention and a deleted source tombstone Topics rows
(``analysis_retention``); an erasure request removes them for good: the
facts read from the listed sessions or traces (tombstoned ones included),
their topic assignments and map points (``store.erase_units``), and the
quotes and root-cause evidence that cite them. The ``topics_erase`` command
runs it, as no general customer-erasure entry point exists.
"""

from __future__ import annotations

from uuid import UUID

import structlog
from django.db import transaction

logger = structlog.get_logger(__name__)

CHUNK = 200
EXAMPLE_CHARS = 120
_REVIEW_KEYS = ("session_id", "unit_id")
_EVIDENCE_KEYS = ("unit_id",)


def _spellings(values) -> set[str]:
    """Each id as given, and a UUID's dashed and hex spellings."""
    found: set[str] = set()
    for value in values or ():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        found.add(text)
        try:
            parsed = UUID(text)
        except (ValueError, AttributeError, TypeError):
            continue
        found.update((str(parsed), parsed.hex))
    return found


def _cites(item, ids: set[str], keys: tuple[str, ...]) -> bool:
    if not isinstance(item, dict):
        return False
    return any(
        _spellings([item.get(key)]) & ids for key in keys if item.get(key) is not None
    )


def unit_ids_for_users(project_id, user_ids) -> list[str]:
    """The units the project read for these end users, tombstoned ones
    included, newest first."""
    from tracer.models.topics import TopicSessionFact

    users = [str(user).strip() for user in user_ids or () if str(user or "").strip()]
    if not users:
        return []
    rows = (
        TopicSessionFact._base_manager.filter(project_id=project_id, user_id__in=users)
        .order_by("-started_at")
        .values_list("unit_id", flat=True)
    )
    return list(dict.fromkeys(str(value) for value in rows))


def example_text(quote) -> str:
    """A suggestion's quote as the topic it is accepted as keeps it among its
    examples: one line, short."""
    text = quote.get("quote") if isinstance(quote, dict) else quote
    return " ".join(str(text or "").split())[:EXAMPLE_CHARS]


def _scrub_examples(project_id, review_id, gone: set[str]) -> int:
    """Drops from the topics made by accepting a suggestion the examples
    with these words, copied from quotes it no longer has. The copies name no
    session, but such a topic names its suggestion, and nobody types examples
    into it."""
    from tracer.models.topics import Topic, TopicOrigin

    changed = 0
    topics = Topic._base_manager.filter(
        project_id=project_id,
        origin=TopicOrigin.REVIEW,
        origin_ref__review_id=str(review_id),
    )
    for pk, examples in topics.order_by("pk").values_list("pk", "examples"):
        examples = examples if isinstance(examples, list) else []
        kept = [example for example in examples if example not in gone]
        if len(kept) != len(examples):
            changed += Topic._base_manager.filter(pk=pk).update(examples=kept)
    return changed


def _scrub_review_quotes(project_id, ids: set[str]) -> int:
    from tracer.models.topics import ProjectDeleted, TopicReviewItem

    pending = []
    rows = (
        TopicReviewItem._base_manager.filter(project_id=project_id)
        .exclude(quotes=[])
        .order_by("pk")
        .values_list("pk", "quotes")
    )
    for pk, quotes in rows.iterator(chunk_size=CHUNK):
        quotes = quotes if isinstance(quotes, list) else []
        kept = [quote for quote in quotes if not _cites(quote, ids, _REVIEW_KEYS)]
        if len(kept) != len(quotes):
            cited = [quote for quote in quotes if _cites(quote, ids, _REVIEW_KEYS)]
            # Words another session's quote still says stay an example.
            gone = {example_text(quote) for quote in cited}
            gone -= {example_text(quote) for quote in kept}
            pending.append((pk, kept, gone))
    changed = 0
    for start in range(0, len(pending), CHUNK):
        try:
            with transaction.atomic():
                for pk, kept, gone in pending[start : start + CHUNK]:
                    # The guarded queryset locks the project as its deletion
                    # does, so quotes cleared by a deletion never come back.
                    changed += TopicReviewItem.no_workspace_objects.filter(
                        pk=pk
                    ).update(quotes=kept)
                    # With the quotes, which are what the copies are known by.
                    changed += _scrub_examples(project_id, pk, gone)
        except ProjectDeleted:
            # Deleting the project already cleared every quote it held.
            break
    return changed


def _scrub_root_cause(project_id, ids: set[str]) -> int:
    from tracer.models.topics import Topic

    pending = []
    rows = (
        Topic._base_manager.filter(project_id=project_id)
        .exclude(root_cause={})
        .order_by("pk")
        .values_list("pk", "root_cause")
    )
    for pk, cause in rows.iterator(chunk_size=CHUNK):
        if not isinstance(cause, dict):
            continue
        evidence = cause.get("evidence")
        if not isinstance(evidence, list):
            continue
        kept = [item for item in evidence if not _cites(item, ids, _EVIDENCE_KEYS)]
        if len(kept) != len(evidence):
            pending.append((pk, {**cause, "evidence": kept}))
    changed = 0
    for start in range(0, len(pending), CHUNK):
        with transaction.atomic():
            for pk, cause in pending[start : start + CHUNK]:
                changed += Topic.no_workspace_objects.filter(pk=pk).update(
                    root_cause=cause
                )
    return changed


def scrub_quotes(project_id, unit_ids) -> int:
    """Drops the review quotes and root-cause evidence of the project that
    cite these units (any spelling of their ids), and the examples an
    accepted topic copied from those quotes. Returns the rows changed."""
    ids = _spellings(unit_ids)
    if not ids:
        return 0
    return _scrub_review_quotes(project_id, ids) + _scrub_root_cause(project_id, ids)


def erase_for_request(project_id, unit_ids) -> int:
    """Removes for good every Topics row read from these sessions or traces,
    under every spelling of their ids (dashed, hex, and a session's merged
    ids), and the quotes citing them. Returns the rows removed or changed."""
    from tracer.services.analysis_retention import equivalent_session_ids
    from tracer.services.topics import store

    ids = _spellings(unit_ids)
    if not ids:
        return 0
    try:
        ids |= equivalent_session_ids(ids)
    except Exception:  # noqa: BLE001 - the given spellings are still erased
        # Without the remap metadata only the given spellings are covered.
        logger.warning(
            "topics_erasure_identity_unavailable", project_id=str(project_id)
        )
    with transaction.atomic():
        erased = store.erase_units(str(project_id), sorted(ids))
        erased += scrub_quotes(project_id, ids)
    return erased
