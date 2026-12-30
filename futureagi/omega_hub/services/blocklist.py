"""The blocklist (SPEC §3.4, §9.5 `omega-hub-blocklist/v1`). Public rows never carry the note."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from omega_hub.errors import HubError
from omega_hub.models import AuditEvent, BlockedDigest, Entry, Version
from omega_hub.services import audit, cache_keys

SCHEMA = "omega-hub-blocklist/v1"
CATEGORIES = (
    "security issue",
    "licence issue",
    "breaks Hub rules",
    "publisher's request",
)
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def check_category(category) -> str:
    if category not in CATEGORIES:
        raise HubError(
            "OMEGA_HUB_INVALID", 400, f"category is one of: {', '.join(CATEGORIES)}"
        )
    return str(category)


def block_entry(entry: Entry, user, category: str, note: str) -> int:
    rows = [
        BlockedDigest(
            digest=version.digest,
            bundle_sha256=version.bundle_sha256,
            entry=entry,
            version=version,
            category=category,
            note=note,
            added_by=user,
        )
        for version in entry.versions.all()
    ]
    BlockedDigest.objects.bulk_create(rows)
    audit.record(
        "blocklist.added",
        target_type="entry",
        target_id=entry.pk,
        actor=user,
        publisher=entry.publisher,
        data={
            "ref": entry.ref,
            "versions": [
                row.version.version for row in rows if row.version is not None
            ],
            "category": category,
        },
    )
    cache_keys.invalidate_blocklist()
    return len(rows)


def _active_on(files: Iterable[tuple]) -> QuerySet[BlockedDigest]:
    """The active blocks on these files, given as pairs of digest and bundle_sha256."""
    files = list(files)
    return BlockedDigest.objects.filter(lifted_at__isnull=True).filter(
        Q(digest__in={digest for digest, _ in files if digest})
        | Q(bundle_sha256__in={bundle for _, bundle in files if bundle})
    )


def left_undecided(entry_ids: Iterable) -> dict[str, str]:
    """Those of the entries that a suspension removed which has ended, and that only stayed removed
    because they could not come back then: the publisher that was suspended, by the entry's key. Not
    one that a maintainer left on purpose, and not one where nobody wrote that down."""
    removals = {
        entry: removal
        for entry, removal in audit.latest("entry.removed", entry_ids).items()
        if (removal.data or {}).get("suspended")
    }
    left = audit.latest("entry.left_removed", removals)
    ends = audit.ends_of_suspensions(
        {str(removal.data["suspended"]) for removal in removals.values()}
    )

    def undecided(entry: str, removal: AuditEvent) -> bool:
        if entry in left and left[entry].at >= removal.at:
            return False
        after = ends.get(str(removal.data["suspended"]), [])
        end = next((row for row in after if row.at >= removal.at), None)
        return end is not None and "leftOnPurpose" in (end.data or {})

    return {
        entry: str(removal.data["suspended"])
        for entry, removal in removals.items()
        if undecided(entry, removal)
    }


def _forgotten(rows: list[BlockedDigest]) -> list[BlockedDigest]:
    """Those of the blocks that say nothing against the files any more, because their entry was left
    undecided. Every block on an entry whose publisher is suspended now counts, whoever had it
    before."""
    free = Entry.objects.filter(
        pk__in={row.entry_id for row in rows if row.entry_id},
        publisher__suspended_at__isnull=True,
    )
    entries = left_undecided(free.values_list("pk", flat=True))
    return [row for row in rows if str(row.entry_id) in entries]


def _others_with_the_files_of(entries: list[Entry]) -> list[BlockedDigest]:
    """The forgotten blocks on the files of these entries, each left with another entry."""
    files = Version.objects.filter(entry__in=entries).values_list(
        "digest", "bundle_sha256"
    )
    return _forgotten(list(_active_on(files).exclude(entry__in=entries)))


def freed_by(entries: list[Entry]) -> list[str]:
    """The removed entries that nothing holds back any more once the blocks of these are gone or
    forgotten."""
    if not entries:
        return []
    keys = {row.entry_id for row in _others_with_the_files_of(entries)}
    found = list(Entry.objects.select_related("publisher").filter(pk__in=keys))
    free = blocked_besides(found) - blocked_besides([*entries, *found])
    return sorted(entry.ref for entry in found if entry.pk in free)


def lift_entries(entries: list[Entry], user) -> list[BlockedDigest]:
    """Lift what the removals of these entries put on the blocklist, and what was forgotten there on
    the same files with another entry. The rows are locked by key, so that two restores which need
    the same ones wait for each other."""
    own = BlockedDigest.objects.filter(entry__in=entries, lifted_at__isnull=True)
    keys = {row.pk for row in (*own, *_others_with_the_files_of(entries))}
    rows = list(
        BlockedDigest.objects.select_for_update(of=("self",))
        .select_related("entry__publisher")
        .filter(pk__in=keys, lifted_at__isnull=True)
        .order_by("pk")
    )
    if not rows:
        return []
    BlockedDigest.objects.filter(pk__in=[row.pk for row in rows]).update(
        lifted_at=timezone.now(), lifted_by=user
    )
    restored = {entry.pk: entry.ref for entry in entries}
    because = {
        value: restored[entry]
        for entry, *values in Version.objects.filter(entry__in=entries).values_list(
            "entry_id", "digest", "bundle_sha256"
        )
        for value in values
        if value
    }
    lifted: dict[Entry, list[BlockedDigest]] = {}
    for row in rows:
        if row.entry is not None:
            lifted.setdefault(row.entry, []).append(row)
    for entry, its in lifted.items():
        data: dict[str, object] = {"ref": entry.ref, "rows": len(its)}
        if entry.pk not in restored:
            files = (its[0].digest or "", its[0].bundle_sha256 or "")
            data["restored"] = because.get(files[0]) or because.get(files[1])
        audit.record(
            "blocklist.lifted",
            target_type="entry",
            target_id=entry.pk,
            actor=user,
            publisher=entry.publisher,
            data=data,
        )
    cache_keys.invalidate_blocklist()
    return rows


@transaction.atomic
def add_bare(user, *, digest=None, bundle_sha256=None, category, note) -> BlockedDigest:
    check_category(category)
    if digest is None and bundle_sha256 is None:
        raise HubError("OMEGA_HUB_INVALID", 400, "give digest or bundleSha256")
    if digest is not None and not DIGEST.match(str(digest)):
        raise HubError("OMEGA_HUB_INVALID", 400, "digest is sha256:<64 hex>")
    if bundle_sha256 is not None and not SHA256.match(str(bundle_sha256)):
        raise HubError("OMEGA_HUB_INVALID", 400, "bundleSha256 is 64 hex characters")
    if not isinstance(note, str) or not note.strip():
        raise HubError("OMEGA_HUB_INVALID", 400, "a note is required")
    row = BlockedDigest.objects.create(
        digest=digest,
        bundle_sha256=bundle_sha256,
        category=category,
        note=note.strip(),
        added_by=user,
    )
    audit.record(
        "blocklist.added",
        target_type="blocked_digest",
        target_id=row.pk,
        actor=user,
        data={"digest": digest, "bundleSha256": bundle_sha256, "category": category},
    )
    cache_keys.invalidate_blocklist()
    return row


@transaction.atomic
def lift(user, block_id) -> BlockedDigest:
    # Locked, so that of two presses at once the second sees the lift of the first and records nothing.
    row = (
        BlockedDigest.objects.select_for_update(of=("self",))
        .filter(pk=block_id)
        .first()
    )
    if row is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404)
    if row.lifted_at is None:
        row.lifted_at, row.lifted_by = timezone.now(), user
        row.save(update_fields=["lifted_at", "lifted_by"])
        audit.record(
            "blocklist.lifted",
            target_type="blocked_digest",
            target_id=row.pk,
            actor=user,
            data={"digest": row.digest, "bundleSha256": row.bundle_sha256},
        )
        cache_keys.invalidate_blocklist()
    return row


def is_blocked(
    digest: str | None = None,
    bundle_sha256: str | None = None,
    *,
    besides: Entry | None = None,
) -> bool:
    """`besides`: leave out the blocks that a restore of this entry lifts."""
    active = BlockedDigest.objects.filter(lifted_at__isnull=True)
    if besides is not None:
        active = active.exclude(entry=besides)
    return bool(digest and active.filter(digest=digest).exists()) or bool(
        bundle_sha256 and active.filter(bundle_sha256=bundle_sha256).exists()
    )


def blocked_versions(entries: list[Entry]) -> list[Version]:
    """The versions with files on the blocklist for another reason than the removal of one of
    `entries`: a restore of them all would make these files public."""
    versions = list(
        Version.objects.filter(entry__in=entries).order_by("entry_id", "semver_key")
    )
    files = [(version.digest, version.bundle_sha256) for version in versions]
    active = list(_active_on(files).exclude(entry__in=entries))
    forgotten = set(_forgotten(active))
    blocked = {
        value
        for row in active
        if row not in forgotten
        for value in (row.digest, row.bundle_sha256)
        if value
    }
    return [
        version
        for version in versions
        if blocked.intersection((version.digest, version.bundle_sha256))
    ]


def blocked_besides(entries: list[Entry]) -> set:
    """The keys of the entries that the end of a suspension leaves removed because of their files.
    A yanked version does not keep its entry away: nobody gets it by default, only by its number."""
    return {
        version.entry_id
        for version in blocked_versions(entries)
        if version.yanked_at is None
    }


def versions_of(rows: list[BlockedDigest]) -> dict:
    """The version that each block is about, by the key of the block. One that was set by hand only
    has the files."""
    bare = [row for row in rows if row.version_id is None]
    files = {
        value for row in bare for value in (row.digest, row.bundle_sha256) if value
    }
    by_file = {}
    for version in Version.objects.select_related("entry__publisher").filter(
        Q(digest__in=files) | Q(bundle_sha256__in=files)
    ):
        by_file[version.digest] = by_file[version.bundle_sha256] = version
    found = {row.pk: row.version for row in rows if row.version is not None}
    for row in bare:
        same = by_file.get(row.digest or "") or by_file.get(row.bundle_sha256 or "")
        if same is not None:
            found[row.pk] = same
    return found


def reason_against(version: Version) -> str | None:
    """The public category of the newest block on the files of a version."""
    rows = _active_on([(version.digest, version.bundle_sha256)])
    return rows.order_by("-added_at").values_list("category", flat=True).first()


def build_document() -> dict:
    by_entry: dict[str, dict] = {}
    bare = []
    rows = (
        BlockedDigest.objects.select_related("entry__publisher", "version")
        .filter(lifted_at__isnull=True)
        .order_by("added_at")
    )
    for row in rows:
        if row.entry_id:
            item = by_entry.setdefault(
                str(row.entry_id),
                {
                    "ref": row.entry.ref if row.entry is not None else None,
                    "versions": [],
                    "digests": [],
                    "bundleSha256": [],
                    "category": row.category,
                    "at": row.added_at.date().isoformat(),
                },
            )
            if row.version is not None:
                item["versions"].append(row.version.version)
            if row.digest:
                item["digests"].append(row.digest)
            if row.bundle_sha256:
                item["bundleSha256"].append(row.bundle_sha256)
        else:
            bare.append(
                {
                    "digest": row.digest,
                    "bundleSha256": row.bundle_sha256,
                    "category": row.category,
                    "at": row.added_at.date().isoformat(),
                }
            )
    latest = rows.order_by("-added_at").first()
    return {
        "schema": SCHEMA,
        "generatedAt": (latest.added_at if latest else timezone.now())
        .replace(microsecond=0)
        .isoformat(),
        "entries": sorted(by_entry.values(), key=lambda item: item["ref"]),
        "digests": bare,
    }


def _document_and_etag() -> tuple[bytes, str]:
    # generatedAt is the newest row's time, so the ETag changes only when the list does.
    body = json.dumps(build_document(), sort_keys=True, ensure_ascii=False).encode()
    return body, '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def document_and_etag() -> tuple[bytes, str]:
    return cache_keys.kept(cache_keys.BLOCKLIST, _document_and_etag)
