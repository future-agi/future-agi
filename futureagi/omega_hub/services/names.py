"""What the maintainers' tools may be asked for by name, and what a row of the audit log is about.

An audit row keeps the id of its target. Our mails, the pages and the command line name things by
reference instead, so a name is looked up here, following moves, and a row is answered with the
present name of its target."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable

from django.db.models import Q, QuerySet

from omega_hub.errors import HubError, HubMoved
from omega_hub.models import (
    AuditEvent,
    BlockedDigest,
    CheckJob,
    Entry,
    Pick,
    Publisher,
    Report,
    Submission,
    Version,
)
from omega_hub.services import blocklist, refs

FILE = ("digest", "bundle_sha256")


def is_id(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def publisher(handle: str) -> Publisher | None:
    """The publisher with this handle, or with it once."""
    try:
        return refs.publisher_or_moved(handle)
    except HubMoved as moved:
        return Publisher.objects.filter(handle=moved.moved_to).first()
    except HubError:
        return None


def entry(handle: str, name: str) -> Entry | None:
    """The entry at this reference, or once at it."""
    try:
        return refs.entry_or_moved(handle, name)
    except HubMoved as moved:
        handle, _, name = moved.moved_to.partition("/")
        return Entry.objects.filter(publisher__handle=handle, name=name).first()
    except HubError:
        return None


def submissions(owner: Publisher | None, name: str, version: str = "") -> QuerySet:
    """Uploads under a name. One whose checks never passed only has the name that was sent with it."""
    named = Q(name=name) | Q(name__isnull=True, hint_name=name)
    if version:
        named &= Q(version=version) | Q(version__isnull=True, hint_version=version)
    rows = Submission.objects.filter(named)
    return rows if owner is None else rows.filter(publisher=owner)


def _about(entries: Iterable[Entry], uploads: QuerySet, version: str) -> Q:
    """The rows about these entries: themselves and, or only, their versions and uploads."""
    entries = list(entries)
    versions = Version.objects.filter(entry__in=entries)
    if version:
        versions = versions.filter(version=version)
    uploads = Submission.objects.filter(
        Q(pk__in=uploads.values("pk")) | Q(pk__in=versions.values("submission"))
    )
    ids = [
        *versions.values_list("pk", flat=True),
        *uploads.values_list("pk", flat=True),
        *CheckJob.objects.filter(submission__in=uploads).values_list("pk", flat=True),
    ]
    files = [value for row in versions.values_list(*FILE) for value in row if value]
    ids += BlockedDigest.objects.filter(
        Q(digest__in=files) | Q(bundle_sha256__in=files), version=None
    ).values_list("pk", flat=True)
    if not version:
        ids += [found.pk for found in entries]
        for model in (Report, Pick, BlockedDigest):
            rows = getattr(model, "all_objects", model.objects)
            ids += rows.filter(entry__in=entries).values_list("pk", flat=True)
    return Q(target_id__in=[str(pk) for pk in ids])


def audited(text: str) -> Q:
    """The audit rows about an entry, a version, a publisher or a person, or with this id. A handle
    can look like an id, so an id is looked for beside the names."""
    text = text.strip().removeprefix("hub:")
    named = _named(text)
    return named | Q(target_id=str(uuid.UUID(text))) if is_id(text) else named


def _named(text: str) -> Q:
    handle, slash, rest = text.partition("/")
    if slash:
        name, _, version = rest.partition("@")
        found, owner = entry(handle, name), publisher(handle)
        uploads = (
            submissions(owner, name, version) if owner else Submission.objects.none()
        )
        return _about([found] if found else [], uploads, version)
    person = Q(actor__email__iexact=text) | Q(actor_label=text)
    if "@" in text:
        return person
    named = _about(Entry.objects.filter(name=text), submissions(None, text), "")
    owner = publisher(text)
    if owner is not None:
        named |= Q(publisher=owner) | Q(target_id=str(owner.pk))
    return named | person


def _reference(handle: str, name: str | None, version: str | None) -> str | None:
    if not name:
        return None
    return f"{handle}/{name}@{version}" if version else f"{handle}/{name}"


def of_events(events: list[AuditEvent]) -> dict[uuid.UUID, str | None]:
    """The present name of what each row is about; None for what has none, or is gone."""
    wanted: dict[str, set[str]] = defaultdict(set)
    for event in events:
        if is_id(event.target_id):
            wanted[event.target_type].add(event.target_id)

    def rows(model, kind: str, *related: str):
        found = getattr(model, "all_objects", model.objects)
        return found.select_related(*related).filter(pk__in=wanted[kind])

    def upload(row: Submission) -> str | None:
        return _reference(
            row.publisher.handle,
            row.name or row.hint_name,
            row.version or row.hint_version,
        )

    names: dict[tuple[str, str], str | None] = {}
    for found in rows(Entry, "entry", "publisher"):
        names["entry", str(found.pk)] = found.ref
    for found in rows(Version, "version", "entry__publisher"):
        names["version", str(found.pk)] = f"{found.entry.ref}@{found.version}"
    for found in rows(Submission, "submission", "publisher"):
        names["submission", str(found.pk)] = upload(found)
    for found in rows(CheckJob, "check_job", "submission__publisher"):
        names["check_job", str(found.pk)] = upload(found.submission)
    for found in rows(Publisher, "publisher"):
        names["publisher", str(found.pk)] = found.handle
    for model, kind in ((Report, "report"), (Pick, "pick")):
        for found in rows(model, kind, "entry__publisher"):
            names[kind, str(found.pk)] = found.entry.ref
    blocks = list(rows(BlockedDigest, "blocked_digest", "version__entry__publisher"))
    for key, version in blocklist.versions_of(blocks).items():
        names["blocked_digest", str(key)] = f"{version.entry.ref}@{version.version}"
    return {
        event.pk: names.get((event.target_type, event.target_id)) for event in events
    }
