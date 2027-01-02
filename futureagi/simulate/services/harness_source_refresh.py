"""Refreshing an accepted Knowledge Base source whose file was uploaded again.

A Knowledge Base file never changes in place: it is deleted and a file with the same name
is uploaded. Such a file is the source's upstream change. The person reviews it unit by
unit (a PDF page, or a paragraph of a text file) and the ticked units are accepted through
the environment source-review lifecycle, then saved as new versions.
"""

from __future__ import annotations

import base64
import dataclasses
import difflib
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any

import structlog
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q

from model_hub.models.choices import StatusType
from model_hub.services.document_text import (
    DocumentTextError,
    extract_document_text,
    normalize_document_text,
)
from model_hub.services.kb_snapshot import CapturedKnowledgeBaseSource
from simulate.models import HarnessSourceReview
from simulate.services import harness_sources as sources
from simulate.services.harness_source_citations import _locations
from simulate.services.harness_source_preview import STATEMENT_PREVIEW_LIMIT
from simulate.services.harness_source_summary import _kb_scope_filter, source_summary
from simulate.services.harness_versioning import drafts, versions
from simulate.services.harness_versioning.diffs import scenario_key
from simulate.services.harness_versioning.draft_pieces import piece_model
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

DRAFT_OPEN = "draft_open"
SAME = "same"
DIFFERENT = "different"
# The bytes under a Knowledge Base file id are written once, so a verdict never goes stale.
_VERDICT_TTL_SECONDS = 90 * 24 * 60 * 60
_ID_LENGTH = 24
State = HarnessSourceReview.State


def _verdict_key(pinned_file_id: str, upstream_file_id: str) -> str:
    return f"harness-source-refresh:verdict:{pinned_file_id}:{upstream_file_id}"


def _draft_hold(environment) -> str | None:
    """Any open draft, environment or suite, holds a refresh until it is saved or discarded."""
    refs = drafts.draft_refs(environment)
    return DRAFT_OPEN if any(ref != drafts.NO_DRAFT for ref in refs.values()) else None


def upstream_changes(environment, rows: list[dict], scope: dict) -> dict[str, dict]:
    """``changed_upstream`` for each summary row whose Knowledge Base file was uploaded again.

    Changed means: the Knowledge Base that held the pinned file now holds a different
    Completed, non-deleted file with the pinned file's name. Never reads object storage;
    a file found to hold the same content (by the changes read) is not flagged.
    """
    from model_hub.models.develop_dataset import KnowledgeBaseFile

    pinned = {
        row["source_id"]: (str(origin["kb_id"]), str(origin["file_id"]))
        for row in rows
        if (origin := row.get("origin") or {}).get("kind") == "knowledge_base"
        and origin.get("kb_id")
        and origin.get("file_id")
    }
    if not pinned:
        return {}
    kb_filter = _kb_scope_filter(scope)
    if kb_filter is None:
        return {}
    kbs = KnowledgeBaseFile.no_workspace_objects.filter(
        kb_filter, organization_id=scope["organization_id"], deleted=False
    )
    kb_ids = {kb for kb, _ in pinned.values()}
    # The pinned file is soft-deleted once replaced, so its name is read through the join.
    names: dict[tuple[str, str], str] = {
        (str(kb_pk), str(file_pk)): file_name
        for kb_pk, file_pk, file_name in kbs.filter(
            pk__in=kb_ids, files__id__in={file_id for _, file_id in pinned.values()}
        ).values_list("id", "files__id", "files__name")
    }
    if not names:
        return {}
    pinned_files = set(pinned.values())
    newest: dict[tuple[str, str], tuple[str, Any]] = {}
    for kb_pk, file_pk, file_name, created_at in kbs.filter(
        pk__in=kb_ids,
        files__name__in=set(names.values()),
        files__deleted=False,
        files__status=StatusType.COMPLETED.value,
    ).values_list("id", "files__id", "files__name", "files__created_at"):
        if (str(kb_pk), str(file_pk)) in pinned_files:
            continue
        key = (str(kb_pk), file_name)
        if key not in newest or created_at > newest[key][1]:
            newest[key] = (str(file_pk), created_at)
    found: dict[str, tuple[str, str, Any]] = {}
    for source_id, (kb, file_id) in pinned.items():
        name = names.get((kb, file_id))
        candidate = newest.get((kb, name)) if name is not None else None
        if candidate is not None:
            found[source_id] = (file_id, *candidate)
    if not found:
        return {}
    verdicts = cache.get_many(
        [_verdict_key(pin, upstream) for pin, upstream, _ in found.values()]
    )
    hold = _draft_hold(environment)
    return {
        source_id: {
            "upstream_file_id": upstream,
            "changed_at": changed_at,
            "review_hold": hold,
        }
        for source_id, (pin, upstream, changed_at) in found.items()
        if verdicts.get(_verdict_key(pin, upstream)) != SAME
    }


# --- copy units --------------------------------------------------------------------


def _unreadable() -> HostedHarnessError:
    return HostedHarnessError(
        "source_content_unavailable",
        "The source file could not be read.",
        status_code=409,
    )


def pdf_units(content: bytes) -> list[str]:
    """One unit per page, normalized as a PDF capture is; a page with no text is empty."""
    from pypdf import PdfReader

    try:
        pages = [
            page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages
        ]
    except Exception as exc:
        raise _unreadable() from exc
    units = []
    for text in pages:
        try:
            units.append(normalize_document_text(text.strip(), preserve_lines=True))
        except DocumentTextError:
            units.append("")
    return units


def text_units(text: str) -> list[str]:
    """One unit per blank-line paragraph."""
    return [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]


def _item_id(*parts: Any, seen: set[str]) -> str:
    body = json.dumps([*parts, len(seen)], sort_keys=True, default=str)
    base = hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode())
    identifier = base.hexdigest()[:_ID_LENGTH]
    if identifier in seen:
        # The same content twice in one file: the occurrence keeps the ids apart.
        identifier = hashlib.sha256(body.encode()).hexdigest()[:_ID_LENGTH]
    seen.add(identifier)
    return identifier


@dataclass
class Diff:
    changes: list[dict] = field(default_factory=list)
    stale: list[dict] = field(default_factory=list)
    # The merged copy, in order: ("equal", old index) or ("item", change id, old, new).
    slots: list[tuple] = field(default_factory=list)


def diff_units(
    old: list[str],
    new: list[str],
    *,
    upstream_file_id: str,
    paged: bool,
    citing: dict[int, list[dict]] | None = None,
) -> Diff:
    """Align the units by content; ``citing`` maps an old page to the scenarios citing it."""
    citing = citing or {}
    result = Diff()
    seen: set[str] = set()
    changed_pages: dict[int, dict] = {}
    stale_pages: list[int] = []

    def location(index: int) -> dict | None:
        return {"page": index + 1} if paged else None

    def add(kind: str, old_index: int | None, new_index: int | None) -> None:
        index = old_index if old_index is not None else new_index
        where = location(index) if index is not None else None
        before = old[old_index] if old_index is not None else None
        after = new[new_index] if new_index is not None else None
        item: dict[str, Any] = {
            "id": _item_id(upstream_file_id, kind, where, before, after, seen=seen),
            "kind": kind,
            "location": where,
            "before": before,
            "after": after,
            "scenarios": [],
        }
        result.changes.append(item)
        result.slots.append(("item", item["id"], old_index, new_index))
        if paged and old_index is not None:
            if kind == "changed":
                changed_pages[old_index + 1] = item
            elif kind == "removed":
                stale_pages.append(old_index + 1)

    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                result.slots.append(("equal", i1 + offset))
                # Citations are never renumbered, so a moved page leaves them pointing elsewhere.
                if paged and i1 != j1:
                    stale_pages.append(i1 + offset + 1)
            continue
        pairs = min(i2 - i1, j2 - j1) if tag == "replace" else 0
        for offset in range(pairs):
            add("changed", i1 + offset, j1 + offset)
        for offset in range(pairs, i2 - i1):
            add("removed", i1 + offset, None)
        for offset in range(pairs, j2 - j1):
            add("added", None, j1 + offset)

    stale_keys: set[str] = set()
    for page in sorted(stale_pages):
        for scenario in citing.get(page, []):
            if scenario["scenario_key"] in stale_keys:
                continue
            stale_keys.add(scenario["scenario_key"])
            where, before = {"page": page}, old[page - 1]
            result.stale.append(
                {
                    "id": _item_id(
                        upstream_file_id,
                        "stale",
                        scenario["scenario_key"],
                        where,
                        before,
                        seen=seen,
                    ),
                    **scenario,
                    "location": where,
                    "before": before,
                }
            )
    for page, item in changed_pages.items():
        item["scenarios"] = [
            one for one in citing.get(page, []) if one["scenario_key"] not in stale_keys
        ]
    return result


def merged_units(
    old: list[str], new: list[str], diff: Diff, ticked: set[str]
) -> list[str]:
    """The copy with each ticked change taken from the new file and the rest kept."""
    merged = []
    for slot in diff.slots:
        if slot[0] == "equal":
            merged.append(old[slot[1]])
            continue
        _, item_id, old_index, new_index = slot
        chosen = new_index if item_id in ticked else old_index
        if chosen is not None:
            merged.append((new if item_id in ticked else old)[chosen])
    return merged


# --- the pinned copy ---------------------------------------------------------------


@dataclass(frozen=True)
class Pinned:
    review: HarnessSourceReview
    source: dict
    origin: dict
    original: bytes

    @property
    def paged(self) -> bool:
        return PurePath(self.origin.get("original_name") or "").suffix.lower() == ".pdf"

    def units(self) -> list[str]:
        if self.paged:
            return pdf_units(self.original)
        return text_units(self.text())

    def text(self) -> str:
        try:
            if self.paged:
                return "\n\n".join(pdf_units(self.original))
            if self.origin.get("parsed_original"):
                return self.original.decode("utf-8")
            return extract_document_text(
                self.original, self.origin["original_name"], preserve_lines=True
            )
        except (DocumentTextError, UnicodeDecodeError) as exc:
            raise _unreadable() from exc


def pinned_copy(review: HarnessSourceReview, source_id: str) -> Pinned:
    """The source as its accepted review stored it: the old copy of a refresh."""
    artifact = sources.read_accepted_artifact(
        review.owner, review.accepted_artifact_digest
    )
    try:
        origin = next(o for o in artifact["origins"] if o["source_id"] == source_id)
        original = base64.b64decode(
            next(
                o["content_base64"]
                for o in artifact["originals"]
                if o["source_id"] == source_id
            )
        )
        source = next(
            s
            for s in review.preview.get("sources", [])
            if s["pin"]["source_id"] == source_id
        )
    except (ValueError, KeyError, TypeError, StopIteration):
        raise sources._snapshot_invalid() from None
    return Pinned(review=review, source=source, origin=origin, original=original)


# --- listing ---------------------------------------------------------------------


def _not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "source_not_found", "This source is not in the environment.", status_code=404
    )


def _citing(row: dict, source_id: str) -> dict[int, list[dict]]:
    """Old page → the scenarios citing it, from the summary row's ``used_by``."""
    citing: dict[int, list[dict]] = {}
    for usage in row.get("used_by") or []:
        entry = {
            "scenario_key": scenario_key(usage),
            "name": str(usage.get("name") or ""),
        }
        for location in _locations(usage):
            if location["source_id"] == source_id and "page" in location:
                pages = citing.setdefault(location["page"], [])
                if entry not in pages:
                    pages.append(entry)
    return citing


@dataclass
class Plan:
    row: dict
    upstream_file_id: str | None = None
    pinned: Pinned | None = None
    captured: CapturedKnowledgeBaseSource | None = None
    old: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)
    diff: Diff = field(default_factory=Diff)

    @property
    def partial_allowed(self) -> bool:
        return self.captured is not None and self.captured.media_type == "text/plain"


def _plan(request, environment, source_id: str, scope: dict) -> Plan:
    summary = source_summary(environment, reviewer_scope=scope)
    row = next(
        (one for one in summary["sources"] if one.get("source_id") == source_id), None
    )
    if row is None:
        raise _not_found()
    origin = row.get("origin") or {}
    if origin.get("kind") != "knowledge_base" or not row.get("review_id"):
        raise HostedHarnessError(
            "source_refresh_unsupported",
            "Only a Knowledge Base source can be refreshed.",
            status_code=422,
        )
    change = row.get("changed_upstream")
    plan = Plan(row=row)
    if not change:
        return plan
    review = (
        HarnessSourceReview.objects.select_related("owner")
        .filter(**scope, pk=row["review_id"], state=State.ACCEPTED)
        .first()
    )
    if review is None:
        raise _not_found()
    upstream = change["upstream_file_id"]
    pinned = pinned_copy(review, source_id)
    (captured,) = sources.capture_kb(
        request, {"kb_id": origin["kb_id"], "file_ids": [upstream]}
    )
    key = _verdict_key(origin["file_id"], upstream)
    if pinned.origin.get("original_sha256") == captured.origin["original_sha256"]:
        cache.set(key, SAME, _VERDICT_TTL_SECONDS)
        return plan
    old = pinned.units()
    new = (
        pdf_units(captured.content)
        if captured.media_type == "application/pdf"
        else text_units(captured.content.decode("utf-8"))
    )
    diff = diff_units(
        old,
        new,
        upstream_file_id=upstream,
        paged=pinned.paged,
        citing=_citing(row, source_id) if pinned.paged else None,
    )
    if not diff.changes and not diff.stale:
        # Same text in a different file: nothing to review, so it is not flagged again.
        cache.set(key, SAME, _VERDICT_TTL_SECONDS)
        return plan
    cache.set(key, DIFFERENT, _VERDICT_TTL_SECONDS)
    return dataclasses.replace(
        plan,
        upstream_file_id=upstream,
        pinned=pinned,
        captured=captured,
        old=old,
        new=new,
        diff=diff,
    )


def source_changes_for(request, environment, source_id: str, scope: dict) -> dict:
    """What changed in the source's upstream file, and the scenarios it leaves out of date."""
    plan = _plan(request, environment, source_id, scope)
    environment_model, suite_model = piece_model("environment"), piece_model("suite")
    return {
        "source_id": source_id,
        "changes": plan.diff.changes,
        "stale": plan.diff.stale,
        "partial_allowed": plan.partial_allowed,
        "saves_as_versions": not drafts.must_validate(environment),
        "next_versions": {
            "environment": versions.next_number(environment_model, environment),
            "suite": versions.next_number(suite_model, environment)
            if plan.diff.stale
            else None,
        },
        "review_hold": (plan.row.get("changed_upstream") or {}).get("review_hold"),
        "basis": {
            "expected_environment_version_id": str(environment.environment_version_id),
            "upstream_file_id": plan.upstream_file_id,
        },
    }


# --- applying --------------------------------------------------------------------


def _refused(code: str, message: str, status_code: int) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code)


def _live_refresh(environment, source_id: str) -> bool:
    live = HarnessSourceReview.objects.filter(
        owner=environment,
        owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
        basis__refresh__source_id=source_id,
    )
    return (
        live.filter(state__in=[State.READING, State.READY, State.ACCEPTING]).exists()
        or live.filter(state=State.ACCEPTED, receipt__refresh__isnull=True).exists()
    )


def _merged_source(
    plan: Plan, pinned: Pinned, captured: CapturedKnowledgeBaseSource, ticked: set[str]
) -> CapturedKnowledgeBaseSource:
    source_id = pinned.source["pin"]["source_id"]
    role = pinned.source["pin"].get("role") or captured.role
    origin = {**captured.origin, "source_id": source_id}
    if ticked >= {item["id"] for item in plan.diff.changes}:
        return dataclasses.replace(
            captured, source_id=source_id, role=role, origin=origin
        )
    content = "\n\n".join(merged_units(plan.old, plan.new, plan.diff, ticked)).encode(
        "utf-8"
    )
    # The merged text is stored as the original, so the next diff reads it unparsed.
    return dataclasses.replace(
        captured,
        source_id=source_id,
        role=role,
        content=content,
        original_content=content,
        origin={
            **origin,
            "parsed_sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
            "parsed_original": True,
        },
    )


def request_source_refresh(
    request,
    environment,
    source_id: str,
    scope: dict,
    *,
    accepted: list[str],
    expected_environment_version_id: str,
    upstream_file_id: str,
) -> dict:
    """Stage the ticked changes as a source review that is accepted and saved in the background."""
    from simulate.services.harness_source_reviews import stage_source_refresh

    if str(environment.environment_version_id) != str(expected_environment_version_id):
        raise _refused(
            "environment_draft_conflict",
            "The Environment changed. Review the source changes again.",
            409,
        )
    if _draft_hold(environment):
        raise _refused(DRAFT_OPEN, "Save or discard the current draft first.", 409)
    plan = _plan(request, environment, source_id, scope)
    pinned, captured = plan.pinned, plan.captured
    if (
        pinned is None
        or captured is None
        or plan.upstream_file_id != str(upstream_file_id)
    ):
        raise _refused(
            "source_upstream_changed",
            "The source file changed again. Review the changes again.",
            409,
        )
    ticked = set(accepted)
    change_ids = {item["id"] for item in plan.diff.changes}
    stale_by_id = {item["id"]: item for item in plan.diff.stale}
    if ticked - change_ids - set(stale_by_id):
        raise _refused(
            "source_request_invalid", "A ticked change is no longer listed.", 422
        )
    ticked_changes = ticked & change_ids
    if not ticked_changes:
        raise _refused("source_request_invalid", "Tick at least one change.", 422)
    if not plan.partial_allowed and ticked_changes != change_ids:
        raise _refused(
            "source_partial_unsupported",
            "A PDF source takes every change or none.",
            422,
        )
    if _live_refresh(environment, source_id):
        raise _refused(
            "source_refresh_in_progress",
            "This source is already being refreshed.",
            409,
        )
    marker = {
        "source_id": source_id,
        "upstream_file_id": plan.upstream_file_id,
        "accepted": sorted(ticked),
        "stale_keys": sorted(
            stale_by_id[one]["scenario_key"] for one in ticked & set(stale_by_id)
        ),
        "from_review_id": str(pinned.review.id),
        "reviewer_id": str(request.user.id),
    }
    row = stage_source_refresh(
        environment, _merged_source(plan, pinned, captured, ticked_changes), marker
    )
    return {"review_id": str(row.id), "state": row.state}


def refresh_decisions(row: HarnessSourceReview, staged: dict) -> dict:
    """The review decisions of a prepared refresh, carried over from the source's last review.

    A proposed rule is accepted where that review accepted it, or where its statement is
    new text the person ticked; every other rule is kept as reference.
    """
    marker = row.basis["refresh"]
    same_workspace = (
        Q(workspace_id=row.workspace_id)
        if row.workspace_id is not None
        else Q(workspace_id__isnull=True)
    )
    previous = (
        HarnessSourceReview.objects.select_related("owner")
        .filter(
            same_workspace,
            pk=marker["from_review_id"],
            organization_id=row.organization_id,
            state=State.ACCEPTED,
        )
        .first()
    )
    if previous is None:
        raise sources._snapshot_invalid()
    pinned = pinned_copy(previous, marker["source_id"])
    old_text = " ".join(pinned.text().split())
    accepted_before = set(pinned.source.get("accepted_rule_ids") or [])
    audience: dict[str, Any] = {
        "tested_agent": pinned.source.get("visibility") != "evaluator_only",
        "participant_ids": [],
    }
    carried = (
        {"personal_data_mode": pinned.source["personal_data_mode"]}
        if pinned.source.get("personal_data_mode")
        else {}
    )
    draft = staged["draft_payload"]
    proposals = (draft.get("proposals") or {}).get("policy_rules", [])
    decisions: dict[str, list] = {
        "record_reviews": [],
        "policy_reviews": [],
        "reference_reviews": [],
    }
    for source in draft.get("sources", []):
        pin = source["pin"]
        decision = {"source_id": pin["source_id"], "audience": audience, **carried}
        if pin.get("role") == "policy":
            statements = {
                one["statement_id"]: one.get("text") or ""
                for one in source.get("statements", [])
            }
            decision["rules"] = [
                {
                    "rule_id": proposal["rule_id"],
                    "decision": "accepted"
                    if proposal.get("status") == "supported"
                    and len(statements[proposal["statement_id"]])
                    <= STATEMENT_PREVIEW_LIMIT
                    and (
                        proposal["rule_id"] in accepted_before
                        or " ".join(statements[proposal["statement_id"]].split())
                        not in old_text
                    )
                    else "reference_only",
                }
                for proposal in proposals
                if proposal.get("statement_id") in statements
            ]
            decisions["policy_reviews"].append(decision)
        elif pin.get("role") == "reference":
            decisions["reference_reviews"].append(decision)
        else:
            raise _refused(
                "source_refresh_unsupported",
                "Only a policy or reference source can be refreshed.",
                422,
            )
    return {"expected_draft_digest": draft["draft_digest"], **decisions}


def _version_ref(piece: str, version_id: str | None) -> dict | None:
    if version_id is None:
        return None
    version = piece_model(piece)._base_manager.get(id=version_id)
    return {"id": str(version.id), "version_number": version.version_number}


def finish_source_refresh(review_id) -> None:
    """After a refresh is accepted: drop the ticked out-of-date scenarios and save the drafts.

    Idempotent; a refusal leaves the drafts open for the Save bar and is recorded on the
    review, which stays accepted.
    """
    row = (
        HarnessSourceReview.objects.select_related("owner")
        .filter(pk=review_id, state=State.ACCEPTED, basis__has_key="refresh")
        .first()
    )
    if row is None or (row.receipt or {}).get("refresh") is not None:
        return
    marker = row.basis["refresh"]
    environment = row.owner
    saved: dict[str, str] = {}
    error = None
    try:
        user = get_user_model().objects.get(pk=marker["reviewer_id"])
        stale = set(marker.get("stale_keys") or [])
        if stale:
            suite = versions.suite_documents(drafts.edit_sides(environment)["suite"])
            kept = [doc for doc in suite if scenario_key(doc) not in stale]
            if len(kept) != len(suite):
                drafts.write_suite_edit(environment, kept, user=user)
        environment.refresh_from_db()
        opened = {
            piece: draft
            for piece in ("environment", "suite")
            if (draft := drafts.fresh_draft(environment, piece)) is not None
        }
        with transaction.atomic():
            body = drafts.save_drafts(
                environment,
                {
                    piece: drafts.SaveRequest(
                        expected_parent_id=draft.parent_id,
                        expected_revision=draft.revision,
                    )
                    for piece, draft in opened.items()
                },
                idempotency_key=f"source-refresh:{row.id}",
                user=user,
            )
        saved = {piece: item["id"] for piece, item in body["saved"].items()}
    except HostedHarnessError as exc:
        error = exc.code
    except Exception:
        logger.exception("harness_source_refresh_save_failed", review_id=str(row.id))
        error = "source_refresh_save_failed"
    result = {
        "saved": error is None,
        "error": error,
        "environment_version": _version_ref("environment", saved.get("environment")),
        "suite_version": _version_ref("suite", saved.get("suite")),
    }
    with transaction.atomic():
        locked = (
            HarnessSourceReview.objects.select_for_update()
            .filter(pk=row.id, state=State.ACCEPTED)
            .first()
        )
        if locked is None or (locked.receipt or {}).get("refresh") is not None:
            return
        locked.receipt = {**(locked.receipt or {}), "refresh": result}
        locked.save(update_fields=["receipt"])
    from simulate.services.harness_source_reviews import _notify_review_state

    _notify_review_state(
        row.organization_id, row.workspace_id, row.owner_id, row.id, State.ACCEPTED
    )
