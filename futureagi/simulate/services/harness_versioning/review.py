"""The review of a draft: every change the open drafts make, the decision taken on each, and the checks a reviewed
draft passes before Validate or Save.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.draft_pieces import (
    DRAFT_PIECES,
    draft_changed,
    draft_content,
    open_draft,
    piece_files,
    prepare_tree,
    reading_once,
    version_error,
)
from simulate.services.harness_versioning.references import affects, depends_on
from simulate.services.harness_versioning.review_compose import (
    ReviewRefused,
    compose_accepted,
    review_digest,
)
from simulate.services.harness_versioning.review_items import (
    INDEX_ENTRY,
    ChangeSource,
    Decision,
    ReviewChange,
    SavedChange,
    SourceChange,
    compute_changes,
    graded,
    index_in_step,
    index_mismatch,
    item_index,
)
from simulate.services.hosted_harness import HostedHarnessError

DECISIONS = ("accepted", "rejected")
# Bound how long record_decisions waits on draft row locks (and its DB-only merge
# transaction) so contention fails fast with 409 draft_busy instead of blocking until
# the front proxy times out.
DECISION_LOCK_TIMEOUT_MS = 5_000
DECISION_STATEMENT_TIMEOUT_MS = 10_000


class RecordedDecision(TypedDict):
    """A decision as a draft keeps it: only while the item is still at `draft_digest` does it hold."""

    decision: Decision
    draft_digest: str | None


class DecisionRequest(TypedDict, total=False):
    """One decision a person sends: on one change (`id`), a whole `kind`, or every `remaining` one."""

    id: str
    kind: str
    remaining: bool
    decision: str


class DraftRef(TypedDict):
    id: str
    revision: int
    parent_id: str


class ReviewCounts(TypedDict):
    total: int
    accepted: int
    rejected: int
    undecided: int


class DraftReview(TypedDict):
    """Every change the open drafts make, with the decisions, and what Validate and Save check it against."""

    drafts: dict[str, DraftRef]
    changes: list[ReviewChange]
    counts: ReviewCounts
    review_digest: str
    can_save: bool


def _decisions(draft: Any) -> dict[str, RecordedDecision]:
    """The decisions a draft keeps, each read into its shape; an entry that is not one is left out."""
    found = ((draft.documents or {}).get("review") or {}).get("decisions")
    return {
        str(item_id): RecordedDecision(
            decision=entry["decision"], draft_digest=entry.get("draft_digest")
        )
        for item_id, entry in (found.items() if isinstance(found, Mapping) else ())
        if isinstance(entry, Mapping) and entry.get("decision") in DECISIONS
    }


def decisions_digest(drafts: Mapping[str, Any]) -> str:
    """A digest of the decisions the open drafts keep, by piece: what moves a review without moving a draft revision."""
    import hashlib
    import json

    kept = {piece: _decisions(draft) for piece, draft in drafts.items()}
    return (
        "sha256:"
        + hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()
    )


def any_decision(environment: Any) -> bool:
    """Whether anyone decided a change on the environment's open drafts."""
    return any(
        _decisions(draft)
        for draft in (open_draft(environment, piece) for piece in DRAFT_PIECES)
        if draft is not None
    )


def held_decisions(
    draft: Any, files: Mapping[str, bytes]
) -> dict[str, Literal["accepted", "rejected"]]:
    """The decisions on a draft that still hold, by item: each only while its item is as it was when decided. A
    decision on removing an item (taken with no draft content) holds while the draft still leaves it out."""
    items = item_index(files)
    return {
        item_id: entry["decision"]
        for item_id, entry in _decisions(draft).items()
        if (
            entry.get("draft_digest") == items[item_id].digest
            if item_id in items
            else entry.get("draft_digest") is None
        )
    }


def draft_files(environment: Any, piece: str, draft: Any) -> dict[str, bytes]:
    """A draft's files as a Save would store them: a suite draft written before draft writes kept the suite index in
    step with each scenario's own file is read in step, so it reviews and saves like any other draft."""
    files = piece_files(environment, piece, draft)
    return index_in_step(files) if piece == "suite" else files


def heal_suite_index(locked: Any) -> None:
    """Store the open suite draft in step with its scenarios' own files when it is not, inside the caller's transaction,
    so what Validate and Save build from is what the review showed. The draft's revision and documents stay."""
    draft = open_draft(locked, "suite", lock=True)
    if draft is None:
        return
    files = piece_files(locked, "suite", draft)
    healed = index_in_step(files)
    if healed == files:
        return
    environment_side = open_draft(locked, "environment") or locked.environment_version
    _, prepared = prepare_tree(
        locked, {**healed, **piece_files(locked, "environment", environment_side)}
    )
    archives.put_archive(prepared.suite_key, prepared.suite_body)
    values = draft_content(
        locked, "suite", prepared, origin=draft.origin, default=draft.parent
    )
    values["documents"] = {**(draft.documents or {}), **values["documents"]}
    for name, value in values.items():
        setattr(draft, name, value)
    draft.save()


_SOURCE_MANIFEST = "sources/manifest.json"


def _source_changes(
    environment: Any, before: Mapping[str, bytes], after: Mapping[str, bytes]
) -> list[SourceChange]:
    """What adding or removing uploaded sources means, read from their accepted reviews."""
    from simulate.services.harness_source_summary import accepted_sources, manifest_of

    old_manifest, new_manifest = manifest_of(before), manifest_of(after)
    old = [one["source_id"] for one in old_manifest.get("sources") or []]
    new = [one["source_id"] for one in new_manifest.get("sources") or []]
    actions: dict[str, Literal["added", "removed"]] = {
        **{sid: "removed" for sid in old if sid not in new},
        **{sid: "added" for sid in new if sid not in old},
    }
    if not actions:
        return []
    found = accepted_sources(environment, old_manifest, new_manifest)
    out: list[SourceChange] = []
    for sid, action in actions.items():
        source = found.get(sid) or {}
        role = (source.get("pin") or {}).get("role")
        out.append(
            SourceChange(
                source_id=sid,
                action=action,
                filename=source.get("filename") or "",
                role=role,
                rows=source.get("row_count") if role == "seed_records" else None,
                rules=[
                    source["rule_titles"][rule_id]
                    for rule_id in source.get("accepted_rule_ids", [])
                    if rule_id in source.get("rule_titles", {})
                ],
            )
        )
    return out


def _source_summary_line(changes: list[SourceChange]) -> str:
    """ "Add sources: a.pdf · Remove sources: b.csv"."""
    return " · ".join(
        f"{verb} sources: {', '.join(one['filename'] or 'a source' for one in changes if one['action'] == action)}"
        for action, verb in (("added", "Add"), ("removed", "Remove"))
        if any(one["action"] == action for one in changes)
    )


def _piece_changes(environment: Any, piece: str, draft: Any) -> list[ReviewChange]:

    before = piece_files(environment, piece, draft.parent) if draft.parent_id else {}
    after = draft_files(environment, piece, draft)
    changes = compute_changes(before, after)
    for change in changes:
        change["piece"] = piece
        if change["key"] == _SOURCE_MANIFEST and (
            described := _source_changes(environment, before, after)
        ):
            change["source_changes"] = described
            change["summary"] = _source_summary_line(described)
    return changes


def _scenarios(environment: Any, *, base: bool = False) -> dict[str, dict[str, Any]]:
    """The scenarios by key, as the drafts would leave them (the suite draft, else the saved suite), or with ``base``
    as the saved suite has them."""

    draft = open_draft(environment, "suite")
    # A suite draft started from a default that has since moved is not what a Save would carry; read the saved suite.
    parent_id = getattr(draft, "parent_id", None)
    if parent_id and parent_id != environment.suite_version_id:
        draft = None
    if base:
        version = (draft.parent if draft is not None and draft.parent_id else None) or (
            environment.suite_version if draft is None else None
        )
    else:
        version = draft or environment.suite_version
    if version is None:
        return {}
    files = (
        draft_files(environment, "suite", version)
        if not base and draft is not None
        else piece_files(environment, "suite", version)
    )
    return {
        item.key: item.value
        for item in item_index(files).values()
        if item.kind == "scenario"
    }


def _saved_actors(environment: Any) -> dict[str, dict[str, Any]]:
    """The actors by id, as the saved environment version (the open draft's parent) has them."""
    draft = open_draft(environment, "environment")
    version = (
        draft.parent if draft is not None and draft.parent_id else None
    ) or environment.environment_version
    if version is None:
        return {}
    return {
        item.key: item.value
        for item in item_index(
            piece_files(environment, "environment", version)
        ).values()
        if item.kind == "actor" and isinstance(item.value, dict)
    }


def _restore_summary(environment: Any, change: ReviewChange) -> str | None:
    """How an added scenario that restores a removed one under its own key reads: "Restore scenario X", with the fields
    that differ from what it was when removed ("with changes: tests"). None for any other change, and for a
    restore naming a key this environment never removed, which is a new case."""
    from simulate.models import HarnessSuiteMember, HostedHarnessScenario
    from simulate.services.harness_scenarios import restores_own_key
    from simulate.services.harness_versioning.versions import (
        MEMBER_FIELDS,
        _member_content,
    )

    if (
        change["kind"] != "scenario"
        or change["action"] != "added"
        or not change["patch"]
    ):
        return None
    value = change["patch"][0].get("value")
    if not isinstance(value, dict):
        return None
    document = {
        **(value.get(INDEX_ENTRY) or {}),
        **{name: one for name, one in value.items() if not name.startswith("_")},
    }
    if not restores_own_key(document):
        return None
    held = HarnessSuiteMember.no_workspace_objects.filter(
        scenario__in=HostedHarnessScenario.all_objects.filter(
            job=environment, deleted=True, scenario_key=document["scenario_key"]
        )
    ).order_by("-suite_version__created_at")
    # The version it names when it names one of this environment's, else the last that held it.
    named = str(document["restored_from"].get("suite_version") or "")
    removed = (
        next(
            (
                content
                for suite, content in held.values_list("suite_version_id", "content")
                if not named or str(suite) == named
            ),
            None,
        )
        or held.values_list("content", flat=True).first()
    )
    if removed is None:
        return None
    now = _member_content(document)
    changed = [
        field for field in MEMBER_FIELDS if (removed or {}).get(field) != now.get(field)
    ]
    return f"Restore scenario {change['key']}" + (
        f" with changes: {', '.join(changed)}" if changed else ""
    )


def draft_review(environment: Any) -> DraftReview:
    """Every change the open drafts make, each with the decision taken on it.

    A decision holds only for the content it was taken on: once the draft changes that item again, the item is
    undecided until someone decides it again.
    """
    with reading_once():
        drafts: dict[str, DraftRef] = {}
        changes: list[ReviewChange] = []
        decided: dict[str, str] = {}
        defaults: list[str] = []
        for piece in DRAFT_PIECES:
            draft = open_draft(environment, piece)
            if draft is None:
                continue
            drafts[piece] = DraftRef(
                id=str(draft.id),
                revision=draft.revision,
                parent_id=str(draft.parent_id or ""),
            )
            defaults.append(str(getattr(draft.parent, "hash", "") or ""))
            recorded = _decisions(draft)
            sources: dict[str, list[ChangeSource]] = (draft.documents or {}).get(
                "provenance"
            ) or {}
            for change in _piece_changes(environment, piece, draft):
                change["sources"] = list(reversed(sources.get(change["id"]) or []))
                entry = recorded.get(change["id"])
                decision = (
                    entry["decision"]
                    if entry is not None
                    and entry.get("draft_digest") == change["draft_digest"]
                    else None
                )
                change["decision"] = decision
                if decision:
                    decided[change["id"]] = decision
                changes.append(change)
        scenarios = _scenarios(environment)
        base = _scenarios(environment, base=True)
        actors = (
            _saved_actors(environment)
            if any(one["kind"] == "tool" for one in changes)
            else {}
        )
        for change in changes:
            change["affects"] = affects(change, scenarios, base, actors)
            change["depends_on"] = depends_on(
                change, changes, scenarios, base, base_actors=actors
            )
            change["graded"] = graded(change)
            named = change["affects"]
            # Every scenario, as the draft leaves it and as the saved suite has it, so one the draft renames or removes is
            # still listed.
            touched = (
                sorted(set(scenarios) | set(base)) if isinstance(named, str) else named
            )
            change["revalidate"] = touched if change["graded"] else []
            restored = _restore_summary(environment, change)
            if restored:
                change["summary"] = restored
        accepted = sum(one["decision"] == "accepted" for one in changes)
        rejected = sum(one["decision"] == "rejected" for one in changes)
        counts = ReviewCounts(
            total=len(changes),
            accepted=accepted,
            rejected=rejected,
            undecided=len(changes) - accepted - rejected,
        )
        return DraftReview(
            drafts=drafts,
            changes=changes,
            counts=counts,
            review_digest=review_digest("|".join(defaults), changes, decided),
            can_save=bool(changes) and counts["undecided"] == 0,
        )


def _is_lock_not_available(exc: BaseException | None) -> bool:
    """Whether a Django OperationalError wraps PostgreSQL 55P03 (lock_timeout)."""
    import psycopg.errors

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, psycopg.errors.LockNotAvailable):
            return True
        if getattr(exc, "sqlstate", None) == "55P03":
            return True
        exc = exc.__cause__
    return False


def _resolve_decision_targets(
    decisions: list[DecisionRequest],
    changes: list[ReviewChange],
) -> list[tuple[Decision, bool, list[ReviewChange]]]:
    """Validate every decision selector and resolve it to the changes it applies to."""
    by_id = {change["id"]: change for change in changes}
    resolved: list[tuple[Decision, bool, list[ReviewChange]]] = []
    for item in decisions:
        decision = item.get("decision")
        if decision not in DECISIONS:
            raise version_error(
                "decision_invalid", "A decision is accepted or rejected", 400
            )
        if [
            bool(item.get("id")),
            bool(item.get("kind")),
            item.get("remaining") is True,
        ].count(True) != 1:
            raise version_error(
                "decision_selector_invalid",
                "Name one change, one kind, or every remaining change",
                400,
            )
        if item.get("id"):
            if item["id"] not in by_id:
                raise version_error(
                    "change_not_found",
                    "That change is not in the draft any more",
                    404,
                    id=item["id"],
                )
            targets = [by_id[item["id"]]]
        elif item.get("kind"):
            targets = [change for change in changes if change["kind"] == item["kind"]]
        else:
            targets = changes
        resolved.append(
            (
                "accepted" if decision == "accepted" else "rejected",
                bool(item.get("remaining")),
                targets,
            )
        )
    return resolved


def record_decisions(
    environment: Any,
    decisions: list[DecisionRequest],
    *,
    expected_revisions: dict[str, int],
    user: Any,
) -> DraftReview:
    """Store accept or reject on changes, by id, by kind, or for every remaining one, and return the review.

    A decision is kept with the content it was taken on. A draft that moved since the person looked refuses the
    whole request (`draft_changed`), so nobody decides on content they did not see.
    """
    from django.db import OperationalError, transaction

    from tfc.temporal.common.db_limits import local_limits

    with reading_once():
        # Read storage and diff unlocked; row locks are held only for the DB merge below.
        seen = {
            piece: draft
            for piece in DRAFT_PIECES
            if (draft := open_draft(environment, piece)) is not None
        }
        if not seen:
            raise version_error("draft_not_found", "No unsaved changes", 404)
        for piece, draft in seen.items():
            if expected_revisions.get(piece) != draft.revision:
                raise draft_changed(piece=piece)
        changes = [
            change
            for piece, draft in seen.items()
            for change in _piece_changes(environment, piece, draft)
        ]
        resolved = _resolve_decision_targets(decisions, changes)
        seen_identity = {
            piece: (draft.id, draft.revision) for piece, draft in seen.items()
        }

        try:
            with (
                transaction.atomic(),
                local_limits(
                    statement_ms=DECISION_STATEMENT_TIMEOUT_MS,
                    lock_ms=DECISION_LOCK_TIMEOUT_MS,
                ),
            ):
                locked = {
                    piece: draft
                    for piece in DRAFT_PIECES
                    if (draft := open_draft(environment, piece, lock=True)) is not None
                }
                locked_identity = {
                    piece: (draft.id, draft.revision) for piece, draft in locked.items()
                }
                if locked_identity != seen_identity:
                    moved = next(
                        (
                            piece
                            for piece in DRAFT_PIECES
                            if locked_identity.get(piece) != seen_identity.get(piece)
                        ),
                        None,
                    )
                    raise draft_changed(**({"piece": moved} if moved else {}))

                for decision, only_remaining, targets in resolved:
                    for change in targets:
                        draft = locked[change["piece"]]
                        # Merge into the locked row's documents so concurrent decisions are kept.
                        recorded = _decisions(draft)
                        if (
                            only_remaining
                            and change["id"] in recorded
                            and recorded[change["id"]].get("draft_digest")
                            == change["draft_digest"]
                        ):
                            continue
                        recorded[change["id"]] = RecordedDecision(
                            decision=decision,
                            draft_digest=change["draft_digest"],
                        )
                        review = {
                            **((draft.documents or {}).get("review") or {}),
                            "decisions": recorded,
                        }
                        draft.documents = {**(draft.documents or {}), "review": review}
                for draft in locked.values():
                    draft.last_edited_by = user
                    draft.save(
                        update_fields=["documents", "last_edited_by", "updated_at"]
                    )
        except OperationalError as exc:
            if _is_lock_not_available(exc):
                raise version_error(
                    "draft_busy",
                    "These changes are being edited right now. Try again in a moment.",
                    409,
                ) from exc
            raise

        return draft_review(environment)


def review_in_progress() -> HostedHarnessError:
    return version_error(
        "review_in_progress",
        "Some changes are already accepted or rejected, so finish deciding them in View changes, then Validate.",
        409,
    )


def review_stale() -> HostedHarnessError:

    return version_error(
        "review_stale",
        "The changes moved since you reviewed them; review them again",
        409,
    )


def _index_mismatches(environment: Any, changes: list[ReviewChange]) -> list[str]:
    """The scenario changes about to be saved whose suite index entry disagrees with their scenario document."""
    draft = open_draft(environment, "suite")
    if draft is None:
        return []
    items = item_index(draft_files(environment, "suite", draft))
    return [
        one["id"]
        for one in changes
        if one["kind"] == "scenario"
        and one["action"] != "removed"
        and one["decision"] != "rejected"
        and one["id"] in items
        and index_mismatch(items[one["id"]].value)
    ]


def check_review(
    review: DraftReview,
    expected_review_digest: str | None,
    *,
    digest_required: bool,
    environment: Any = None,
) -> None:
    """Refuse a review that cannot be saved as decided. A scenario saved with a suite index entry its own document
    disagrees with is refused. Once any change is decided: the digest the person saw must be current (required when
    ``digest_required``), no change may be left undecided, and no accepted change may need a rejected one."""

    changes = review["changes"]
    decided = any(one["decision"] for one in changes)
    if decided and digest_required and not expected_review_digest:
        # No digest: from outside a review still being decided, say so; with every change decided, the page has not
        # read the review it acts on, so it is read again.
        if any(not one["decision"] for one in changes):
            raise review_in_progress()
        raise review_stale()
    if expected_review_digest and expected_review_digest != review["review_digest"]:
        raise review_stale()
    if environment is not None and (
        mismatched := _index_mismatches(environment, changes)
    ):
        raise version_error(
            "scenario_index_mismatch",
            "A scenario's suite entry differs from the scenario itself; rebuild the suite",
            409,
            changes=mismatched,
        )
    if not decided:
        return
    refused = {one["id"] for one in changes if one["decision"] == "rejected"}
    needs = [
        (one["id"], other)
        for one in changes
        if one["decision"] == "accepted"
        for other in one.get("depends_on") or []
        if other in refused
    ]
    if needs:
        raise version_error(
            "change_depends_on_rejected",
            "An accepted change needs one you rejected; accept both or reject both",
            409,
            pairs=[{"change": change, "needs": other} for change, other in needs],
        )
    if undecided := [one["id"] for one in changes if not one["decision"]]:
        raise version_error(
            "review_undecided",
            "Every change needs a decision before Save.",
            409,
            changes=undecided,
        )


def review_changes(review: DraftReview, piece: str) -> list[SavedChange]:
    """What the person decided on one piece's changes, kept with the version it becomes, so its summary, its proofs
    and the run warning follow the approved changes. A change saved with nothing decided is saved as it stands, so it
    reads as accepted."""
    return [
        SavedChange(
            id=one["id"],
            kind=one["kind"],
            key=one["key"],
            action=one["action"],
            summary=one["summary"],
            decision=one["decision"] or "accepted",
            affects=one["affects"],
            graded=one["graded"],
            revalidate=one["revalidate"],
        )
        for one in review["changes"]
        if one["piece"] == piece
    ]


def composed_files(
    locked: Any, piece: str, draft: Any, review: DraftReview
) -> dict[str, bytes]:
    """A drafted piece's files with exactly the accepted changes: the saved version plus those changes when any of
    the piece's changes was rejected, else the draft's own files."""

    changes = [one for one in review["changes"] if one["piece"] == piece]
    if not any(one["decision"] == "rejected" for one in changes):
        return piece_files(locked, piece, draft)
    decisions = {
        one["id"]: one["decision"] for one in review["changes"] if one["decision"]
    }
    try:
        return compose_accepted(
            piece_files(locked, piece, draft.parent) if draft.parent_id else {},
            piece_files(locked, piece, draft),
            changes,
            decisions,
        )
    except ReviewRefused as refused:
        raise version_error(
            refused.code, str(refused), 409, changes=refused.changes
        ) from refused


def apply_review(
    locked: Any, pieces: set[str], *, expected_review_digest: str | None
) -> None:
    """Before a Save that cannot be validated makes drafts live: when the person decided any change, rewrite each
    draft with a rejected change as the saved version plus exactly the accepted changes, inside the Save's
    transaction. With no decision at all, Save keeps today's behaviour (the whole draft).
    """

    heal_suite_index(locked)
    review = draft_review(locked)
    check_review(
        review, expected_review_digest, digest_required=False, environment=locked
    )
    if not any(one["decision"] for one in review["changes"]):
        return
    rejected = {
        one["piece"] for one in review["changes"] if one["decision"] == "rejected"
    }
    for piece in sorted(pieces):
        draft = open_draft(locked, piece, lock=True)
        assert draft is not None  # every piece Save writes has its open draft
        kept = {
            "review": (draft.documents or {}).get("review"),
            "review_changes": review_changes(review, piece),
        }
        if piece not in rejected:
            draft.documents = {**(draft.documents or {}), **kept}
            draft.save(update_fields=["documents", "updated_at"])
            continue
        composed = composed_files(locked, piece, draft, review)
        other = "suite" if piece == "environment" else "environment"
        other_version = open_draft(locked, other) or getattr(locked, f"{other}_version")
        _, prepared = prepare_tree(
            locked, {**composed, **piece_files(locked, other, other_version)}
        )
        archives.put_archive(
            *(
                (prepared.environment_key, prepared.environment_body)
                if piece == "environment"
                else (prepared.suite_key, prepared.suite_body)
            )
        )
        values = draft_content(
            locked, piece, prepared, origin=draft.origin, default=draft.parent
        )
        values["documents"].update(kept)
        for name, value in values.items():
            setattr(draft, name, value)
        draft.save()
