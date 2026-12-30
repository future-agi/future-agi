"""Unsaved edits to an environment's versions, and Save and Discard on them.

Chat, the Scenarios tab and Extend write one draft per piece (environment, suite) on
top of that piece's default. Nothing a draft holds is runnable: runs, run plans, roll
backs and agent moves read the defaults only. Save makes every open draft live in one
default move; Discard sets one aside.
"""

from __future__ import annotations

import json
import logging
import typing
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, TypedDict

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessNudge,
    HarnessSourceScenarioGeneration,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import DiscardReason, HashKind, VersionStatus
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_versioning import archives, hashing
from simulate.services.harness_versioning.candidate_sets import (
    discard_candidates,
    live_set,
    validation_available,
    validation_state,
    version_id_of,
)
from simulate.services.harness_versioning.draft_pieces import (
    DRAFT_PIECES,
    active_twin,
    discard_version,
    document_token,
    draft_changed,
    draft_content,
    exempted_keys,
    is_stale,
    open_draft,
    piece_files,
    piece_model,
    piece_of,
    piece_side,
    prepare_tree,
    refuse_scenario_keys,
    version_error,
)
from simulate.services.harness_versioning.review import any_decision, apply_review
from simulate.services.harness_versioning.review_items import UsedFile, index_in_step
from simulate.services.harness_versioning.review_saved import name_saved, record_sources
from simulate.services.harness_versioning.versions import (
    SEALED_MANIFEST,
    _carried_proofs,
    _default_runtime,
    _member_content,
    _Pair,
    _sealed,
    add_members,
    environment_change,
    environment_head,
    lock_environment,
    member_rows,
    next_number,
    note_revision,
    pair_archive,
    record_proofs,
    require_not_busy,
    retired_keys,
    set_defaults,
    suite_change,
    suite_documents,
    taken_keys,
    versioning_enabled,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger(__name__)

# How long a finished turn's publish may still be on its way.
PUBLISH_GRACE = timedelta(seconds=60)
DRAFT_SAVES_KEPT = 50
# Where the environment draft keeps its hand edits (each with what it replaced), for undo until Save.
HAND_EDITS = "hand_edits"


class HandEditChange(TypedDict):
    """One contract item a hand edit wrote: what it held before (and where), and the digest the edit left it with."""

    id: str
    kind: str
    key: str
    had: bool
    before: Any
    index: int | None
    # For a tool or rule the edit took out, its list's length after the edit: it can return at `index` only while
    # nothing was added to or taken from that list since.
    length: int | None
    after: str | None


class HandEditRecord(TypedDict):
    """One hand edit as the environment draft keeps it under ``HAND_EDITS``."""

    id: str
    kind: str
    op: str
    summary: str
    by: str | None
    at: str
    changes: list[HandEditChange]
    # The edit made the rule list the contract did not have.
    list_created: bool


def hand_edit_ledger(draft: Any) -> list[HandEditRecord]:
    """The draft's hand edits, oldest first; none for no draft."""
    found: Any = (getattr(draft, "documents", None) or {}).get(HAND_EDITS) or []
    return [
        typing.cast(HandEditRecord, one)
        for one in found
        if isinstance(one, dict) and one.get("id")
    ]


SET_ASIDE_SHOWN = 10


@dataclass(frozen=True)
class DraftRef:
    """A piece's open draft as a writer saw it; ``DraftRef(None, 0)`` is no draft."""

    id: str | None
    revision: int


NO_DRAFT = DraftRef(None, 0)


@dataclass(frozen=True)
class DraftWrite:
    environment: HarnessEnvironmentVersion | None
    suite: HarnessSuiteVersion | None
    written: frozenset[str]
    discarded: frozenset[str]


@dataclass(frozen=True)
class SaveRequest:
    expected_parent_id: Any
    expected_revision: int | None = None
    # The review digest the person saw; a review that moved since is refused.
    expected_review_digest: str | None = None
    # A name for the version the save creates.
    name: str = ""


@dataclass(frozen=True)
class ComposedWorkspace:
    files: dict[str, bytes]
    scenario_count: int
    refs: dict[str, DraftRef]
    token: str
    stale: dict[str, bool]


# --- reading drafts -----------------------------------------------------------------


def drafts_apply(environment: HostedHarnessJob) -> bool:
    """Whether chat, Scenarios-tab and Extend edits go to drafts: the flag is on and
    the environment head has versions, read fresh."""
    if not versioning_enabled() or environment.environment_id is not None:
        return False
    head = environment_head(environment)
    return (
        head is not None
        and head.environment_version_id is not None
        and head.suite_version_id is not None
    )


def fresh_draft(environment: HostedHarnessJob, piece: str, *, lock: bool = False):
    """The piece's open draft unless it is stale."""
    draft = open_draft(environment, piece, lock=lock)
    return draft if draft is not None and not is_stale(draft, environment) else None


def draft_refs(environment: HostedHarnessJob) -> dict[str, DraftRef]:
    """Each piece's fresh draft; a stale draft reads as no draft."""
    refs = {}
    for piece in DRAFT_PIECES:
        draft = fresh_draft(environment, piece)
        refs[piece] = (
            DraftRef(str(draft.id), draft.revision) if draft is not None else NO_DRAFT
        )
    return refs


def require_no_rebuild(
    environment: HostedHarnessJob, *, piece: str | None = None, owner: Any = None
):
    """Refuse an edit, a save or a default move while an update rebuilds the
    environment; ``owner``, the rebuild itself, may."""
    from simulate.services.harness_versioning.nudges import _IN_FLIGHT

    held = HarnessNudge.no_workspace_objects.filter(
        job_id=environment.id, state__in=_IN_FLIGHT
    )
    if owner is not None:
        held = held.exclude(id=owner.id)
    if held.exists():
        raise rebuild_running(piece)


def require_no_fix_waiting(environment: HostedHarnessJob) -> None:
    """Refuse a manual Save while a run readiness fix waits on the person's answer."""
    from simulate.services.harness_readiness import fix_runs

    fix_runs.require_no_fix_waiting(environment)


def require_no_fix_saving(environment: HostedHarnessJob) -> None:
    """Refuse the person's own draft edit while a run readiness fix may still save
    the drafts: autosave saves the whole draft, so the edit would be saved as the
    fix's."""
    from simulate.services.harness_readiness import fix_runs

    fix_runs.require_no_active_fix(
        environment,
        states=fix_runs.UNSAVED,
        message="A fix is running; edit when it finishes",
    )


def rebuild_running(piece: str | None) -> HostedHarnessError:
    return version_error(
        "rebuild_running",
        "An update is running; try again when it finishes",
        409,
        piece=piece,
    )


# --- chat activity --------------------------------------------------------------------


def _conversations(environment: HostedHarnessJob):
    """The environment's chat and its runs' chats, which publish into it. An
    evidence import's drafting chat never publishes, so it holds up no Save."""
    return (
        HostedHarnessConversation.no_workspace_objects.filter(
            Q(job_id=environment.id) | Q(job__environment_id=environment.id)
        )
        .exclude(job__evidence_drafting__isnull=False)
        .exclude(job__evidence_reproducing__isnull=False)
    )


def _awaiting_answer(conversation: HostedHarnessConversation) -> bool:
    """The turn is paused on a question nobody has answered yet."""
    asked = (conversation.blocking_input or {}).get("message_id")
    return bool(
        conversation.state == HostedHarnessConversation.State.WAITING_FOR_USER
        and asked
        and not conversation.messages.filter(
            role=HostedHarnessConversationMessage.Role.USER, reply_to=asked
        ).exists()
    )


def _in_flight(
    conversation: HostedHarnessConversation, *, waiting_is_idle: bool = False
) -> bool:
    from simulate.services.hosted_harness_conversation import _unacked_commands

    running = bool(conversation.active_invocation_id) and not (
        waiting_is_idle and _awaiting_answer(conversation)
    )
    return running or _unacked_commands(conversation).exists()


def _publish_pending(conversation: HostedHarnessConversation, published: str) -> bool:
    """A turn finished a moment ago and its checkpoint is not published yet.

    A refused publish never stores its digest, so the wait is bounded.
    """
    events = HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=conversation
    )
    turn = (
        events.filter(kind="turn_completed", payload__outcome="success")
        .order_by("-sequence")
        .first()
    )
    if turn is None or turn.created_at < timezone.now() - PUBLISH_GRACE:
        return False
    checkpoints = events.filter(
        kind="checkpoint_committed",
        sequence__lt=turn.sequence,
        payload__has_key="digest",
    )
    if turn.invocation_id:
        checkpoints = checkpoints.filter(invocation_id=turn.invocation_id)
    committed = (
        checkpoints.order_by("-sequence").values_list("payload", flat=True).first()
    )
    return committed is not None and str(committed.get("digest")) != published


def _busy_conversation(environment: HostedHarnessJob):
    published = ((environment.payload or {}).get("metadata") or {}).get(
        "conversation_checkpoints"
    ) or {}
    for conversation in _conversations(environment):
        digest = str((published.get(str(conversation.id)) or {}).get("digest") or "")
        # A question left unanswered would hold Save for good; once answered, its
        # turn publishes onto the moved drafts and is refused and reported.
        if _in_flight(conversation, waiting_is_idle=True) or _publish_pending(
            conversation, digest
        ):
            return conversation
    return None


def chat_busy(environment: HostedHarnessJob) -> bool:
    """Whether a chat turn is running, queued or still publishing into the environment."""
    return _busy_conversation(environment) is not None


def require_chat_idle(environment: HostedHarnessJob) -> None:
    conversation = _busy_conversation(environment)
    if conversation is not None:
        raise version_error(
            "chat_working",
            "Chat is still working on this environment; save when it finishes",
            409,
            conversation_id=str(conversation.id),
        )


def require_idle(locked: HostedHarnessJob, piece: str) -> None:
    """Refuse a Save, a Validate or a promotion while the environment builds, an update
    rebuilds it, or its builder chat is working."""
    require_not_busy(locked, piece)
    require_no_rebuild(locked, piece=piece)
    require_chat_idle(locked)


def open_drafts(
    locked: HostedHarnessJob, pieces: Iterable[str] | None = None
) -> dict[str, Any]:
    """The locked environment's open drafts by piece, locked. Refuses `draft_not_found`
    for a named piece with no draft, or when no piece has one."""
    wanted = [piece for piece in DRAFT_PIECES if pieces is None or piece in pieces]
    opened: dict[str, Any] = {}
    for piece in wanted:
        draft = open_draft(locked, piece, lock=True)
        if draft is None:
            if pieces is not None:
                raise version_error(
                    "draft_not_found", "No unsaved changes", 404, piece=piece
                )
            continue
        opened[piece] = draft
    if not opened:
        raise version_error("draft_not_found", "No unsaved changes", 404)
    return opened


def require_fresh(locked: HostedHarnessJob, opened: Mapping[str, Any]) -> None:
    """Refuse a draft the defaults moved under (`draft_stale`), and a suite draft whose
    scenario keys are retired or taken."""
    for piece, draft in opened.items():
        if is_stale(draft, locked):
            logger.info(
                "harness_draft_stale environment=%s piece=%s replaced=false",
                locked.id,
                piece,
            )
            raise version_error(
                "draft_stale",
                "The environment changed since you started editing; discard "
                "or re-apply in chat",
                409,
                piece=piece,
            )
        if piece == "suite":
            # A case archived after the draft opened is held back by the run, not refused here.
            refuse_scenario_keys(
                locked,
                (draft.documents or {}).get("scenarios") or [],
                origin="manual",
                exempt=exempted_keys(draft) | live_archived_tokens(locked),
            )


def live_archived_tokens(locked: HostedHarnessJob) -> set[str]:
    """Tokens of archived cases the saved suite still holds: archiving changes no draft."""
    from simulate.models import HarnessSuiteMember, HostedHarnessScenario
    from simulate.services.harness_starting_records import scenario_token

    live = {
        scenario_token(key)
        for key in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=locked.suite_version_id
        ).values_list("scenario_key", flat=True)
    }
    return {
        scenario_token(key)
        for key in HostedHarnessScenario.no_workspace_objects.filter(
            job=locked, deleted=False, archived_at__isnull=False
        ).values_list("scenario_key", flat=True)
    } & live


def edits_moved(piece: str) -> HostedHarnessError:
    """A draft the person read moved before they acted on it."""
    return version_error(
        "draft_changed",
        "These changes moved since this page read them; look at them again, then try again.",
        409,
        piece=piece,
    )


def require_saveable(
    locked: HostedHarnessJob,
    opened: Mapping[str, Any],
    *,
    expected_revisions: Mapping[str, int | None],
) -> None:
    """Everything a Save, a Validate and a promotion check before any version moves:
    the environment is idle, each draft is fresh, and each is at the revision the person
    read (a missing revision is not checked)."""
    require_idle(locked, next(iter(opened)))
    require_fresh(locked, opened)
    require_revisions(opened, expected_revisions)


def require_revisions(
    opened: Mapping[str, Any],
    expected_revisions: Mapping[str, int | None],
    *,
    required: bool = False,
) -> None:
    """Refuse a draft that is no longer at the revision the person read; with
    ``required``, also one whose revision was not sent."""
    for piece, draft in opened.items():
        expected = expected_revisions.get(piece)
        if (expected is not None or required) and expected != draft.revision:
            raise edits_moved(piece)


def retire_chat_runtime(
    environment: HostedHarnessJob,
    conversation: HostedHarnessConversation | None = None,
) -> int:
    """Expire the idle chat sandboxes of one conversation or of all the environment's,
    so the next turn starts from the current files, and delete each stopped one after
    commit. A running turn or a fresh runtime start keeps its sandbox."""
    from simulate.services.hosted_harness_conversation import (
        RUNTIME_START_SECONDS,
        stop_chat_sandboxes_after_commit,
    )

    conversations = (
        HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id)
        if conversation is not None
        else _conversations(environment)
    )
    idle = [one.id for one in conversations if not _in_flight(one)]
    if not idle:
        return 0
    State = HostedHarnessConversationLease.State
    now = timezone.now()
    cutoff = now - timedelta(seconds=RUNTIME_START_SECONDS)
    retireable = HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation_id__in=idle,
        attempt__isnull=True,
    ).filter(
        Q(state=State.ACTIVE)
        | Q(state=State.STARTING, heartbeat_at__lte=cutoff)
        | Q(state=State.STARTING, heartbeat_at__isnull=True)
    )
    running = list(
        retireable.exclude(provider_ref="")
        .exclude(provider_ref__startswith="pending:")
        .values_list("id", "conversation_id", "state", "provider_ref")
    )
    expired = 0
    stops: list[tuple[Any, str]] = []
    for lease_id, conversation_id, lease_state, ref in running:
        # Only the lease as it was read: one restarted meanwhile is left alone.
        update_qs = HostedHarnessConversationLease.no_workspace_objects.filter(
            id=lease_id, state=lease_state, provider_ref=ref
        )
        if lease_state == State.STARTING:
            update_qs = update_qs.filter(
                Q(heartbeat_at__lte=cutoff) | Q(heartbeat_at__isnull=True)
            )
        if update_qs.update(state=State.EXPIRED, updated_at=now):
            expired += 1
            stops.append((conversation_id, ref))
    stop_chat_sandboxes_after_commit(stops)
    expired += retireable.filter(
        Q(provider_ref="") | Q(provider_ref__startswith="pending:")
    ).update(state=State.EXPIRED, updated_at=now)
    return expired


# --- archives -----------------------------------------------------------------------


def _sealed_files(key: str) -> dict[str, bytes] | None:
    try:
        files = archives.read_archive(archives.get_archive(key))
    except (S3Error, HostedHarnessError):
        return None
    return files if SEALED_MANIFEST in files else None


# What a chat reseal carries from the authoring tree into its bundle; ALK stamps their
# digest into the manifest as ``metadata.sealed_from``.
RESEAL_INPUTS = frozenset(
    {"contract.json", "sub_goals.json", "world.sqlite", "reviewed-source.json"}
)
RESEAL_INPUTS_WITH_STATE = RESEAL_INPUTS | frozenset({"state.json"})
# The authoring world's own bookkeeping, which no v2 bundle carries.
UNBUNDLED = frozenset(
    {
        "manifest.json",
        "world.py",
        "state.json",
        "sources/manifest.json",
        "sources/tested-agent.json",
    }
)


def sealed_from(files: Mapping[str, bytes], *, include_state: bool = False) -> str:
    """The digest ALK stamps for the reseal inputs among ``files``."""
    inputs = RESEAL_INPUTS_WITH_STATE if include_state else RESEAL_INPUTS
    return canonical_digest(
        {
            path: archives.sha256_hex(data)
            for path, data in files.items()
            if (path in inputs or path.startswith("scenarios/"))
            and not {"__pycache__", "outbound-spool", "telemetry"}
            & set(path.split("/"))
        }
    )


def stamp_matches(stamp: Any, files: Mapping[str, bytes]) -> bool:
    """Whether ``stamp`` matches ``files`` with or without ``state.json``.

    Accepting both digests lets kits start including ``state.json`` in their
    reseal stamp without breaking rolling deploys.
    """
    return isinstance(stamp, str) and stamp in (
        sealed_from(files),
        sealed_from(files, include_state=True),
    )


def _sealed_metadata(split: archives.SplitArchive) -> dict[str, Any]:
    try:
        manifest = json.loads(split.sealed[SEALED_MANIFEST])
    except ValueError:
        return {}
    metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
    return metadata if isinstance(metadata, dict) else {}


def _stamped(split: archives.SplitArchive) -> bool:
    """Whether the bundle says it was sealed from this tree's reseal inputs."""
    return stamp_matches(
        _sealed_metadata(split).get("sealed_from"),
        {**split.environment, **split.suite},
    )


def _resealed(
    head: HostedHarnessJob, split: archives.SplitArchive, hashes: tuple[str, str]
) -> bool:
    """Whether the chat sealed this bundle anew for ``hashes``.

    Only a bundle stamped with this tree's reseal inputs can be. A draft's bundle
    counts only as that draft recorded it for these hashes; any other must sit beside
    the default pair's other bundled files, with a manifest the default's is not (a
    reseal always rewrites it).
    """
    if not _stamped(split):
        return False
    manifest = archives.sha256_hex(split.sealed[SEALED_MANIFEST])
    for piece in DRAFT_PIECES:
        draft = fresh_draft(head, piece)
        kept = ((draft.documents or {}) if draft else {}).get("workspace_sealed") or {}
        if not kept:
            continue
        held = kept.get("manifest_sha256")
        if held is None:
            files = _sealed_files(str(kept.get("key") or ""))
            if files is None:
                # Unreadable: it may be this very bundle.
                return False
            held = archives.sha256_hex(files[SEALED_MANIFEST])
        if held == manifest:
            sealed_for = (kept.get("environment_hash"), kept.get("suite_hash"))
            return (
                bool(kept.get("resealed"))
                and sealed_for == hashes
                and _contract_carried(head, split)
            )
    default = _default_authoring(head)
    if default is None:
        return False
    # A reseal refreshes its inputs; every other file the bundle holds stays as built.
    if any(
        split.environment.get(path) != default.environment.get(path)
        for path in split.environment.keys() | default.environment.keys()
        if path not in RESEAL_INPUTS | UNBUNDLED
        and not hashing.is_environment_unhashed(path)
    ):
        return False
    if not _contract_carried(head, split, default):
        return False
    held = default.sealed.get(SEALED_MANIFEST)
    return held is None or archives.sha256_hex(held) != manifest


def _default_authoring(head: HostedHarnessJob) -> archives.SplitArchive | None:
    key = archives.own_authoring_key(head)
    if not key:
        return None
    try:
        return archives.split_authoring(
            archives.read_archive(archives.get_archive(key))
        )
    except (S3Error, HostedHarnessError, ValueError):
        return None


def _contract_carried(
    head: HostedHarnessJob,
    split: archives.SplitArchive,
    default: archives.SplitArchive | None = None,
) -> bool:
    """Whether the bundle runs the tree's contract.json: the default pair's, or an edit
    the reseal compiled (tool handlers, traced tools); an older reseal copied the file
    alone."""
    contract = split.environment.get("contract.json")
    if contract is not None and _sealed_metadata(split).get(
        "contract_compiled"
    ) == archives.sha256_hex(contract):
        return True
    if default is None:
        default = _default_authoring(head)
    return default is not None and contract == default.environment.get("contract.json")


# --- writing drafts -----------------------------------------------------------------


def _extend_exempt(locked: HostedHarnessJob, scenarios: list[dict[str, Any]]) -> set:
    from simulate.services.harness_starting_records import scenario_token

    return {
        scenario_token(key)
        for key in [*retired_keys(locked, scenarios), *taken_keys(locked, scenarios)]
    }


def _pairs(
    locked: HostedHarnessJob, scenarios: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Where each scenario lands at Save: its identity row, key and number."""
    from simulate.services.harness_scenarios import plan_pairs

    members = dict(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=locked.suite_version_id
        ).values_list("scenario_id", "content")
    )
    pairs = []
    for planned in plan_pairs(locked, scenarios, exact=True):
        row = planned.row
        if row is None or row.id not in members:
            change = "added"
        elif members[row.id] != _member_content(planned.doc):
            change = "changed"
        else:
            change = "unchanged"
        pairs.append(
            {
                "key": planned.key,
                "doc_key": str(
                    planned.doc.get("scenario_key") or planned.doc.get("name") or ""
                ),
                "number": planned.number,
                "row_id": str(row.id) if row is not None else None,
                "change": change,
            }
        )
    return pairs


def prepare_sealed_tree(environment: HostedHarnessJob, files: Mapping[str, bytes]):
    """An edited tree prepared as a draft stores it; a bundle the chat sealed from this very tree runs the contract
    it sealed."""
    split = archives.split_authoring(files)
    return prepare_tree(
        environment, files, built=SEALED_MANIFEST in split.sealed and _stamped(split)
    )


def _targets_before(environment: HostedHarnessJob) -> list[Any] | None:
    """The fault targets of the environment's files before this write; None when they cannot be read or the contract
    says nothing about the door, so every scenario's faults are checked."""
    from simulate.selectors.environment_documents import version_contract
    from simulate.services.harness_actor_rules import actor_rules, cast_records
    from simulate.services.harness_tool_reach import door_targets

    try:
        files = edit_sides(environment)["environment"]
    except (S3Error, HTTPError, HostedHarnessError, ValueError):
        # Unreadable earlier files: every fault is checked, never one waved through.
        return None
    # The contract those files run with, as a build sealed it.
    contract = version_contract(environment, fresh_draft(environment, "environment"))
    return door_targets(contract, actor_rules(files), cast_records(files))


def record_draft(
    environment: HostedHarnessJob,
    body: bytes,
    *,
    origin: str,
    user: Any = None,
    expected: Mapping[str, DraftRef] | None = None,
    pieces: set[str] | None = None,
    nudge: Any = None,
    message_id: str = "",
    checked: set[str] | None = None,
    used_files: list[UsedFile] | None = None,
    keep_equal: bool = False,
    hand_edits: list[HandEditRecord] | None = None,
) -> DraftWrite | None:
    """Write an edited authoring tree into the environment's drafts.

    Each piece whose content differs from its default becomes, or updates, that
    piece's one draft; one equal to its default discards the draft. ``expected`` is the
    drafts the writer started from: another edit since refuses with ``draft_changed``.
    ``pieces`` limits the writes and the check (both by default); ``checked`` widens the check
    to a piece the write was validated against but does not write; ``nudge`` tags a draft
    this call creates; ``message_id`` is the chat message the write answered, and ``used_files`` the imported
    files and rows it read (``{"file_id", "row"}``), part of each moved item's source. ``hand_edits`` replaces the
    environment draft's hand-edit ledger; left out, the draft keeps the one it holds. ``None`` once drafts no longer
    apply: the caller saves as before.
    """
    from simulate.services.hosted_harness_conversation import (
        require_checkpoint_scenarios,
    )
    from simulate.services.public_benchmarks import assert_benchmark_mutable

    assert_benchmark_mutable(environment)

    wanted = set(DRAFT_PIECES if pieces is None else pieces)
    checked = wanted | set(checked or ())
    published = index_in_step(archives.read_archive(body))
    split, prepared = prepare_sealed_tree(environment, published)
    require_checkpoint_scenarios(prepared.scenarios)
    from simulate.selectors.environment_documents import recorded_contract
    from simulate.selectors.stage_outputs import stage_output
    from simulate.services.harness_actor_rules import actor_rules, cast_records
    from simulate.services.harness_tool_reach import door_targets
    from simulate.services.scenario_faults import require_valid_faults

    # Only the scenarios whose faults this write changes, judged against the contract they will run on.
    base = fresh_draft(environment, "suite") or getattr(
        environment, "suite_version", None
    )
    before = (base.documents or {}).get("scenarios") if base is not None else None
    cast = cast_records(split.environment)
    require_valid_faults(
        prepared.scenarios,
        # Judged on the contract the draft runs with, as its build reaches each tool, not the authored one.
        targets=door_targets(
            recorded_contract(prepared.environment_documents),
            actor_rules(split.environment),
            cast,
        ),
        cast=cast,
        before=before
        if isinstance(before, list)
        else stage_output(environment, "scenarios"),
        before_targets=_targets_before(environment),
    )
    hashes = {
        "environment": prepared.environment_hash,
        "suite": prepared.suite_hash,
    }
    if "suite" in wanted:
        # Refused before anything is uploaded; checked again under the lock below.
        refuse_scenario_keys(
            environment,
            prepared.scenarios,
            origin=origin,
            exempt=exempted_keys(fresh_draft(environment, "suite")),
        )
    bodies = {
        "environment": (prepared.environment_key, prepared.environment_body),
        "suite": (prepared.suite_key, prepared.suite_body),
    }
    head = HostedHarnessJob.no_workspace_objects.select_related(
        "environment_version", "suite_version"
    ).get(id=environment.id)
    stored: set[str] = set()
    for piece in wanted:
        default = getattr(head, f"{piece}_version")
        if default is None or default.hash != hashes[piece]:
            archives.put_archive(*bodies[piece])
            stored.add(piece)
    workspace_sealed = None
    if SEALED_MANIFEST in split.sealed:
        sealed_body = archives.pack_archive(split.sealed)
        sealed_key = archives.sealed_key(
            environment.organization_id, environment.id, sealed_body
        )
        archives.put_archive(sealed_key, sealed_body)
        kept = ((head.payload or {}).get("metadata") or {}).get(
            "sealed_bundle_object_key"
        )
        workspace_sealed = {
            "key": sealed_key,
            "sha256": archives.sha256_hex(sealed_body),
            "size": len(sealed_body),
            "environment_hash": prepared.environment_hash,
            "suite_hash": prepared.suite_hash,
            "manifest_sha256": archives.sha256_hex(split.sealed[SEALED_MANIFEST]),
            # The key is content-addressed: the same key is the default's own bundle.
            "resealed": sealed_key != kept
            and _resealed(
                head, split, (prepared.environment_hash, prepared.suite_hash)
            ),
        }

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        if not drafts_apply(locked):
            return None
        if origin == "manual":
            require_no_fix_saving(locked)
        if expected is not None:
            current = draft_refs(locked)
            for piece in DRAFT_PIECES:
                if piece in checked and expected.get(piece, NO_DRAFT) != current[piece]:
                    logger.info(
                        "harness_draft_changed environment=%s piece=%s origin=%s",
                        locked.id,
                        piece,
                        origin,
                    )
                    raise draft_changed(piece=piece)
        drafts = {piece: open_draft(locked, piece, lock=True) for piece in DRAFT_PIECES}
        suite_draft = drafts["suite"]
        if suite_draft is not None and is_stale(suite_draft, locked):
            suite_draft = None
        exempt = exempted_keys(suite_draft)
        if "suite" in wanted:
            refuse_scenario_keys(
                locked, prepared.scenarios, origin=origin, exempt=exempt
            )
            if origin in ("extend", "nudge"):
                # Extend, and a rebuild restoring a dropped scenario, bring a dropped key back.
                exempt |= _extend_exempt(locked, prepared.scenarios)
        rows: dict[str, Any] = {}
        written: set[str] = set()
        discarded: set[str] = set()
        for piece in DRAFT_PIECES:
            draft = drafts[piece]
            fresh = draft is not None and not is_stale(draft, locked)
            rows[piece] = draft if fresh else None
            if piece not in wanted:
                continue
            default = getattr(locked, f"{piece}_version")
            if (
                not keep_equal
                and default.hash == hashes[piece]
                and default.hash_kind == HashKind.TREE_V1
            ):
                if fresh:
                    discard_version(draft, user=user, discarded_by=origin)
                    discarded.add(piece)
                    rows[piece] = None
                    logger.info(
                        "harness_draft_discarded environment=%s piece=%s "
                        "reason=equals_default",
                        locked.id,
                        piece,
                    )
                continue
            if fresh and draft.hash == hashes[piece]:
                continue
            if piece not in stored:
                archives.put_archive(*bodies[piece])
            values = draft_content(
                locked, piece, prepared, origin=origin, default=default
            )
            if piece == "suite":
                values["documents"]["pairs"] = _pairs(locked, prepared.scenarios)
                values["documents"]["exempt_keys"] = sorted(exempt)
            if workspace_sealed is not None:
                values["documents"]["workspace_sealed"] = workspace_sealed
            if piece == "environment":
                # Hand edits stay listed for undo across every other writer's edit, until Save or Discard.
                ledger = hand_edits
                if ledger is None and fresh and draft is not None:
                    ledger = hand_edit_ledger(draft)
                if ledger:
                    values["documents"][HAND_EDITS] = ledger

            values["documents"]["provenance"] = record_sources(
                (draft.documents or {}).get("provenance")
                if fresh and draft is not None
                else None,
                piece_files(locked, piece, draft if fresh else default),
                piece_side(archives.compose(split.environment, split.suite), piece),
                origin=origin,
                user=user,
                revision=draft.revision + 1 if fresh and draft is not None else 1,
                at=timezone.now().isoformat(),
                message_id=message_id,
                used_files=used_files,
            )
            replaced = draft if draft is not None and not fresh else None
            if replaced is not None:
                # A newer edit replaces changes made on an older default (kept in history).
                discard_version(replaced)
                draft = None
            if draft is None:
                draft = piece_model(piece).no_workspace_objects.create(
                    job=locked,
                    organization_id=locked.organization_id,
                    workspace_id=locked.workspace_id,
                    status=VersionStatus.DRAFT,
                    parent=default,
                    origin=origin,
                    revision=1,
                    created_by=user,
                    last_edited_by=user,
                    nudge=nudge,
                    **values,
                )
            else:
                # Decisions taken in review stay with the draft; each holds only while its item is unchanged.
                if (draft.documents or {}).get("review"):
                    values["documents"]["review"] = draft.documents["review"]
                for name, value in values.items():
                    setattr(draft, name, value)
                draft.origin = origin
                draft.revision += 1
                draft.last_edited_by = user
                draft.save()
            if replaced is not None:
                discard_version(replaced, replaced_by=str(draft.id))
                logger.info(
                    "harness_draft_stale environment=%s piece=%s replaced=true",
                    locked.id,
                    piece,
                )
            rows[piece] = draft
            written.add(piece)
            logger.info(
                "harness_draft_written environment=%s piece=%s origin=%s draft=%s "
                "revision=%s",
                locked.id,
                piece,
                origin,
                draft.id,
                draft.revision,
            )
    return DraftWrite(
        environment=rows["environment"],
        suite=rows["suite"],
        written=frozenset(written),
        discarded=frozenset(discarded),
    )


def require_drafts_apply(environment: HostedHarnessJob) -> None:
    """Refuse `drafts_unavailable` (409) for an environment whose edits do not go to drafts."""
    if not drafts_apply(environment):
        raise _drafts_unavailable()


def _drafts_unavailable() -> HostedHarnessError:
    return HostedHarnessError(
        "drafts_unavailable",
        "this environment does not keep drafts",
        status_code=409,
    )


def write_manual_draft(
    environment: HostedHarnessJob,
    body: bytes,
    *,
    refs: Mapping[str, DraftRef],
    user: Any,
    pieces: set[str],
    checked: set[str],
    conflict_message: str,
    hand_edits: list[HandEditRecord] | None = None,
) -> DraftWrite:
    """A person's own edit, written into the drafts at the refs it read: another edit since refuses `draft_changed`
    (409) with ``conflict_message``, and drafts no longer applying refuses `drafts_unavailable` (409)."""
    written = _manual_write(
        environment,
        body,
        refs=refs,
        user=user,
        pieces=pieces,
        checked=checked,
        conflict_message=conflict_message,
        hand_edits=hand_edits,
    )
    if written is None:
        raise _drafts_unavailable()
    return written


def _manual_write(
    environment: HostedHarnessJob,
    body: bytes,
    *,
    refs: Mapping[str, DraftRef],
    user: Any,
    pieces: set[str],
    checked: set[str],
    conflict_message: str,
    hand_edits: list[HandEditRecord] | None = None,
    keep_equal: bool = False,
) -> DraftWrite | None:
    """``write_manual_draft``, giving None once drafts no longer apply. The chat's runtime is retired once it
    commits, so its next turn starts from these files."""
    try:
        written = record_draft(
            environment,
            body,
            origin="manual",
            user=user,
            expected=dict(refs),
            pieces=pieces,
            checked=checked,
            keep_equal=keep_equal,
            hand_edits=hand_edits,
        )
    except HostedHarnessError as exc:
        if exc.code != "draft_changed":
            raise
        raise HostedHarnessError(
            "draft_changed", conflict_message, status_code=409
        ) from exc
    transaction.on_commit(lambda: retire_chat_runtime(environment))
    return written


def edit_side(
    environment: HostedHarnessJob, piece: str
) -> tuple[dict[str, bytes], str]:
    """One piece's files the next edit builds on (its open draft, else its saved default), with the archive key they
    were read from ("" when there is none). ``environment`` is the caller's scoped job."""
    version = fresh_draft(environment, piece) or getattr(
        environment, f"{piece}_version"
    )
    key = str(getattr(version, "archive_object_key", "") or "")
    return piece_files(environment, piece, version), key


def edit_sides(environment: HostedHarnessJob) -> dict[str, dict[str, bytes]]:
    """The files the next edit builds on, per piece: its open draft, else its saved default. ``environment`` is the
    caller's scoped job."""
    return {
        piece: piece_files(
            environment,
            piece,
            fresh_draft(environment, piece) or getattr(environment, f"{piece}_version"),
        )
        for piece in DRAFT_PIECES
    }


def actor_ids(environment_files: Mapping[str, bytes]) -> set[str]:
    """The ids of the environment's actors, from its `actors.json`; none when it has no actors."""
    raw = environment_files.get("actors.json")
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        return set()
    return {
        str(one.get("id"))
        for one in (body.get("actors") or [])
        if isinstance(one, dict) and one.get("id")
    }


def scenario_folder_files(files: Mapping[str, bytes], key: str) -> dict[str, bytes]:
    """The matching scenario's whole folder, including nested companion files."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.hosted_harness_gateway import (
        _archive_parts,
        _document_tokens,
    )

    token = scenario_token(key)
    for path, data in files.items():
        parts = _archive_parts(path)
        if len(parts) != 3 or parts[0] != "scenarios" or parts[2] != "scenario.json":
            continue
        try:
            document = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if token in _document_tokens(parts[1], document):
            prefix = ("scenarios", parts[1])
            return {
                name: body
                for name, body in files.items()
                if _archive_parts(name)[:2] == prefix
            }
    return {}


def archived_folder_files(environment: HostedHarnessJob, key: str) -> dict[str, bytes]:
    """The files of a case's scenario folder from the newest saved suite version that has
    it, so a restored case comes back with its setup and checks, not only its document."""
    from simulate.models import HarnessSuiteVersion

    versions = HarnessSuiteVersion._base_manager.filter(
        job_id=environment.id,
        deleted=False,
        members__scenario_key=key,
    ).order_by("-version_number")
    for version in versions[:5]:
        files = piece_files(environment, "suite", version)
        if folder := scenario_folder_files(files, key):
            return folder
    return {}


def write_suite_edit(
    environment: HostedHarnessJob,
    suite: list[dict[str, Any]],
    *,
    user: Any,
    restored_files: Mapping[str, bytes] | None = None,
    keep_equal: bool = False,
) -> DraftWrite | None:
    """A Scenarios-tab edit, written into the suite draft on top of the unsaved changes.

    ``restored_files`` puts a restored case's folder back before the rewrite, which keeps a
    folder only for a scenario the suite names.
    """
    from simulate.services.hosted_harness_gateway import (
        AuthoringArchiveKept,
        _rewritten_authoring_archive,
    )

    # Both refs before the files: an actor edit landing meanwhile fails this write's check.
    refs = draft_refs(environment)
    sides = edit_sides(environment)
    from simulate.services.harness_scenarios import (
        actor_reference_problems,
        with_sessions_to_rewrite,
    )

    before = {
        str(doc.get("scenario_key") or doc.get("name") or ""): doc
        for doc in suite_documents(sides["suite"])
    }
    # Only the scenarios this edit changes are held to the actor list: one sealed earlier that names an actor the
    # list no longer has runs as a recorded scenario problem, and never blocks an edit to another scenario.
    known = actor_ids(sides["environment"])
    problems = [
        one
        for doc in suite
        if doc != before.get(str(doc.get("scenario_key") or doc.get("name") or ""))
        for one in actor_reference_problems(doc, known)
    ]
    if problems:
        raise HostedHarnessError("actor_unknown", "; ".join(problems), status_code=400)
    suite = [
        with_sessions_to_rewrite(
            doc, before.get(str(doc.get("scenario_key") or doc.get("name") or ""))
        )
        for doc in suite
    ]
    if restored_files:
        sides["suite"] = {**restored_files, **sides["suite"]}
    rewritten = _rewritten_authoring_archive(
        archives.pack_archive(sides["suite"]), suite
    )
    if rewritten is None:
        logger.error(
            "harness_amend_archive_kept job=%s: the rewrite would lose files a run needs",
            environment.id,
        )
        raise AuthoringArchiveKept("the change would lose files a run needs")
    body = archives.pack_archive(
        archives.compose(sides["environment"], archives.read_archive(rewritten))
    )
    return _manual_write(
        environment,
        body,
        refs=refs,
        user=user,
        pieces={"suite"},
        # Validated against the actor list: an actor edit landing meanwhile refuses this one.
        checked=set(DRAFT_PIECES),
        conflict_message="the environment was edited elsewhere since you read it; read it again",
        keep_equal=keep_equal,
    )


# --- composing a chat workspace -------------------------------------------------------


def compose_workspace(
    environment: HostedHarnessJob,
    conversation: HostedHarnessConversation,
    *,
    only_draft: str | None = None,
) -> ComposedWorkspace | None:
    """The chat's working files: each piece's fresh draft over the other's default.

    ``only_draft`` overlays that piece's draft only. The drafts it read are recorded for
    the conversation under a new token, which the workspace carries back on publish.
    """
    overlaid = DRAFT_PIECES if only_draft is None else (only_draft,)
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("environment_version", "suite_version")
            .get(id=environment.id)
        )
        if not drafts_apply(locked):
            return None
        effective = {}
        refs = {}
        stale = {}
        drafts: dict[str, Any] = {}
        for piece in DRAFT_PIECES:
            draft = open_draft(locked, piece)
            fresh = draft is not None and not is_stale(draft, locked)
            stale[piece] = draft is not None and not fresh
            if fresh and draft is not None and piece in overlaid:
                drafts[piece] = draft
                effective[piece] = draft
                refs[piece] = DraftRef(str(draft.id), draft.revision)
            else:
                effective[piece] = getattr(locked, f"{piece}_version")
                if piece in overlaid:
                    refs[piece] = NO_DRAFT
        token = uuid.uuid4().hex
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        checkpoints = dict(metadata.get("conversation_checkpoints") or {})
        entry = dict(checkpoints.get(str(conversation.id)) or {})
        entry["draft_basis"] = draft_basis(token, refs)
        checkpoints[str(conversation.id)] = entry
        metadata["conversation_checkpoints"] = checkpoints
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    files = {
        piece: piece_files(locked, piece, version)
        for piece, version in effective.items()
    }
    sealed = None
    for draft in drafts.values():
        kept = (draft.documents or {}).get("workspace_sealed") or {}
        if (kept.get("environment_hash"), kept.get("suite_hash")) == (
            effective["environment"].hash,
            effective["suite"].hash,
        ):
            sealed = _sealed_files(str(kept.get("key") or ""))
            if sealed is not None:
                break
    if sealed is None and metadata.get("default_pair_sealed") is not False:
        key = archives.own_key(
            locked, metadata.get("authoring_object_key"), archives.AUTHORING_KEY_ROOTS
        )
        if key:
            sealed = archives.split_authoring(
                archives.read_archive(archives.get_archive(key))
            ).sealed
    from simulate.services.evidence_drafts import record_start
    from simulate.services.harness_versioning.versions import suite_documents

    record_start(conversation, suite=files["suite"])
    return ComposedWorkspace(
        files=archives.compose(files["environment"], files["suite"], sealed),
        scenario_count=len(suite_documents(files["suite"])),
        refs=refs,
        token=token,
        stale=stale,
    )


def draft_basis(token: str, refs: Mapping[str, DraftRef]) -> dict[str, Any]:
    """The drafts a composed workspace holds, as its conversation records them."""
    return {
        "token": token,
        **{
            piece: {"id": ref.id, "revision": ref.revision}
            for piece, ref in refs.items()
        },
    }


def expected_for(
    published: Mapping[str, Any] | None, token: str
) -> dict[str, DraftRef] | None:
    """The drafts a chat checkpoint was made on, from the token its workspace carries.

    No token: the workspace predates drafts, so it was made on none. A token the server
    no longer holds for this conversation: an outdated composition (``None``).
    """
    if not token:
        return dict.fromkeys(DRAFT_PIECES, NO_DRAFT)
    basis = (published or {}).get("draft_basis") or {}
    if basis.get("token") != token:
        return None
    return {
        piece: DraftRef(basis[piece].get("id"), int(basis[piece].get("revision") or 0))
        for piece in DRAFT_PIECES
        if isinstance(basis.get(piece), dict)
    }


# --- Save, Discard and the step-14 helpers --------------------------------------------


def _not_runnable(piece: str, *, agentless: bool = False) -> HostedHarnessError:
    # Without the agent's runtime facts a run can't prepare the environment itself.
    remedy = (
        "Discard them and make them in chat instead, which prepares them as it saves"
        if agentless
        else "Ask chat to save them again, or turn on bundle preparation"
    )
    return version_error(
        "draft_not_runnable",
        "These changes can't be made live yet: the environment hasn't been prepared "
        f"for them. {remedy}",
        422,
        piece=piece,
    )


def _composed_pair(
    locked: HostedHarnessJob,
    environment_version: Any,
    suite_version: Any,
    sealed: Mapping[str, bytes],
) -> _Pair | None:
    from simulate.services.hosted_harness_gateway import authoring_content_digest

    try:
        tree = archives.compose(
            piece_files(locked, "environment", environment_version),
            piece_files(locked, "suite", suite_version),
            sealed,
        )
    except (S3Error, HostedHarnessError):
        return None
    sealed_body = archives.pack_archive(sealed)
    sealed_key = archives.sealed_key(locked.organization_id, locked.id, sealed_body)
    archives.put_archive(sealed_key, sealed_body)
    body = archives.pack_archive(tree)
    key = archives.pair_key(locked.organization_id, locked.id, body)
    archives.put_archive(key, body)
    return _Pair(
        key=key,
        revision=authoring_content_digest(body),
        sealed=True,
        sealed_key=sealed_key,
    )


def _save_pair(
    locked: HostedHarnessJob,
    metadata: Mapping[str, Any],
    environment_version: Any,
    suite_version: Any,
    drafts: list[Any],
    *,
    piece: str,
    agent_moved: bool = False,
) -> _Pair:
    """The runnable archive of the pair a Save makes the default.

    The chat's own bundle when it resealed it for exactly this pair, else the current
    pair's bundle when the Save changes nothing it seals, else the roll back ladder. A
    run replays the bundle and lays only overlay values over it, so any other change
    takes the ladder. A bundle is sealed for one agent, so a Save that moves the agent
    takes the ladder too.
    """
    if not agent_moved:
        for draft in drafts:
            kept = (draft.documents or {}).get("workspace_sealed") or {}
            if not kept.get("resealed") or (
                kept.get("environment_hash"),
                kept.get("suite_hash"),
            ) != (environment_version.hash, suite_version.hash):
                continue
            sealed = _sealed_files(str(kept.get("key") or ""))
            pair = sealed and _composed_pair(
                locked, environment_version, suite_version, sealed
            )
            if pair:
                return pair
        current = archives.own_key(
            locked, metadata.get("authoring_object_key"), archives.AUTHORING_KEY_ROOTS
        )
        default_suite = locked.suite_version
        default = _default_authoring(locked)
        target_environment = piece_files(locked, "environment", environment_version)
        if (
            default is not None
            and default_suite is not None
            and suite_version.id == default_suite.id
            and all(
                path.startswith("sources/")
                for path in target_environment.keys() ^ default.environment.keys()
                | {
                    path
                    for path in target_environment.keys() & default.environment.keys()
                    if target_environment[path] != default.environment[path]
                }
            )
        ):
            pair = _composed_pair(
                locked, environment_version, suite_version, default.sealed
            )
            if pair is not None:
                return pair
        if (
            current
            and metadata.get("default_pair_sealed") is not False
            and environment_version.id == locked.environment_version_id
            and default_suite is not None
            and bool(suite_version.certify_hash)
            and suite_version.certify_hash == default_suite.certify_hash
        ):
            try:
                sealed = _sealed(
                    locked,
                    archives.split_authoring(
                        archives.read_archive(archives.get_archive(current))
                    ),
                    metadata,
                )
            except (S3Error, HostedHarnessError):
                sealed = {}
            if SEALED_MANIFEST in sealed:
                pair = _composed_pair(
                    locked, environment_version, suite_version, sealed
                )
                if pair is not None:
                    return pair
    try:
        return pair_archive(locked, metadata, environment_version, suite_version, piece)
    except HostedHarnessError as exc:
        if exc.code != "rollback_unavailable":
            raise
        raise _not_runnable(piece, agentless=_default_runtime(locked) is None) from exc


def activate_drafts(
    locked: HostedHarnessJob,
    pieces: set[str],
    *,
    origin: str | None,
    user: Any,
    agent_version: Any = None,
    nudge: Any = None,
    hold_owner: Any = None,
) -> dict[str, tuple[Any, bool]]:
    """Make the locked environment's open drafts of ``pieces`` its defaults.

    A draft identical to an active version reuses that version. Returns each piece's
    new default and whether it was created. With ``agent_version`` the agent moves in
    the same default move. The caller holds the environment lock and has checked the
    drafts are fresh.
    """
    from simulate.services.harness_agent_versions import fill_agent_pin

    require_no_rebuild(locked, piece=next(iter(sorted(pieces))), owner=hold_owner)
    drafts = {}
    for piece in DRAFT_PIECES:
        if piece in pieces:
            draft = open_draft(locked, piece, lock=True)
            if draft is None:
                raise version_error(
                    "draft_not_found", "No unsaved changes", 404, piece=piece
                )
            drafts[piece] = draft
    current = {piece: getattr(locked, f"{piece}_version") for piece in DRAFT_PIECES}
    twins = {
        piece: active_twin(piece_model(piece), locked, draft.hash, draft.hash_kind)
        for piece, draft in drafts.items()
    }
    targets = {
        piece: twins.get(piece) or drafts.get(piece) or current[piece]
        for piece in DRAFT_PIECES
    }
    if agent_version is None:
        # A save made before its environment was pinned is the pin's version.
        fill_agent_pin(locked)
    outgoing_agent = locked.agent_version_id
    agent_moved = agent_version is not None and agent_version.id != outgoing_agent
    if agent_moved:
        locked.agent_version = agent_version
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    pair = _save_pair(
        locked,
        metadata,
        targets["environment"],
        targets["suite"],
        list(drafts.values()),
        piece=next(iter(drafts)),
        agent_moved=agent_moved,
    )
    result: dict[str, tuple[Any, bool]] = {}
    for piece, draft in drafts.items():
        twin = twins[piece]
        if twin is not None:
            discard_version(draft, user=user, reused_version_id=str(twin.id))
            result[piece] = (twin, False)
            continue
        default = current[piece]
        documents = dict(draft.documents or {})
        if piece == "environment":
            diff, draft.summary = environment_change(
                default, documents.get("contract") or {}, documents
            )
            draft.agent_version_id = (
                agent_version.id if agent_version is not None else outgoing_agent
            )
        else:
            diff, draft.summary = suite_change(
                default,
                documents.get("scenarios") or [],
                origin or draft.origin,
                documents.get("dropped"),
            )
            draft.authored_against = targets["environment"]
        draft.diff = diff
        # The hand-edit ledger is the draft's undo list; a saved version never carries it.
        if HAND_EDITS in (draft.documents or {}):
            draft.documents = {
                key: value
                for key, value in draft.documents.items()
                if key != HAND_EDITS
            }
        draft.parent = default
        draft.status = VersionStatus.ACTIVE
        draft.version_number = next_number(piece_model(piece), locked)
        draft.origin = origin or draft.origin
        if user is not None:
            draft.created_by = user
        if nudge is not None:
            draft.nudge = nudge
        draft.save()
        result[piece] = (draft, True)
    suite, suite_created = result.get("suite", (None, False))
    make_defaults(
        locked,
        targets,
        pair=pair,
        payload=payload,
        metadata=metadata,
        created_suite=suite if suite_created else None,
        moved={
            piece
            for piece in DRAFT_PIECES
            if targets[piece].id != getattr(current[piece], "id", None)
        },
        outgoing_agent_version_id=outgoing_agent,
        carry_proofs=True,
    )
    return result


def make_defaults(
    locked: HostedHarnessJob,
    targets: Mapping[str, Any],
    *,
    pair: Any,
    payload: dict[str, Any],
    metadata: dict[str, Any],
    created_suite: Any,
    moved: set[str],
    outgoing_agent_version_id: Any,
    carry_proofs: bool = False,
) -> None:
    """Make ``targets`` (each piece's version) the environment's defaults with ``pair``
    as their runnable archive: the one step a Save and a validated promotion share. A
    Save (``carry_proofs``) carries its unchanged cases' proofs; a promotion records the
    proofs its validation made."""
    for version in (targets["environment"], targets["suite"]):
        note_revision(version, pair.revision)
    if created_suite is not None:
        # Paired while the old suite is still the default, as a recorded save pairs.
        paired = member_rows(
            locked, (created_suite.documents or {}).get("scenarios") or []
        )
        add_members(created_suite, paired)
        if carry_proofs:
            # A Save proves nothing new: its unchanged cases keep their proofs on this
            # version, and an edited case has none until it is validated.
            carried = _carried_proofs(targets["environment"], paired)
            if carried:
                record_proofs(created_suite, targets["environment"], carried, locked)
    set_defaults(
        locked,
        payload,
        metadata,
        targets["environment"],
        targets["suite"],
        pair,
        pieces=moved,
        outgoing_agent_version_id=outgoing_agent_version_id,
    )


def _replayed(locked: HostedHarnessJob, saved: Mapping[str, Any]) -> dict[str, Any]:
    return {
        piece: piece_model(piece)._base_manager.get(job=locked, id=version_id)
        for piece, version_id in saved.items()
    }


def saved_body(locked: HostedHarnessJob, saved: Mapping[str, Any]) -> dict[str, Any]:
    from simulate.services.harness_versioning import read

    return {
        "saved": {
            piece: read._piece_item(
                version,
                getattr(locked, f"{piece}_version_id"),
                suite=piece == "suite",
            )
            for piece, version in saved.items()
        },
        "versions": read.list_versions(locked),
    }


def require_source_scenario_pair(
    locked: HostedHarnessJob, revisions: Mapping[str, int | None]
) -> None:
    # The generation worker takes this same owner lock when recording the suite draft.
    environment_draft = open_draft(locked, "environment")
    if environment_draft is None:
        return
    state = HarnessSourceScenarioGeneration.State
    generations = HarnessSourceScenarioGeneration.objects.filter(
        review__owner=locked,
        basis__environment__id=str(environment_draft.id),
    )
    if generations.filter(state__in=(state.QUEUED, state.RUNNING)).exists():
        raise version_error(
            "source_generation_in_progress",
            "Wait for scenario generation to finish before saving.",
            409,
            piece="suite",
        )
    from simulate.services.harness_source_generation import refused_before_generation

    # A generation refused for unsaved scenario edits before any paid call generated
    # nothing to pair with, so Save of those edits is not held for it.
    latest = next(
        (
            one
            for one in generations.order_by("-basis__environment__revision").values(
                "state", "error", "basis", "result"
            )
            if not refused_before_generation(one)
        ),
        None,
    )
    if latest is None:
        return
    if latest["state"] != state.COMPLETED:
        raise version_error(
            "source_generation_not_ready",
            "Prepare the sources again or discard the draft before saving.",
            409,
            piece="suite",
        )
    generated_draft = latest["result"]["suite_draft"]
    generated_basis = latest["basis"]
    agent = str(locked.agent_version_id) if locked.agent_version_id else None
    authoring_key = ((locked.payload or {}).get("metadata") or {}).get(
        "authoring_object_key"
    )
    suite = open_draft(locked, "suite")
    if (
        "environment" not in revisions
        or "suite" not in revisions
        or suite is None
        or generated_basis.get("agent_version_id") != agent
        or generated_basis.get("authoring_key") != authoring_key
        or str(suite.id) != generated_draft["id"]
        or suite.revision < generated_draft["revision"]
        or revisions["suite"] != suite.revision
    ):
        raise version_error(
            "draft_changed",
            "Review and save the Environment and its generated scenarios together.",
            409,
            piece="suite",
        )


def replayed_save(
    locked: HostedHarnessJob,
    idempotency_key: str,
    pieces: set[str] | None = None,
    request: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The answer of the Save this key already made, or ``None`` for a new key; a key used for other ``pieces``, or
    for another ``request`` (the operation and what it named), is refused."""
    metadata = (locked.payload or {}).get("metadata") or {}
    earlier = (metadata.get("draft_saves") or {}).get(idempotency_key)
    if not isinstance(earlier, dict):
        return None
    if (pieces is not None and set(earlier.get("pieces") or {}) != pieces) or (
        earlier.get("request") or None
    ) != (dict(request) if request else None):
        raise HostedHarnessError(
            "idempotency_key_reused",
            "This request key was already used for another save; save again",
            status_code=409,
        )
    return saved_body(locked, _replayed(locked, earlier["pieces"]))


def remember_save(
    locked: HostedHarnessJob,
    idempotency_key: str,
    activated: Mapping[str, tuple[Any, bool]],
    request: Mapping[str, Any] | None = None,
) -> None:
    """Keep what a Save made under its key, so a repeat answers the same; only the newest are kept."""
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    saves = {
        key: entry
        for key, entry in (metadata.get("draft_saves") or {}).items()
        if isinstance(entry, dict)
    }
    saves[idempotency_key] = {
        "pieces": {piece: str(version.id) for piece, (version, _) in activated.items()},
        "at": timezone.now().isoformat(),
        **({"request": dict(request)} if request else {}),
    }
    newest = sorted(saves.items(), key=lambda item: str(item[1].get("at") or ""))
    metadata["draft_saves"] = dict(newest[-DRAFT_SAVES_KEPT:])
    payload["metadata"] = metadata
    locked.payload = payload
    locked.save(update_fields=["payload", "updated_at"])


def _archived_tokens(
    locked: HostedHarnessJob, scenarios: list[dict[str, Any]]
) -> set[str]:
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning.versions import archived_keys

    return {scenario_token(key) for key in archived_keys(locked, scenarios)}


def _archive_kept_refused() -> HostedHarnessError:
    return version_error(
        "scenario_files_missing",
        "Saving would leave a scenario without its files; ask the builder chat to remove the archived case.",
        409,
        piece="suite",
    )


def without_archived(
    locked: HostedHarnessJob, files: dict[str, bytes]
) -> dict[str, bytes]:
    """A drafted suite's files without its archived scenarios, for Validate to build from: Save leaves an archived
    case out of the suite whichever way it saves. The draft itself is not written."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.hosted_harness_gateway import _rewritten_authoring_archive

    scenarios = suite_documents(files)
    archived = _archived_tokens(locked, scenarios)
    if not archived:
        return files
    kept = [
        one
        for one in scenarios
        if scenario_token(one.get("scenario_key")) not in archived
    ]
    rewritten = _rewritten_authoring_archive(archives.pack_archive(files), kept)
    if rewritten is None:
        raise _archive_kept_refused()
    return archives.read_archive(rewritten)


def drop_archived(locked: HostedHarnessJob, draft: Any, *, user: Any) -> Any:
    """The suite draft without the scenarios archived since it was opened, rewritten when it held any.

    Archiving changes no draft, so Save is where an archived case leaves the suite."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.hosted_harness_gateway import AuthoringArchiveKept

    scenarios = (draft.documents or {}).get("scenarios") or []
    archived = _archived_tokens(locked, scenarios)
    if not archived:
        return draft
    kept = [
        dict(one)
        for one in suite_documents(edit_sides(locked)["suite"])
        if scenario_token(one.get("scenario_key")) not in archived
    ]
    try:
        write_suite_edit(locked, kept, user=user, keep_equal=True)
    except AuthoringArchiveKept as exc:
        raise _archive_kept_refused() from exc
    rewritten = open_drafts(locked, {"suite"})["suite"]
    # This internal edit keeps review changes for surviving items and drops archived ones.
    if "review_changes" in (draft.documents or {}):
        rewritten.documents["review_changes"] = [
            one
            for one in (draft.documents["review_changes"] or [])
            if not (
                isinstance(one, dict)
                and one.get("kind") == "scenario"
                and scenario_token(one.get("key")) in archived
            )
        ]
        rewritten.save(update_fields=["documents", "updated_at"])
    return rewritten


def save_drafts(
    environment: HostedHarnessJob,
    requests: Mapping[str, SaveRequest],
    *,
    idempotency_key: str,
    user: Any,
    for_agent_fix: bool = False,
) -> dict[str, Any]:
    """Make every requested draft live together; the same key repeats the same Save.

    Where the environment's pairings can be validated, a reviewed draft goes through Validate and its candidates are
    saved instead (`validation_required`); a plain Save of an undecided draft works as before. An agent fix's own save
    is gated by readiness, not by Validate: its runs measure the cases it adds.
    """
    pieces = set(requests)
    from simulate.services.public_benchmarks import assert_benchmark_mutable

    assert_benchmark_mutable(environment)
    with transaction.atomic():
        locked = lock_environment(environment)
        replayed = replayed_save(locked, idempotency_key, pieces)
        if replayed is not None:
            return replayed
        first = next(piece for piece in DRAFT_PIECES if piece in pieces)
        require_idle(locked, first)
        from simulate.services.harness_scenario_actions import require_no_validation

        require_no_validation(locked)
        require_source_scenario_pair(
            locked, {piece: one.expected_revision for piece, one in requests.items()}
        )
        require_no_fix_waiting(locked)
        expected_review_digest = next(
            (
                one.expected_review_digest
                for one in requests.values()
                if one.expected_review_digest
            ),
            None,
        )
        if not for_agent_fix and must_validate(locked, expected_review_digest):
            raise version_error(
                "validation_required",
                "Validate these changes first (via Validate in the UI or"
                " POST .../drafts/validate/), then save the validated versions.",
                409,
            )
        opened = open_drafts(locked, pieces)
        require_saveable(
            locked,
            opened,
            expected_revisions={
                piece: request.expected_revision for piece, request in requests.items()
            },
        )
        for piece, draft in opened.items():
            if str(requests[piece].expected_parent_id or "") != str(
                draft.parent_id or ""
            ):
                raise edits_moved(piece)
        apply_review(locked, pieces, expected_review_digest=expected_review_digest)
        # Drop archived cases from the composed suite, not from the diff the person reviewed.
        composed = open_drafts(locked, pieces)
        if "suite" in composed:
            composed["suite"] = drop_archived(locked, composed["suite"], user=user)
        drafts = {piece: draft.id for piece, draft in composed.items()}
        before = {piece: getattr(locked, f"{piece}_version_id") for piece in pieces}
        from simulate.services.hosted_harness import refuse_ungradable_suite_version

        activated = activate_drafts(locked, pieces, origin=None, user=user)
        refuse_ungradable_suite_version(
            activated["suite"][0] if "suite" in activated else locked.suite_version,
            (
                activated["environment"][0]
                if "environment" in activated
                else locked.environment_version
            ),
        )
        name_saved(
            activated,
            name=next((one.name for one in requests.values() if one.name), ""),
        )
        remember_save(locked, idempotency_key, activated)
        # Candidates an earlier Validate built from these drafts are now out of date.
        discard_candidates(locked)
        transaction.on_commit(lambda: retire_chat_runtime(locked))
    actor = getattr(user, "id", None)
    for piece, (version, created) in activated.items():
        logger.info(
            "harness_draft_saved environment=%s piece=%s draft=%s version=%s reused=%s",
            locked.id,
            piece,
            drafts[piece],
            version.id,
            not created,
        )
        if created:
            logger.info(
                "harness_version_created environment=%s piece=%s version=%s",
                locked.id,
                piece,
                version.id,
            )
        if before[piece] != version.id:
            logger.info(
                "harness_default_moved piece=%s from=%s to=%s actor=%s",
                piece,
                before[piece],
                version.id,
                actor,
            )
    return saved_body(locked, {piece: one for piece, (one, _) in activated.items()})


def discard_draft(environment: HostedHarnessJob, piece: str, *, user: Any) -> bool:
    """Set the piece's open draft aside; ``False`` when there was none."""
    with transaction.atomic():
        locked = lock_environment(environment)
        require_no_rebuild(locked, piece=piece)
        require_chat_idle(locked)
        if piece == "suite":
            from simulate.services.hosted_harness_conversation import (
                record_failed_changes,
            )

            # A discarded change that could not be applied is no longer pending, draft or not.
            record_failed_changes(locked, [])
        draft = open_draft(locked, piece, lock=True)
        if draft is None:
            return False
        discard_version(draft, user=user)
        # Candidates built from these edits go with them.
        discard_candidates(locked)
        transaction.on_commit(lambda: retire_chat_runtime(locked))
    logger.info(
        "harness_draft_discarded environment=%s piece=%s reason=user", locked.id, piece
    )
    return True


def restore_draft(
    locked: HostedHarnessJob,
    piece: str,
    *,
    draft_id: Any,
    archive_object_key: str,
    revision: int,
    last_edited_by_id: Any,
    origin: str | None = None,
) -> Any:
    """Bring a set-aside draft back from its archive; the caller holds the lock. Its
    revision moves past both, so no workspace composed on either still matches."""
    draft = (
        piece_model(piece)
        ._base_manager.select_for_update()
        .get(job=locked, id=draft_id, deleted=False)
    )
    draft.origin = origin or draft.origin
    default = getattr(locked, f"{piece}_version")
    head = HostedHarnessJob.no_workspace_objects.get(id=locked.id)
    files = archives.read_archive(archives.get_archive(archive_object_key))
    other = "suite" if piece == "environment" else "environment"
    sides = {
        piece: piece_side(files, piece),
        other: piece_files(head, other, getattr(head, f"{other}_version")),
    }
    tree = archives.compose(sides["environment"], sides["suite"])
    _split, prepared = prepare_tree(locked, tree)
    values = draft_content(
        locked, piece, prepared, origin=draft.origin, default=draft.parent or default
    )
    if piece == "suite":
        values["documents"]["pairs"] = _pairs(locked, prepared.scenarios)
        values["documents"]["exempt_keys"] = sorted(exempted_keys(draft))
    # Where each change came from and what the person decided on it come back with the draft.
    for kept in ("provenance", "review", HAND_EDITS):
        if (draft.documents or {}).get(kept):
            values["documents"][kept] = draft.documents[kept]
    for name, value in values.items():
        setattr(draft, name, value)
    draft.status = VersionStatus.DRAFT
    draft.discard_reason = None
    draft.revision = max(draft.revision, revision) + 1
    draft.last_edited_by_id = last_edited_by_id
    draft.save()
    return draft


# --- reads ----------------------------------------------------------------------------


def _changes(draft: Any, piece: str) -> dict[str, int]:
    diff = draft.diff if isinstance(draft.diff, dict) else {}

    def size(*values: Any) -> int:
        return sum(len(one) for one in values if isinstance(one, (list, dict)))

    if piece == "suite":
        return {
            "added": size(diff.get("added")),
            "removed": size(diff.get("removed")),
            "changed": size(diff.get("changed")),
        }
    contract = diff.get("contract") or {}
    tools = contract.get("tools") or {}
    rules = contract.get("rules") or {}
    sub_goals = diff.get("sub_goals") or {}
    files = diff.get("files") or {}
    actors = diff.get("actors") or {}
    return {
        "actors": size(
            actors.get("added"), actors.get("removed"), actors.get("changed")
        ),
        "tools": size(tools.get("added"), tools.get("removed"), tools.get("changed")),
        "rules": size(rules.get("added"), rules.get("removed")),
        "contract_fields": size(contract.get("fields")),
        "sub_goals": size(
            sub_goals.get("added"), sub_goals.get("removed"), sub_goals.get("changed")
        ),
        "world_files": size(
            files.get("added"), files.get("removed"), files.get("changed")
        ),
    }


def _hand_edits(draft: Any) -> list[dict[str, Any]]:
    """The environment draft's hand edits, oldest first, as the Save bar lists them for undo."""
    from simulate.services.harness_versioning import read

    ledger = hand_edit_ledger(draft)
    ids = {str(one["by"]) for one in ledger if one.get("by")}
    people = (
        {
            str(person.id): person
            for person in get_user_model()._default_manager.filter(id__in=ids)
        }
        if ids
        else {}
    )
    return [
        {
            "id": str(one["id"]),
            "kind": str(one.get("kind") or ""),
            "op": str(one.get("op") or ""),
            "summary": str(one.get("summary") or ""),
            "at": one.get("at"),
            "by": read._person(people.get(str(one.get("by") or ""))),
        }
        for one in ledger
    ]


def _draft_item(
    draft: Any, environment: HostedHarnessJob, *, set_aside: bool = False
) -> dict[str, Any]:
    from simulate.services.harness_versioning import read

    piece = piece_of(draft)
    default = getattr(environment, f"{piece}_version")
    return {
        **read._piece_item(
            draft,
            getattr(environment, f"{piece}_version_id"),
            suite=piece == "suite",
        ),
        "stale": is_stale(draft, environment),
        "revision": draft.revision,
        "last_edited_by": read._person(draft.last_edited_by),
        "updated_at": draft.updated_at.isoformat(),
        "parent_label": read._label(getattr(draft.parent, "version_number", None)),
        "default_label": read._label(getattr(default, "version_number", None)),
        "changes": _changes(draft, piece),
        "hand_edits": _hand_edits(draft)
        if piece == "environment" and not set_aside
        else [],
    }


def must_validate(
    environment: HostedHarnessJob, expected_review_digest: str | None = None
) -> bool:
    """Whether a Save of the open drafts must go through Validate first: where the environment's pairings can be
    validated, once a change was reviewed, or always while Validate before Save is required."""
    return validation_available(environment) and bool(
        expected_review_digest
        or any_decision(environment)
        or settings.HARNESS_REQUIRE_VALIDATE_BEFORE_SAVE
    )


def list_drafts(environment: HostedHarnessJob) -> dict[str, Any]:
    """The open drafts the Save bar shows, and drafts an update set aside."""
    environment = HostedHarnessJob.no_workspace_objects.select_related(
        "environment_version", "suite_version"
    ).get(id=environment.id)
    related = ("created_by", "last_edited_by", "parent")
    body: dict[str, Any] = {}
    set_aside = []
    for piece in DRAFT_PIECES:
        rows = piece_model(piece).no_workspace_objects.filter(job=environment)
        draft = rows.filter(status=VersionStatus.DRAFT).select_related(*related).first()
        body[piece] = _draft_item(draft, environment) if draft is not None else None
        set_aside.extend(
            rows.filter(
                status=VersionStatus.DISCARDED,
                discard_reason=DiscardReason.SET_ASIDE_BY_REBUILD,
            )
            .select_related(*related)
            .order_by("-updated_at")[:SET_ASIDE_SHOWN]
        )
    set_aside.sort(key=lambda one: one.updated_at, reverse=True)
    body["set_aside"] = [
        _draft_item(one, environment, set_aside=True)
        for one in set_aside[:SET_ASIDE_SHOWN]
    ]
    entry = live_set(environment)
    body["validation"] = validation_state(environment, entry)
    body["candidates"] = (
        {f"{piece}_version_id": version_id_of(entry, piece) for piece in DRAFT_PIECES}
        if entry is not None
        else None
    )
    body["validation_required"] = must_validate(environment)
    return body


def _behavioural_member_content(content: Mapping[str, Any] | None) -> dict[str, Any]:
    """Scenario content excluding non-behavioural metadata (rename, sources, must_pass)."""
    from simulate.constants.harness_environment import NON_BEHAVIOURAL_SCENARIO_FIELDS

    if not isinstance(content, Mapping):
        return {}
    return {
        field: value
        for field, value in content.items()
        if field not in NON_BEHAVIOURAL_SCENARIO_FIELDS
    }


def draft_rows(environment: HostedHarnessJob):
    """The suite draft's scenarios as list rows, numbered as Save will number them;
    ``None`` without a fresh suite draft or once drafts no longer apply."""
    from simulate.services.harness_scenarios import (
        ScenarioRows,
        as_member,
        scenario_fields,
    )

    if not drafts_apply(environment):
        return None
    head = environment_head(environment)
    draft = fresh_draft(head, "suite") if head is not None else None
    if head is None or draft is None:
        return None
    documents = draft.documents or {}
    pairs = documents.get("pairs") or []
    by_token = {document_token(one): one for one in documents.get("scenarios") or []}
    rows = {
        str(row.id): row
        for row in HostedHarnessScenario.all_objects.filter(
            job_id=environment.id
        ).select_related("scenario", "call_execution")
    }
    changed_row_ids = [
        pair["row_id"]
        for pair in pairs
        if pair.get("change") == "changed" and pair.get("row_id")
    ]
    saved_contents = (
        {
            str(scenario_id): content
            for scenario_id, content in HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=head.suite_version_id,
                scenario_id__in=changed_row_ids,
            ).values_list("scenario_id", "content")
        }
        if changed_row_ids and head.suite_version_id
        else {}
    )
    shown = ScenarioRows()
    for pair in pairs:
        document = by_token.get(document_token({"scenario_key": pair.get("doc_key")}))
        if document is None:
            continue
        row = rows.get(str(pair.get("row_id") or ""))
        if row is not None:
            one = as_member(row, document)
            one.number = pair["number"]
        else:
            one = HostedHarnessScenario(
                id=uuid.uuid5(uuid.NAMESPACE_URL, f"{draft.id}:{pair['key']}"),
                job_id=environment.id,
                scenario_key=pair["key"],
                number=pair["number"],
                **scenario_fields(document, pair["key"]),
            )
        change = pair.get("change")
        one.draft_change = change
        # Carry unsaved citations, must-pass, and negative controls onto draft rows before Save.
        one.draft_sources = list(document.get("sources") or [])
        one.draft_must_pass = document.get("must_pass") is True
        one.draft_negative_controls = [
            dict(control)
            for control in document.get("negative_controls") or []
            if isinstance(control, Mapping)
        ]
        if change == "added":
            one.draft_behavioural_change = True
            one.draft_sources_changed = bool(one.draft_sources)
        elif change == "changed":
            saved = saved_contents.get(str(pair.get("row_id") or ""))
            one.draft_behavioural_change = saved is None or (
                _behavioural_member_content(saved)
                != _behavioural_member_content(_member_content(document))
            )
            saved_sources = (
                list(saved.get("sources") or []) if isinstance(saved, Mapping) else []
            )
            one.draft_sources_changed = saved is None or (
                saved_sources != one.draft_sources
            )
        else:
            one.draft_behavioural_change = False
            one.draft_sources_changed = False
        shown.append(one)
    shown.draft = {"id": str(draft.id), "revision": draft.revision}
    return shown


def draft_keys(environment: HostedHarnessJob, keys: Iterable[str]) -> set[str]:
    """Which of ``keys`` the suite draft's scenarios hold, without loading its rows."""
    if not drafts_apply(environment):
        return set()
    head = environment_head(environment)
    draft = fresh_draft(head, "suite") if head is not None else None
    if draft is None:
        return set()
    documents = draft.documents or {}
    tokens = {document_token(one) for one in documents.get("scenarios") or []}
    wanted = set(keys)
    return {
        str(pair["key"])
        for pair in documents.get("pairs") or []
        if str(pair.get("key")) in wanted
        and document_token({"scenario_key": pair.get("doc_key")}) in tokens
    }


def draft_changes(environment: HostedHarnessJob) -> dict[str, Any]:
    """What the unsaved scenarios add, drop and change against the default, by number."""
    rows = draft_rows(environment)
    head = environment_head(environment)
    if rows is None:
        return {
            "scenario_count": HostedHarnessScenario.no_workspace_objects.filter(
                job_id=environment.id
            ).count(),
            "added": [],
            "removed": [],
            "changed": [],
        }
    kept = {
        str(row.id)
        for row in rows
        if getattr(row, "draft_change", None) in ("changed", "unchanged")
    }
    members = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=head.suite_version_id
    ).values_list("scenario_id", "number", "scenario_key", "content")

    def named(row: Any) -> dict[str, Any]:
        return {"number": row.number, "name": row.name or row.scenario_key}

    return {
        "scenario_count": len(rows),
        "added": [named(row) for row in rows if row.draft_change == "added"],
        "removed": sorted(
            (
                {
                    "number": number,
                    "name": (content.get("name") if isinstance(content, dict) else None)
                    or key,
                }
                for scenario_id, number, key, content in members
                if str(scenario_id) not in kept
            ),
            key=lambda one: one["number"] or 0,
        ),
        "changed": [named(row) for row in rows if row.draft_change == "changed"],
    }


def any_fresh_draft(environment: HostedHarnessJob) -> bool:
    if not drafts_apply(environment):
        return False
    head = environment_head(environment)
    return any(ref.id is not None for ref in draft_refs(head).values())


def command_author(payload: Mapping[str, Any], environment: HostedHarnessJob) -> Any:
    """The person a server-stamped command came from, if a member of the
    environment's organization."""
    author_id = (payload or {}).get("_author_id")
    if not author_id:
        return None
    try:
        author = get_user_model()._default_manager.filter(id=author_id).first()
    except (ValidationError, ValueError):
        return None
    if author is None or author.get_membership_level(environment.organization) is None:
        return None
    return author
