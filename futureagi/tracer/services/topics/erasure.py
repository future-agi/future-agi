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


def _listed(items) -> list:
    return items if isinstance(items, list) else []


def _uncited(items, ids: set[str], keys: tuple[str, ...]) -> list:
    """The stored quotes that cite none of these units."""
    return [item for item in _listed(items) if not _cites(item, ids, keys)]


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


def _citing_review_items(project_id, ids: set[str], among=None) -> list[tuple]:
    """The review items (``among`` these, when given) that cite these units,
    each with the quotes that stay and the words that no quote of it says any
    more, as ``example_text`` has them."""
    from tracer.models.topics import TopicReviewItem

    items = TopicReviewItem._base_manager.filter(project_id=project_id)
    if among is not None:
        items = items.filter(pk__in=among)
    citing = []
    rows = items.exclude(quotes=[]).order_by("pk").values_list("pk", "quotes")
    for pk, quotes in rows.iterator(chunk_size=CHUNK):
        kept = _uncited(quotes, ids, _REVIEW_KEYS)
        if len(kept) == len(_listed(quotes)):
            continue
        # Words another session's quote still says stay an example.
        gone = {example_text(quote) for quote in _listed(quotes)}
        gone -= {example_text(quote) for quote in kept}
        citing.append((pk, kept, gone))
    return citing


def _copying_topics(project_id, gone: dict[str, set[str]]) -> list[tuple]:
    """The topics made by accepting one of these suggestions that hold an
    example with the words it no longer has, copied from its quotes, each with
    the examples that stay. The copies name no session, but such a topic names
    its suggestion, and nobody types examples into it."""
    from tracer.models.topics import Topic, TopicOrigin

    topics = Topic._base_manager.filter(
        project_id=project_id,
        origin=TopicOrigin.REVIEW,
        origin_ref__review_id__in=list(gone),
    )
    copying = []
    rows = topics.order_by("pk").values_list("pk", "origin_ref__review_id", "examples")
    for pk, review_id, examples in rows:
        examples = _listed(examples)
        kept = [example for example in examples if example not in gone[review_id]]
        if len(kept) != len(examples):
            copying.append((pk, kept))
    return copying


def _scrub_review_quotes(project_id, ids: set[str]) -> int:
    from tracer.models.topics import ProjectDeleted, Topic, TopicReviewItem
    from tracer.services.topics import store

    pending = [pk for pk, *_ in _citing_review_items(project_id, ids)]
    changed = 0
    for start in range(0, len(pending), CHUNK):
        chunk = pending[start : start + CHUNK]
        try:
            with transaction.atomic():
                # The nightly run refreshes quotes under this lock: read
                # again under it, so what it wrote since is not undone.
                store.lock_project(project_id)
                gone: dict[str, set[str]] = {}
                for pk, kept, words in _citing_review_items(project_id, ids, chunk):
                    # The guarded queryset locks the project as its deletion
                    # does, so quotes cleared by a deletion never come back.
                    changed += TopicReviewItem.no_workspace_objects.filter(
                        pk=pk
                    ).update(quotes=kept)
                    gone[str(pk)] = words
                # With the quotes, which are what the copies are known by.
                for pk, kept in _copying_topics(project_id, gone):
                    changed += Topic._base_manager.filter(pk=pk).update(examples=kept)
        except ProjectDeleted:
            # Deleting the project already cleared every quote it held.
            break
    return changed


def _citing_root_causes(project_id, ids: set[str], among=None) -> list[tuple]:
    """The topics (``among`` these, when given) whose root cause cites these
    units, each with the root cause that stays."""
    from tracer.models.topics import Topic

    topics = Topic._base_manager.filter(project_id=project_id)
    if among is not None:
        topics = topics.filter(pk__in=among)
    citing = []
    rows = topics.exclude(root_cause={}).order_by("pk").values_list("pk", "root_cause")
    for pk, cause in rows.iterator(chunk_size=CHUNK):
        evidence = _listed(cause.get("evidence")) if isinstance(cause, dict) else []
        kept = _uncited(evidence, ids, _EVIDENCE_KEYS)
        if len(kept) != len(evidence):
            citing.append((pk, {**cause, "evidence": kept}))
    return citing


def _scrub_root_cause(project_id, ids: set[str]) -> int:
    from tracer.models.topics import Topic
    from tracer.services.topics import store

    pending = [pk for pk, _ in _citing_root_causes(project_id, ids)]
    changed = 0
    for start in range(0, len(pending), CHUNK):
        chunk = pending[start : start + CHUNK]
        with transaction.atomic():
            # Read again under the lock a new root cause is saved under.
            store.lock_project(project_id)
            for pk, cause in _citing_root_causes(project_id, ids, chunk):
                changed += Topic.no_workspace_objects.filter(pk=pk).update(
                    root_cause=cause
                )
    return changed


def count_quotes(project_id, unit_ids) -> int:
    """How many rows ``scrub_quotes`` would change, the accepted topics' copied
    examples among them. Changes nothing and takes no lock."""
    ids = _spellings(unit_ids)
    if not ids:
        return 0
    items = _citing_review_items(project_id, ids)
    gone = {str(pk): words for pk, _, words in items}
    return (
        len(items)
        + len(_copying_topics(project_id, gone))
        + len(_citing_root_causes(project_id, ids))
    )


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
