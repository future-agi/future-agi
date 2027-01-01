"""Graded exits (SPEC §3.3, §5.5): yank and its undo, unlist, unrank, remove, restore, suspend, verify."""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial

from django.db import connection, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from omega_hub.errors import HubError
from omega_hub.models import AuditEvent, BlockedDigest, Entry, Publisher, Version
from omega_hub.services import audit, blocklist, cache_keys, notify, tokens
from omega_hub.services.publish import refresh_entry

UNRANK_REASONS = (
    "rules change not yet met",
    "quality",
    "misleading listing",
    "under investigation",
    "other",
)
# The nightly retention run deletes a removed entry's files after this many days.
REMOVED_DAYS = 90
SUSPENSION_CATEGORY = "breaks Hub rules"


def text(value, name: str, low: int = 1, high: int = 2000) -> str:
    if not isinstance(value, str) or not low <= len(value.strip()) <= high:
        raise HubError("OMEGA_HUB_INVALID", 400, f"{name} is {low}-{high} characters")
    return value.strip()


def locked_entry(entry: Entry) -> Entry:
    """The entry as it is now, locked. The caller was let in for the publisher that the entry had
    before the wait, so one that has just moved to another publisher is refused."""
    locked = Entry.objects.select_for_update().get(pk=entry.pk)
    if locked.publisher_id != entry.publisher_id:
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "This entry has just moved to another publisher. Open it again.",
        )
    return locked


def locked_publisher(publisher: Publisher) -> Publisher:
    """The publisher as it is now, locked for a change of its entries too. The weaker lock lets
    somebody who already holds one of the entries finish; the stronger one ends in a deadlock."""
    return Publisher.objects.select_for_update(no_key=True).get(pk=publisher.pk)


def _locked(version: Version) -> Version:
    """The version and its entry as they are now, both locked. The entry comes first, as when a
    version is published or the entry unlisted, so what somebody else just saved is not lost."""
    entry = locked_entry(version.entry)
    version = Version.objects.select_for_update(of=("self",)).get(pk=version.pk)
    version.entry = entry
    return version


@transaction.atomic
def yank_version(user, version: Version, reason, *, by_maintainer: bool) -> Version:
    reason = text(reason, "reason", 4, 500)
    version = _locked(version)
    if version.status == Version.Status.YANKED:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "This version is already yanked.")
    if version.status != Version.Status.APPROVED:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, f"version is {version.status}")
    version.status = Version.Status.YANKED
    version.yanked_reason, version.yanked_by, version.yanked_at = (
        reason,
        user,
        timezone.now(),
    )
    version.save()
    refresh_entry(version.entry)
    audit.record(
        "version.yanked",
        target_type="version",
        target_id=version.pk,
        actor=user,
        publisher=version.entry.publisher,
        data={
            "ref": f"{version.entry.ref}@{version.version}",
            "reason": reason,
            "byMaintainer": by_maintainer,
        },
    )
    if by_maintainer:
        notify.moderation(
            "yanked",
            publisher=version.entry.publisher,
            ref=f"{version.entry.ref}@{version.version}",
            reason=reason,
        )
    return version


@transaction.atomic
def unyank_version(user, version: Version, note) -> Version:
    """Undo a yank, by a maintainer: the same approved files count for `latest` again."""
    note = text(note, "note")
    version = _locked(version)
    if version.status == Version.Status.APPROVED:
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "This version is not yanked. Somebody may have undone it already.",
        )
    if version.status != Version.Status.YANKED:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, f"version is {version.status}")
    if blocklist.is_blocked(version.digest, version.bundle_sha256):
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "The files of this version are on the blocklist. Lift that block first.",
        )
    version.status = Version.Status.APPROVED
    version.yanked_reason, version.yanked_by, version.yanked_at = "", None, None
    version.save()
    refresh_entry(version.entry)
    ref = f"{version.entry.ref}@{version.version}"
    audit.record(
        "version.unyanked",
        target_type="version",
        target_id=version.pk,
        actor=user,
        publisher=version.entry.publisher,
        data={"ref": ref, "note": note[:500]},
    )
    notify.moderation("yank undone", publisher=version.entry.publisher, ref=ref)
    return version


@transaction.atomic
def unlist_entry(user, entry: Entry, note: str = "") -> Entry:
    entry = locked_entry(entry)
    if entry.status != Entry.Status.LISTED:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, f"entry is {entry.status}")
    entry.status = Entry.Status.UNLISTED
    entry.removed_category, entry.removed_at = "publisher's request", timezone.now()
    entry.save()
    audit.record(
        "entry.unlisted",
        target_type="entry",
        target_id=entry.pk,
        actor=user,
        publisher=entry.publisher,
        data={"ref": entry.ref, "note": (note or "")[:500]},
    )
    cache_keys.invalidate_listing()
    return entry


@transaction.atomic
def unrank(user, entry: Entry, reason, note) -> Entry:
    if reason not in UNRANK_REASONS:
        raise HubError(
            "OMEGA_HUB_INVALID", 400, f"reason is one of: {', '.join(UNRANK_REASONS)}"
        )
    note = text(note, "note")
    entry = locked_entry(entry)
    if not entry.ranked:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "already unranked")
    entry.ranked = False
    entry.unranked_reason, entry.unranked_note, entry.unranked_by, entry.unranked_at = (
        reason,
        note,
        user,
        timezone.now(),
    )
    entry.save()
    audit.record(
        "entry.unranked",
        target_type="entry",
        target_id=entry.pk,
        actor=user,
        publisher=entry.publisher,
        data={"ref": entry.ref, "reason": reason},
    )
    notify.moderation(
        "not ranked", publisher=entry.publisher, ref=entry.ref, reason=reason
    )
    cache_keys.invalidate_listing()
    return entry


@transaction.atomic
def rerank(user, entry: Entry, note) -> Entry:
    note = text(note, "note")
    entry = locked_entry(entry)
    if entry.ranked:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "already ranked")
    entry.ranked = True
    entry.unranked_reason = entry.unranked_note = ""
    entry.save()
    audit.record(
        "entry.reranked",
        target_type="entry",
        target_id=entry.pk,
        actor=user,
        publisher=entry.publisher,
        data={"ref": entry.ref},
    )
    notify.moderation("ranked again", publisher=entry.publisher, ref=entry.ref)
    cache_keys.invalidate_listing()
    return entry


@transaction.atomic
def remove_entry(
    user, entry: Entry, category, note, *, suspended: Publisher | None = None
) -> Entry:
    """Remove an entry; suspended names the publisher whose suspension does it, who gets
    one email for all of their entries."""
    category = blocklist.check_category(category)
    note = text(note, "note")
    entry = locked_entry(entry)
    if entry.status == Entry.Status.REMOVED:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "already removed")
    was = entry.status
    entry.status = Entry.Status.REMOVED
    entry.removed_category, entry.removed_note, entry.removed_by, entry.removed_at = (
        category,
        note,
        user,
        timezone.now(),
    )
    entry.save()
    entry.versions.update(status=Version.Status.REMOVED)
    audit.record(
        "entry.removed",
        target_type="entry",
        target_id=entry.pk,
        actor=user,
        publisher=entry.publisher,
        data={
            "ref": entry.ref,
            "category": category,
            "was": was,
            "suspended": str(suspended.pk) if suspended is not None else None,
        },
    )
    blocklist.block_entry(entry, user, category, note)
    if suspended is None:
        notify.moderation(
            "removed", publisher=entry.publisher, ref=entry.ref, reason=category
        )
    cache_keys.invalidate_listing()
    return entry


@transaction.atomic
def restore_entry(
    user,
    entry: Entry,
    note,
    *,
    removed_at: str | None = None,
    blocked_versions: list[str] | None = None,
    only_removed: bool = False,
) -> Entry:
    """Undo a removal: the entry is again what it was. One that its publisher had unlisted before
    stays unlisted, and only a second restore, of the unlisted entry, makes it public. `removed_at`
    is the time on the page the maintainer decided on, so nobody takes that second step unseen.
    `blocked_versions` are the ones that page named: their files are blocked for another reason,
    so they stay off the Hub, and nobody finds that out only afterwards. `only_removed` refuses that
    second step, for a caller whose page does not show that the entry is only unlisted now."""
    note = text(note, "note")
    entry = locked_entry(entry)
    if entry.status == Entry.Status.LISTED:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "This entry is on the Hub already.")
    if removed_at and (
        entry.removed_at is None or removed_at != entry.removed_at.isoformat()
    ):
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "This entry has changed since you opened its page. "
            "Look at what the page says now before you restore it.",
        )
    if entry.publisher.suspended_at is not None:
        raise HubError(
            "OMEGA_HUB_PUBLISHER_SUSPENDED", 409, "unsuspend the publisher first"
        )
    off = blocklist.blocked_versions([entry])
    names = [version.version for version in off]
    if len(off) == entry.versions.count():
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "The files of every version are on the blocklist for another reason, so there is "
            "nothing to restore. Lift that block on the Blocklist page first.",
        )
    if names != (blocked_versions or []):
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            f"The files of {', '.join(names)} are on the blocklist for another reason and would "
            "stay off the Hub. Restore the entry on its page, which names them."
            if names
            else "The blocklist has changed since you opened this page. "
            "Look at what the page says now before you restore the entry.",
        )
    if only_removed and entry.status != Entry.Status.REMOVED:
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "This entry is not removed any more. Its publisher had unlisted it, so restore it on "
            "its page only when they want it public again.",
        )
    entry = _restore(user, entry, note, off)
    _bring_back_left_off(blocklist.lift_entries([entry], user), user)
    said = []
    if names:
        said.append(f"Still off the Hub, its files are blocked: {', '.join(names)}.")
    if entry.status == Entry.Status.UNLISTED:
        said.append("It is unlisted again, as it was before the removal.")
    notify.moderation(
        "restored", publisher=entry.publisher, ref=entry.ref, reason=" ".join(said)
    )
    return entry


def _restore(user, entry: Entry, note: str, off: list[Version]) -> Entry:
    """`off`: the versions that stay removed, because their files are blocked."""
    unlisted = unlisted_before(entry)
    for version in entry.versions.all():
        if version in off:
            version.status = Version.Status.REMOVED
        else:
            version.status = _status_before(version)
        version.save(update_fields=["status", "updated_at"])
    entry.status = Entry.Status.LISTED
    entry.removed_category = entry.removed_note = ""
    entry.removed_at = None
    entry.save()
    refresh_entry(entry)
    if unlisted:
        entry.status = Entry.Status.UNLISTED
        entry.removed_category = "publisher's request"
        entry.removed_at = _unlisted_at(entry)
        entry.save()
        cache_keys.invalidate_listing()
    audit.record(
        "entry.restored",
        target_type="entry",
        target_id=entry.pk,
        actor=user,
        publisher=entry.publisher,
        data={
            "ref": entry.ref,
            "status": str(entry.status),
            "blockedVersions": [version.version for version in off],
        },
    )
    return entry


def _status_before(version: Version) -> str:
    return Version.Status.YANKED if version.yanked_at else Version.Status.APPROVED


@transaction.atomic
def block_files(user, *, category, note, **files) -> tuple[BlockedDigest, list[str]]:
    """Block files by hand. A version that has them comes off the Hub at once, also a yanked one,
    which could still be downloaded by its number. Gives the block and the versions."""
    row = blocklist.add_bare(user, category=category, note=note, **files)
    same = Q()
    if row.digest:
        same |= Q(digest=row.digest)
    if row.bundle_sha256:
        same |= Q(bundle_sha256=row.bundle_sha256)
    on_offer = Version.objects.filter(same).exclude(status=Version.Status.REMOVED)
    entries = Entry.objects.select_for_update(of=("self",)).select_related("publisher")
    off = []
    for entry in (
        entries.filter(pk__in=on_offer.values("entry_id"))
        .exclude(status=Entry.Status.REMOVED)
        .order_by("pk")
    ):
        for version in on_offer.filter(entry=entry).order_by("semver_key"):
            version.status = Version.Status.REMOVED
            version.save(update_fields=["status", "updated_at"])
            ref = f"{entry.ref}@{version.version}"
            off.append(ref)
            audit.record(
                "version.blocked",
                target_type="version",
                target_id=version.pk,
                actor=user,
                publisher=entry.publisher,
                data={"ref": ref, "category": row.category},
            )
            notify.moderation(
                "taken off the Hub",
                publisher=entry.publisher,
                ref=ref,
                reason=row.category,
            )
        refresh_entry(entry)
    return row, off


@transaction.atomic
def lift_block(user, block_id) -> BlockedDigest:
    """Lift one block. A version that is off the Hub because of it is again what it was, unless
    another block is left on its files."""
    row = blocklist.lift(user, block_id)
    _bring_back_left_off([row], user)
    return row


def _bring_back_left_off(lifted: list[BlockedDigest], user) -> None:
    """The versions that only these blocks kept off an entry of the Hub come back, once the lift is
    saved and each entry in a step of its own. Somebody may hold the entry now, also a restore that
    has looked at the blocks already. The step waits for them and then looks at the blocks itself;
    to wait here could end in a deadlock with a restore, which holds an entry and wants the blocks."""
    files = Q(digest__in=[row.digest for row in lifted if row.digest]) | Q(
        bundle_sha256__in=[row.bundle_sha256 for row in lifted if row.bundle_sha256]
    )
    left_off = Version.objects.filter(files, status=Version.Status.REMOVED)
    for entry_id in sorted(set(left_off.values_list("entry_id", flat=True))):
        transaction.on_commit(partial(_bring_back, entry_id, user), robust=True)


@transaction.atomic
def _bring_back(entry_id, user) -> None:
    entry = (
        Entry.objects.select_for_update(of=("self",))
        .select_related("publisher")
        .filter(pk=entry_id)
        .exclude(status=Entry.Status.REMOVED)
        .first()
    )
    if entry is None:
        return
    still = blocklist.blocked_versions([entry])
    off = entry.versions.filter(status=Version.Status.REMOVED).order_by("semver_key")
    back = [version for version in off if version not in still]
    for version in back:
        version.status = _status_before(version)
        version.save(update_fields=["status", "updated_at"])
        ref = f"{entry.ref}@{version.version}"
        audit.record(
            "version.unblocked",
            target_type="version",
            target_id=version.pk,
            actor=user,
            publisher=entry.publisher,
            data={"ref": ref},
        )
        notify.moderation("back on the Hub", publisher=entry.publisher, ref=ref)
    if back:
        refresh_entry(entry)


@transaction.atomic
def suspend_publisher(user, publisher: Publisher, note) -> Publisher:
    note = text(note, "note")
    publisher = locked_publisher(publisher)
    if publisher.tier == Publisher.Tier.OFFICIAL:
        raise HubError(
            "OMEGA_HUB_FORBIDDEN", 403, "the Official publisher cannot be suspended"
        )
    if publisher.suspended_at is not None:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "already suspended")
    publisher.suspended_at, publisher.suspended_reason = timezone.now(), note
    publisher.save()
    audit.record(
        "publisher.suspended",
        target_type="publisher",
        target_id=publisher.pk,
        actor=user,
        publisher=publisher,
        data={"handle": publisher.handle},
    )
    # All of them locked first: whoever changes one finishes, and what they did is seen here.
    entries = Entry.objects.select_for_update().filter(publisher=publisher)
    for entry in entries.order_by("pk"):
        if entry.status != Entry.Status.REMOVED:
            remove_entry(user, entry, SUSPENSION_CATEGORY, note, suspended=publisher)
    tokens.revoke_all_for_publisher(publisher, user)
    notify.moderation(
        "publisher suspended",
        publisher=publisher,
        ref=publisher.handle,
        reason=SUSPENSION_CATEGORY,
    )
    return publisher


def files_may_be_gone(publisher: Publisher) -> bool:
    """Whether the retention run may have deleted what the suspension removed."""
    since = publisher.suspended_at
    return since is not None and timezone.now() - since >= timedelta(days=REMOVED_DAYS)


def _removed_since(publisher: Publisher, since: datetime) -> QuerySet[Entry]:
    """The removed entries of the publisher, and those that a suspension of it removed before a
    maintainer moved them to another publisher. While that one is suspended itself, its entries
    cannot come back, so they are left out."""
    marked = AuditEvent.objects.filter(
        action="entry.removed", at__gte=since, data__suspended=str(publisher.pk)
    ).values_list("target_id", flat=True)
    moved = Q(pk__in=list(marked), publisher__suspended_at__isnull=True)
    return (
        Entry.objects.select_related("publisher")
        .filter(Q(publisher=publisher) | moved)
        .filter(status=Entry.Status.REMOVED, removed_at__gte=since)
        .order_by("name")
    )


def called(entry: Entry, publisher: Publisher) -> str:
    """An entry in a list about this publisher: its name, or its whole reference elsewhere."""
    return entry.name if entry.publisher_id == publisher.pk else entry.ref


def _came_removed(publisher: Publisher) -> list[Entry]:
    """The entries that came from another publisher while its suspension kept them removed. When that
    one ended they could not come back under this suspended publisher, so the end of this suspension
    decides about them."""
    since = timezone.now() - timedelta(days=REMOVED_DAYS)
    entries = Entry.objects.select_related("publisher").filter(
        publisher=publisher, status=Entry.Status.REMOVED, removed_at__gte=since
    )
    undecided = blocklist.left_undecided(entries.values_list("pk", flat=True))
    return [
        entry
        for entry in entries
        if undecided.get(str(entry.pk), str(publisher.pk)) != str(publisher.pk)
    ]


def waiting_elsewhere(publisher: Publisher) -> list[Entry]:
    """The entries that this suspension removed and that belong to another suspended publisher now:
    the end of that suspension brings them back."""
    if publisher.suspended_at is None:
        return []
    removals = AuditEvent.objects.filter(
        action="entry.removed",
        at__gte=publisher.suspended_at,
        data__suspended=str(publisher.pk),
    )
    moved = Entry.objects.select_related("publisher").filter(
        pk__in=list(removals.values_list("target_id", flat=True)),
        status=Entry.Status.REMOVED,
        publisher__suspended_at__isnull=False,
    )
    entries = list(moved.exclude(publisher=publisher).order_by("name"))
    latest = audit.latest("entry.removed", (entry.pk for entry in entries))
    ours = str(publisher.pk)
    return [e for e in entries if latest[str(e.pk)].data.get("suspended") == ours]


def removed_by_suspension(publisher: Publisher) -> list[Entry]:
    """The entries that this suspension removed, wherever they are now, and those that came here
    removed by another one. One that was removed for its own reason is not among them, whenever that
    was."""
    if publisher.suspended_at is None:
        return []
    entries = list(_removed_since(publisher, publisher.suspended_at))
    removals = audit.latest("entry.removed", (entry.pk for entry in entries))

    def ours(entry: Entry) -> bool:
        removal = removals.get(str(entry.pk))
        if removal is None:
            return False
        if "suspended" in (removal.data or {}):
            return bool(removal.data["suspended"] == str(publisher.pk))
        # Removed before the mark was written down: the suspension gave its own words, and the
        # entry was this publisher's then.
        words = (SUSPENSION_CATEGORY, publisher.suspended_reason)
        return (
            removal.publisher_id == publisher.pk
            and (entry.removed_category, entry.removed_note) == words
        )

    found = [entry for entry in entries if ours(entry)]
    return sorted([*found, *_came_removed(publisher)], key=lambda entry: entry.name)


def left_by_suspension(publisher: Publisher) -> list[Entry]:
    """The entries that an earlier suspension removed, that nobody restored, and whose files are
    still kept."""
    since = timezone.now() - timedelta(days=REMOVED_DAYS)
    entries = list(_removed_since(publisher, since))
    removals = audit.latest("entry.removed", (entry.pk for entry in entries))
    return [
        entry
        for entry in entries
        if (removal := removals.get(str(entry.pk)))
        and (removal.data or {}).get("suspended") == str(publisher.pk)
    ]


def unlisted_before(entry: Entry) -> bool:
    """Whether a removed entry was off the Hub already, because its publisher wanted that."""
    if entry.status != Entry.Status.REMOVED:
        return False
    removal = audit.latest("entry.removed", [entry.pk]).get(str(entry.pk))
    return removal is not None and _was_unlisted(entry, removal)


def _unlisted_at(entry: Entry) -> datetime:
    """When the publisher took the entry off the Hub. Until now a restore wrote such a row as well,
    with one of these notes and in the name of the maintainer."""
    again = ("unlisted before the removal", "unlisted before the suspension")
    rows = AuditEvent.objects.filter(
        target_type="entry", target_id=str(entry.pk), action="entry.unlisted"
    ).exclude(data__note__in=again)
    row = rows.order_by("-at").first()
    return row.at if row is not None else timezone.now()


def _was_unlisted(entry: Entry, removal: AuditEvent) -> bool:
    """Whether the publisher had unlisted the entry when it was removed."""
    was = (removal.data or {}).get("was")
    if was is not None:
        return bool(was == Entry.Status.UNLISTED)
    # Removed before the state was written down: unlisted, and nothing listed it again.
    events = AuditEvent.objects.filter(target_type="entry", target_id=str(entry.pk))
    unlisted = events.filter(action="entry.unlisted").order_by("-at").first()
    return (
        unlisted is not None
        and not events.filter(action="entry.restored", at__gt=unlisted.at).exists()
        and not entry.versions.filter(approved_at__gt=unlisted.at).exists()
    )


def _one_end_at_a_time() -> None:
    """What an end can bring back depends on which other suspensions last, by the same files or by
    an entry that moved. So of two ends at the same moment the second one waits here, before it
    reads anything or locks a row, until the first is saved."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", ["omega-hub-unsuspend"]
        )


def _held_for_the_end(publisher: Publisher) -> tuple[Publisher, list[Entry]]:
    """The suspended publisher, and what its suspension removed, both locked. Publishers first, then
    entries, each by key: the order of a suspension, a rename and a move. Whoever changed one of them
    finishes first, so the list is read again under the locks."""
    _one_end_at_a_time()
    seen = Publisher.objects.get(pk=publisher.pk)
    entries = removed_by_suspension(seen)
    publishers = {seen.pk, *(entry.publisher_id for entry in entries)}
    held = {
        row.pk: row
        for row in Publisher.objects.select_for_update(no_key=True)
        .filter(pk__in=publishers)
        .order_by("pk")
    }
    keys = [entry.pk for entry in entries]
    locked = {
        row.pk
        for row in Entry.objects.select_for_update().filter(pk__in=keys).order_by("pk")
    }
    publisher = held[seen.pk]
    if publisher.suspended_at is None or publisher.suspended_at != seen.suspended_at:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "not suspended")
    return publisher, [
        entry for entry in removed_by_suspension(publisher) if entry.pk in locked
    ]


@transaction.atomic
def unsuspend_publisher(
    user,
    publisher: Publisher,
    note,
    *,
    restore_entries: bool | None = None,
    shown: list[str] | None = None,
) -> Publisher:
    """End a suspension. `restore_entries` is the maintainer's choice about the entries that can come
    back; without one they stay removed, but nobody left them on purpose. `shown` are the ones that
    the page offered, so nobody decides about an entry unseen."""
    note = text(note, "note")
    publisher, entries = _held_for_the_end(publisher)
    gone = files_may_be_gone(publisher)
    blocked = blocklist.blocked_besides(entries)
    can = [entry for entry in entries if not gone and entry.pk not in blocked]
    if shown is not None and set(map(str, shown)) != {
        called(entry, publisher) for entry in can
    }:
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "Which entries can come back has changed since you opened this page. "
            "Look at what it says now before you end the suspension.",
        )
    back = can if restore_entries else []
    left_on_purpose = can if restore_entries is False else []
    publisher.suspended_at, publisher.suspended_reason = None, ""
    publisher.save()
    audit.record(
        "publisher.unsuspended",
        target_type="publisher",
        target_id=publisher.pk,
        actor=user,
        publisher=publisher,
        data={
            "handle": publisher.handle,
            "entriesRemoved": len(entries),
            "entriesRestored": len(back),
            "leftOnPurpose": len(left_on_purpose),
        },
    )
    # Decided for each of these, so their blocks go on counting, also against the same files of
    # another entry. The ones that could not come back were not decided about.
    for entry in left_on_purpose:
        audit.record(
            "entry.left_removed",
            target_type="entry",
            target_id=entry.pk,
            actor=user,
            publisher=entry.publisher,
            data={"ref": entry.ref, "suspended": str(publisher.pk)},
        )
    off: list[Version] = []
    if back:
        back = [locked_entry(entry) for entry in back]
        off = blocklist.blocked_versions(back)
        for entry in back:
            _restore(user, entry, note, [v for v in off if v.entry_id == entry.pk])
        _bring_back_left_off(blocklist.lift_entries(back, user), user)
    # The email is about the publisher's own entries, not about one that belongs to another now.
    own = [entry for entry in entries if entry.publisher_id == publisher.pk]
    restored = [entry.ref for entry in own if entry in back]
    left = [entry.ref for entry in own if entry not in back]
    notify.unsuspended(
        publisher,
        restored=restored,
        removed=[] if gone else left,
        gone=left if gone else [],
        off=[
            f"{entry.ref}@{version.version}"
            for entry in own
            for version in off
            if version.entry_id == entry.pk
        ],
        days=REMOVED_DAYS,
    )
    return publisher


@transaction.atomic
def set_verified(user, publisher: Publisher, verified: bool, note) -> Publisher:
    note = text(note, "note")
    publisher = Publisher.objects.select_for_update().get(pk=publisher.pk)
    if publisher.tier == Publisher.Tier.OFFICIAL:
        raise HubError(
            "OMEGA_HUB_FORBIDDEN", 403, "the Official tier is set by the seed only"
        )
    # "Not verified" on a waiting request turns it down; there was no badge to take away.
    declined = (
        not verified
        and publisher.tier == Publisher.Tier.COMMUNITY
        and publisher.verification_request is not None
    )
    publisher.tier = Publisher.Tier.VERIFIED if verified else Publisher.Tier.COMMUNITY
    publisher.verified_at = timezone.now() if verified else None
    publisher.verified_by = user if verified else None
    publisher.verification_note = note
    publisher.verification_request = None
    publisher.save()
    if verified:
        action, told = "publisher.verified", "verified publisher"
    elif declined:
        action, told = (
            "publisher.verification_declined",
            "verification request declined",
        )
    else:
        action, told = "publisher.unverified", "verification removed"
    audit.record(
        action,
        target_type="publisher",
        target_id=publisher.pk,
        actor=user,
        publisher=publisher,
        data={"handle": publisher.handle},
    )
    notify.moderation(
        told,
        publisher=publisher,
        ref=publisher.handle,
        note=note,
    )
    cache_keys.invalidate_listing()
    return publisher
