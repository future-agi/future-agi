"""Who may change the shared workspace memory the assistant reads.

Workspace memory is shared: every member's chat loads it into the assistant's
context. Changing it is a workspace write, so it follows the same rule as
every other workspace write: members, admins and owners may change it,
viewers may only read it. The rule applies to every conversation, whatever
the request or the history behind it.
"""

from typing import Any

import structlog

logger = structlog.get_logger(__name__)

SHARED_MEMORY_WRITE_DENIED = (
    "Your role in this workspace is read-only, so shared workspace memory "
    "was not changed. Ask a workspace admin for the Member role."
)


def can_change_shared_memory(user: Any, workspace: Any) -> bool:
    """Whether ``user`` may save or remove shared memory in ``workspace``."""
    if user is None or workspace is None:
        return False
    if not getattr(user, "is_authenticated", False):
        return False
    allowed: bool = bool(user.can_write_to_workspace(workspace))
    return allowed


# ---------------------------------------------------------------------------
# Provenance: when loaded memory holds changes in a Falcon turn
# ---------------------------------------------------------------------------
#
# Memory text reaches every later chat in the workspace, and content from
# stored records is treated as data. A memory is trusted only while every
# contribution to it came from an active organization Admin or Owner, or from
# the user whose chat loads it. Any other loaded memory makes what the
# assistant writes in that turn unclean and, while review_gate_on(),
# starts the turn with tools that change data held (ee.falcon_ai.tool_guard).

MEMORY_APPROVE_DENIED = "Only an organization Admin or Owner can approve memory."


def _admin_ids(organization: Any, user_ids: set[str]) -> set[str]:
    """Which of ``user_ids`` are active Admins or Owners of ``organization`` now."""
    if not user_ids or organization is None:
        return set()
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    memberships = OrganizationMembership.no_workspace_objects.filter(
        organization=organization,
        user_id__in=list(user_ids),
        is_active=True,
        user__is_active=True,
    )
    return {
        str(m.user_id) for m in memberships if (m.level_or_legacy or 0) >= Level.ADMIN
    }


def active_admin_ids(organization: Any, user_ids: set[str]) -> set[str]:
    """Which of ``user_ids`` are active Admins or Owners of ``organization`` now.

    Shared by memory provenance and connector trust (ee.falcon_ai.mcp_tools).
    """
    return _admin_ids(organization, {str(u) for u in user_ids if u})


def is_active_admin(user: Any, organization: Any) -> bool:
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False
    return str(user_id) in _admin_ids(organization, {str(user_id)})


def record_memory_write(
    memory: Any, user: Any, organization: Any, *, clean_input: bool
) -> None:
    """Update ``memory``'s provenance for a write by ``user`` (not saved here).

    ``clean_input``: the text came straight from a person (the memory API),
    or from an assistant turn that held nothing and had no untrusted input.

    Each save decides: a write by an active Admin or Owner from clean input
    leaves the memory trusted (its saved text is wholly that write, so the
    earlier contributions and any approval no longer describe it); a write by
    a member below Admin, or from input that was not clean, marks it for
    review (needs_review). Provenance is recorded whatever
    ``review_gate_on`` says; the setting decides only whether a marked
    memory holds changes in a turn.
    """
    by = str(user.id) if getattr(user, "id", None) is not None else None
    adding = memory._state.adding
    trusted_write = bool(clean_input) and is_active_admin(user, organization)
    entry = {"by": by, "clean": bool(clean_input)}
    if adding:
        # The list covers the memory's whole text history from here on, so
        # the self-writer rule in memory_is_trusted may rely on it.
        entry["created"] = True
    if adding or trusted_write:
        contributions = [entry]
    else:
        contributions = list(memory.contributions or []) + [entry]
    if trusted_write and not adding:
        memory.approved_by = None
        memory.approved_at = None
    memory.needs_review = not trusted_write
    # Bounded; a dropped entry only removes a writer who could have made the
    # memory untrusted, so when entries are dropped needs_review is set.
    if len(contributions) > 50:
        # Dropping the oldest entries also drops the "created" marker, so the
        # self-writer rule no longer applies.
        contributions = contributions[-50:]
        memory.needs_review = True
    memory.contributions = contributions


def save_memory_text(
    *,
    workspace: Any,
    organization: Any,
    user: Any,
    key: str,
    value: str,
    source: str,
    clean_input: bool,
):
    """Create or update a memory and record the write's provenance.

    Returns (memory, created). Used by the save_memory tool and the memory API
    so every write goes through ``record_memory_write``. A deleted memory that
    still holds ``key`` gives it up: the new memory gets a new ID and none of
    the deleted one's provenance. When two first saves of one key race, the
    one that loses the insert updates the row the other created.
    """
    from django.db import IntegrityError

    try:
        return _save_memory_text_once(
            workspace=workspace,
            organization=organization,
            user=user,
            key=key,
            value=value,
            source=source,
            clean_input=clean_input,
        )
    except IntegrityError:
        # Another save created the key after this one looked; this save's
        # transaction rolled back, so it runs again and updates that row.
        return _save_memory_text_once(
            workspace=workspace,
            organization=organization,
            user=user,
            key=key,
            value=value,
            source=source,
            clean_input=clean_input,
        )


def _save_memory_text_once(
    *,
    workspace: Any,
    organization: Any,
    user: Any,
    key: str,
    value: str,
    source: str,
    clean_input: bool,
) -> tuple[Any, bool]:
    """One attempt of ``save_memory_text``, in its own transaction."""
    import uuid

    from django.db import transaction

    from ee.falcon_ai.models import FalconMemory

    with transaction.atomic():
        memory = (
            FalconMemory.no_workspace_objects.select_for_update()
            .filter(workspace=workspace, key=key, deleted=False)
            .first()
        )
        created = memory is None
        if memory is None:
            # The deleted row keeps its place in the (workspace, key) unique
            # constraint: free the key without reusing its public ID.
            for old in FalconMemory.all_objects.select_for_update().filter(
                workspace=workspace, key=key, deleted=True
            ):
                old.key = f"deleted-{uuid.uuid4().hex}"
                old.save(update_fields=["key"])
            memory = FalconMemory(workspace=workspace, key=key)
        memory.value = value
        memory.source = source
        memory.organization = organization
        memory.created_by = user
        record_memory_write(memory, user, organization, clean_input=clean_input)
        memory.value_sha256 = memory_version(value)
        memory.save()
    return memory, created


def memory_version(value: Any) -> str:
    """The version token of a memory's text: SHA-256 of its value.

    The memory API returns it as ``version``; approving a memory requires the
    token of the text the approver saw.
    """
    import hashlib

    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


class MemoryChanged(Exception):
    """The memory's text changed after the approver saw it."""


def approve_memory(memory: Any, user: Any) -> None:
    """An Admin or Owner vouches for the memory's current text (not saved here).

    Earlier contributions are replaced by the approval, so the memory stays
    trusted only while the approver stays an Admin or Owner, its text keeps
    the hash recorded here, and no later write sets needs_review again. The
    approver and time are always overwritten, also when the same text was
    approved before, so a current Admin or Owner can renew an approval whose
    approver lost the role.
    """
    from django.utils import timezone

    memory.needs_review = False
    memory.contributions = []
    memory.approved_by = user
    memory.approved_at = timezone.now()
    memory.value_sha256 = memory_version(memory.value)


def approve_memory_versions(items: Any, *, user: Any, **filters) -> dict:
    """Approve each memory whose text still has the version the approver saw.

    ``items`` is a list of (memory id, version). In one transaction the rows
    are locked; a memory whose current text has the given version is
    approved, and one whose text changed, or that ``filters`` (organization,
    workspace) exclude, is skipped. Nothing else is approved. Each approval
    is logged.

    Returns {"approved": [...], "skipped": [...]} with memory ids as strings.
    The caller checks the user's role.
    """
    from django.db import transaction

    from ee.falcon_ai.models import FalconMemory

    wanted = {}
    for memory_id, version in items:
        wanted[str(memory_id)] = str(version or "")
    result: dict[str, list[str]] = {"approved": [], "skipped": []}
    with transaction.atomic():
        rows = {
            str(m.id): m
            for m in FalconMemory.no_workspace_objects.select_for_update().filter(
                id__in=list(wanted), deleted=False, **filters
            )
        }
        for memory_id, version in wanted.items():
            memory = rows.get(memory_id)
            if memory is None or memory_version(memory.value) != version:
                result["skipped"].append(memory_id)
                continue
            approve_memory(memory, user)
            memory.save(
                update_fields=[
                    "needs_review",
                    "contributions",
                    "approved_by",
                    "approved_at",
                    "value_sha256",
                    "updated_at",
                ]
            )
            result["approved"].append(memory_id)
            logger.info(
                "falcon_memory_approved",
                memory_id=memory_id,
                approver_id=str(getattr(user, "id", "")),
                organization_id=str(memory.organization_id),
                workspace_id=str(memory.workspace_id),
                version=version,
            )
    return result


def approve_memory_version(*, memory_id: Any, version: str, user: Any, **filters):
    """Approve one memory only if its text still matches ``version``.

    Uses ``approve_memory_versions``. Raises ``MemoryChanged`` (changing
    nothing) when the text changed; returns the memory, or None when no
    memory matches.
    """
    from ee.falcon_ai.models import FalconMemory

    try:
        exists = FalconMemory.no_workspace_objects.filter(
            id=memory_id, deleted=False, **filters
        ).exists()
    except (ValueError, TypeError):
        return None
    if not exists:
        return None
    result = approve_memory_versions([(memory_id, version)], user=user, **filters)
    if result["skipped"]:
        raise MemoryChanged
    return FalconMemory.no_workspace_objects.get(id=memory_id)


def memory_is_trusted(memory: Any, user: Any, organization: Any, admins=None) -> bool:
    """Whether a loaded memory may leave the turn's tools unheld for ``user``.

    ``admins``: ids already known to be active Admins or Owners, so a list of
    memories needs one membership query.
    """
    # The text must be the one the last tracked write or approval recorded.
    # A previous release's pod (or any other path) that changes the value
    # leaves the old hash, or none, so the memory is not trusted.
    recorded_hash = getattr(memory, "value_sha256", "") or ""
    if not recorded_hash or recorded_hash != memory_version(memory.value):
        return False
    contributions = [c for c in (memory.contributions or []) if isinstance(c, dict)]
    if len(contributions) != len(memory.contributions or []):
        return False
    # Text that came from stored records (an unclean write) is never trusted,
    # not even for the user whose chat wrote it.
    if any(c.get("clean") is not True for c in contributions):
        return False
    writers = {c.get("by") for c in contributions}
    me = str(getattr(user, "id", "")) or None
    # Self-writer rule, checked after the clean check and before
    # needs_review: text the user wrote themselves, with clean input, cannot
    # raise their own rights, so it does not hold their turn even while it
    # needs review for others. It applies only when the recorded
    # contributions cover the whole text: from creation, or from an approval
    # (by a current Admin or Owner) that vouched for the text before them. A
    # row whose earlier text is unknown (from before provenance was recorded,
    # or with entries dropped) falls through to needs_review.
    approver = getattr(memory, "approved_by_id", None)
    if contributions and me is not None and writers == {me}:
        if contributions[0].get("created") is True:
            return True
        if approver is not None:
            # The approval vouched for the text before these writes, while
            # the approver stays an Admin or Owner.
            known = (
                admins
                if admins is not None
                else _admin_ids(organization, {str(approver)})
            )
            if str(approver) in known:
                return True
    if memory.needs_review:
        return False
    if None in writers:
        return False
    # Writers are recorded as id strings; any other value is no known writer,
    # so it could never be among the Admin ids below.
    named = {w for w in writers if isinstance(w, str)}
    if len(named) != len(writers):
        return False
    recorded = named | ({str(approver)} if approver else set())
    if not recorded:
        return False
    if admins is None:
        admins = _admin_ids(organization, recorded)
    return bool(recorded <= admins)


def _recorded_admins(memories: list, organization: Any) -> set[str]:
    """Active Admins or Owners among everyone recorded on ``memories``."""
    recorded: set[str] = set()
    for memory in memories:
        for c in memory.contributions or []:
            if isinstance(c, dict) and c.get("by"):
                recorded.add(str(c["by"]))
        if getattr(memory, "approved_by_id", None):
            recorded.add(str(memory.approved_by_id))
    return _admin_ids(organization, recorded)


def untrusted_memory_loaded(memories: Any, user: Any, organization: Any) -> bool:
    """True when any of ``memories`` (model instances) is not trusted for ``user``."""
    memories = list(memories)
    if not memories:
        return False
    admins = _recorded_admins(memories, organization)
    return not all(memory_is_trusted(m, user, organization, admins) for m in memories)


def memories_for_review(memories: Any, organization: Any) -> list:
    """The memories in ``memories`` an Admin or Owner should review.

    Those not trusted for a reader who wrote none of them: marked for review,
    text changed outside tracked writes, an unclean write, or an approval or
    writer that is no longer an active Admin or Owner. Each needs an approval
    carrying ``memory_version`` of its text.
    """
    memories = list(memories)
    if not memories:
        return []
    admins = _recorded_admins(memories, organization)
    return [m for m in memories if not memory_is_trusted(m, None, organization, admins)]


def review_gate_on() -> bool:
    """Whether review status arms the turn hold.

    ``settings.FALCON_MEMORY_REVIEW_GATE``, read at each call; the only place
    it is read. On, a loaded memory not trusted for the reader, an offered
    tool of a connector no current approval covers, and a compacted summary
    built from stored content, start the turn with tools that change data
    held. Off, the memory and the summary hold nothing (as before review
    existed) but still make what the assistant writes in that turn unclean,
    and a Falcon chat does not offer an unapproved connector's tools at all
    (ee.falcon_ai.agent). Every memory save still records its provenance, and
    connector approvals and content hashes are still recorded, so turning it
    on needs no backfill. Stored content a tool returns holds changes
    whatever it says, and agent evals leave unapproved connectors out
    whatever it says.
    """
    from django.conf import settings

    return bool(getattr(settings, "FALCON_MEMORY_REVIEW_GATE", False))
