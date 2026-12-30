"""Likes, reports, report resolution, appeals and picks (SPEC §5.5, §6.1, §6.4, §6.6)."""

from __future__ import annotations

from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from omega_hub import pseudonym
from omega_hub.errors import HubError
from omega_hub.models import (
    AuditEvent,
    Entry,
    Like,
    Pick,
    Publisher,
    Report,
    Submission,
    Version,
)
from omega_hub.services import (
    audit,
    blocklist,
    cache_keys,
    email_verification,
    moderation,
    names,
    notify,
    refs,
    waiting,
)

RESOLUTIONS = (
    "dismiss",
    "ask_publisher",
    "unrank_entry",
    "yank_version",
    "remove_entry",
    "suspend_publisher",
    "restore",
)
MAX_PICKS = 6
# How to undo a decision that still stands. The outcome of an appeal is only recorded.
UNSUSPEND = "Unsuspend the publisher on the Publishers page"
UNDO_YANK = "Undo the yank on the entry's page"
LIFT_ITS_BLOCK = "Lift its block on the Blocklist page."
RANK_LATER = "Rank the entry again on its page when it is public again."
AFTER_AN_APPEAL = {
    ("entry", "removed"): "Restore the entry on its page.",
    ("entry", "unranked"): "Rank the entry again on its page.",
    ("publisher", "suspended"): f"{UNSUSPEND}.",
}
# What undoes a decision that leaves its target public.
AFTER_A_CHANGE = {
    "entry.moved": "Move or rename the entry again on its page, to a name that was never used.",
    "publisher.moved": "Rename the publisher again, to a handle that was never used.",
    "publisher.unverified": "Verify the publisher on the Publishers page.",
    "publisher.verification_declined": "Verify the publisher on the Publishers page.",
}
# What a maintainer decides about each of these, and tells the publisher with the way to appeal.
DECISIONS = {
    "entry": ("entry.removed", "entry.unranked", "entry.moved"),
    "publisher": (
        "publisher.suspended",
        "publisher.moved",
        "publisher.unverified",
        "publisher.verification_declined",
    ),
    "version": ("version.yanked", "version.blocked"),
}
# How long our mails say that a decision can be appealed.
APPEAL_DAYS = 30
# The most entries a next step names one by one.
NAMED = 8


def listed_entries(publisher: Publisher):
    """What a visitor of the publisher's page finds."""
    return Entry.objects.filter(
        publisher=publisher,
        status=Entry.Status.LISTED,
        latest_version__isnull=False,
    )


def _listed(entry: Entry) -> Entry:
    if entry.status != Entry.Status.LISTED:
        raise HubError("OMEGA_HUB_GONE", 410)
    return entry


@transaction.atomic
def like(user, entry: Entry) -> tuple[int, bool]:
    email_verification.require_verified(user)  # SPEC §6.1, decision 13 (HUB-25)
    _listed(entry)
    try:
        with transaction.atomic():
            Like.objects.create(user=user, entry=entry)
        Entry.objects.filter(pk=entry.pk).update(like_count=F("like_count") + 1)
    except IntegrityError:
        pass
    cache_keys.invalidate_listing()
    return Entry.objects.get(pk=entry.pk).like_count, True


@transaction.atomic
def unlike(user, entry: Entry) -> tuple[int, bool]:
    deleted, _ = Like.objects.filter(user=user, entry=entry).delete()
    if deleted:
        Entry.objects.filter(pk=entry.pk, like_count__gt=0).update(
            like_count=F("like_count") - 1
        )
    cache_keys.invalidate_listing()
    return Entry.objects.get(pk=entry.pk).like_count, False


@transaction.atomic
def open_report(user, entry: Entry, *, version=None, reason, details) -> Report:
    email_verification.require_verified(user)
    if reason not in Report.Reason.values:
        raise HubError(
            "OMEGA_HUB_INVALID",
            400,
            f"reason is one of: {', '.join(Report.Reason.values)}",
        )
    details = moderation.text(details, "details", 20, 2000)
    if entry.status == Entry.Status.REMOVED:
        raise HubError("OMEGA_HUB_GONE", 410)
    version_obj = None
    if version:
        version_obj = Version.objects.filter(entry=entry, version=version).first()
        if version_obj is None:
            raise HubError("OMEGA_HUB_NOT_FOUND", 404, f"no version {version}")
    report = Report.objects.create(
        entry=entry,
        version=version_obj,
        reporter=user,
        reporter_label=pseudonym.label_for(user),
        reason=reason,
        details=details,
    )
    audit.record(
        "report.opened",
        target_type="report",
        target_id=report.pk,
        actor=user,
        publisher=entry.publisher,
        data={"ref": entry.ref, "reason": reason},
    )
    return report


def _ask_publisher(user, report: Report, note: str) -> Report:
    """Ask, and keep the report open: nothing is decided until a maintainer picks an outcome.
    The reporter hears of the first time only."""
    first = str(report.pk) not in waiting.asked_at([report.pk])
    notify.moderation(
        "a maintainer asks you to look at a problem",
        publisher=report.entry.publisher,
        ref=report.entry.ref,
        note=note,
    )
    audit.record(
        waiting.ASKED,
        target_type="report",
        target_id=report.pk,
        actor=user,
        publisher=report.entry.publisher,
        data={"ref": report.entry.ref},
    )
    if first and report.reporter_id:
        notify.report_asked(report)
    return report


@transaction.atomic
def resolve_report(
    user, report: Report, *, action, note, category=None, reason=None, version=None
) -> Report:
    report = (
        Report.objects.select_for_update(of=("self",))
        .select_related("entry__publisher", "version", "reporter")
        .get(pk=report.pk)
    )
    if report.status != Report.Status.OPEN:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "the report is resolved")
    if action not in RESOLUTIONS:
        raise HubError(
            "OMEGA_HUB_INVALID", 400, f"action is one of: {', '.join(RESOLUTIONS)}"
        )
    note = moderation.text(note, "note")
    entry = report.entry
    if action == "ask_publisher":
        return _ask_publisher(user, report, note)
    if action == "unrank_entry":
        moderation.unrank(user, entry, reason or "under investigation", note)
    elif action == "yank_version":
        target = report.version or (
            Version.objects.filter(entry=entry, version=version).first()
            if version
            else None
        )
        if target is None:
            raise HubError("OMEGA_HUB_INVALID", 400, "name the version to yank")
        moderation.yank_version(user, target, note, by_maintainer=True)
    elif action == "remove_entry":
        moderation.remove_entry(user, entry, category or "breaks Hub rules", note)
    elif action == "suspend_publisher":
        moderation.suspend_publisher(user, entry.publisher, note)
    elif action == "restore":
        moderation.restore_entry(user, entry, note, only_removed=True)
    report.status = (
        Report.Status.DISMISSED if action == "dismiss" else Report.Status.ACTIONED
    )
    (
        report.resolution,
        report.resolved_by,
        report.resolved_at,
        report.resolution_note,
    ) = action, user, timezone.now(), note
    report.save()
    audit.record(
        "report.resolved",
        target_type="report",
        target_id=report.pk,
        actor=user,
        publisher=entry.publisher,
        data={"action": action, "ref": entry.ref},
    )
    if report.reporter_id:  # a deleted reporter has no address to tell (HUB-09)
        notify.report_resolved(report, action_taken=action != "dismiss")
    return report


def _appealed_id(target_type, value: object) -> str:
    """The id of what an appeal is about. Our mails ask to quote its name, so a name will do too."""
    if target_type not in ("submission", *DECISIONS):
        raise HubError(
            "OMEGA_HUB_INVALID",
            400,
            "targetType is submission, entry, version or publisher",
        )
    target = str(value or "").strip()
    found: Submission | Entry | Version | Publisher | None = None
    if target_type == "publisher":
        # A handle can look like an id.
        found = names.publisher(target)
        if found is None and names.is_id(target):
            return target
    elif names.is_id(target):
        return target
    else:
        match = refs.REF.match(target.removeprefix("hub:"))
        if match is None or (target_type != "entry" and match.group(3) is None):
            example = "handle/name" if target_type == "entry" else "handle/name@1.0.0"
            raise HubError(
                "OMEGA_HUB_INVALID",
                400,
                f"targetId is an id, or the name that our mail quotes, such as {example}",
            )
        handle, name, version = match.group(1), match.group(2), match.group(3)
        if target_type == "submission":
            owner = names.publisher(handle)
            if owner is not None:
                uploads = names.submissions(owner, name, version).order_by(
                    "-created_at"
                )
                found = (
                    uploads.filter(status=Submission.Status.REJECTED).first()
                    or uploads.first()
                )
        else:
            entry = names.entry(handle, name)
            found = entry
            if entry is not None and target_type == "version":
                found = entry.versions.filter(version=version).first()
    if found is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404, f"the Hub has no {target}")
    return str(found.pk)


def _decision(target_type: str, target_id: str) -> AuditEvent | None:
    """The decision being appealed: the one that still stands, else the newest."""
    made = AuditEvent.objects.filter(
        target_type=target_type,
        target_id=target_id,
        action__in=DECISIONS[target_type],
    ).order_by("-at")
    standing = f"{target_type}.{_state(target_type, target_id)}"
    return made.filter(action=standing).first() or made.first()


def _deciders(target_type: str, target_id: str) -> list:
    """Who made a decision that can be appealed now, the appealed one first. An appeal does not say
    which one it means, so none of them judges it."""
    if target_type == "submission":
        submission = Submission.objects.filter(pk=target_id).first()
        return [submission.decided_by_id] if submission else []
    event = _decision(target_type, target_id)
    if event is None:
        return []
    since = timezone.now() - timedelta(days=APPEAL_DAYS)
    lately = AuditEvent.objects.filter(
        target_type=target_type,
        target_id=target_id,
        action__in=DECISIONS[target_type],
        at__gte=since,
    )
    return [event.actor_id, *lately.values_list("actor_id", flat=True)]


def _publisher_of(target_type: str, target_id: str) -> Publisher | None:
    if target_type == "publisher":
        return Publisher.objects.filter(pk=target_id).first()
    if target_type == "version":
        rows = Version.objects.select_related("entry__publisher")
        version = rows.filter(pk=target_id).first()
        return version.entry.publisher if version else None
    model = Submission if target_type == "submission" else Entry
    row = model.objects.select_related("publisher").filter(pk=target_id).first()
    return row.publisher if row else None


def _state(target_type: str, target_id: str) -> str:
    if target_type == "publisher":
        publisher = Publisher.objects.filter(pk=target_id).first()
        if publisher is None:
            return "deleted"
        return "suspended" if publisher.suspended_at else "active"
    if target_type == "entry":
        entry = Entry.objects.filter(pk=target_id).first()
        if entry is None:
            return "deleted"
        unranked = entry.status == Entry.Status.LISTED and not entry.ranked
        return "unranked" if unranked else str(entry.status)
    rows = Submission.objects if target_type == "submission" else Version.objects
    status = rows.filter(pk=target_id).values_list("status", flat=True).first()
    return str(status or "deleted")


def appealed(target_type: str, target_id: str) -> dict:
    """What the appealed target is now and, while the decision still stands, what undoes it."""
    state = _state(target_type, target_id)
    step = AFTER_AN_APPEAL.get((target_type, state))
    if target_type == "publisher" and state == "active":
        step = _entries_to_restore(Publisher.objects.get(pk=target_id))
    elif target_type == "submission" and state == "rejected":
        step = _upload_again(
            Submission.objects.select_related("publisher").get(pk=target_id)
        )
    elif target_type == "entry" and state in ("removed", "unlisted"):
        step = _entry_step(Entry.objects.select_related("publisher").get(pk=target_id))
    elif target_type == "version" and state in ("removed", "yanked"):
        step = _version_step(
            Version.objects.select_related("entry__publisher").get(pk=target_id)
        )
    if step is None and state in ("listed", "active"):
        event = _decision(target_type, target_id)
        step = AFTER_A_CHANGE.get(event.action) if event else None
    return {"state": state, "nextStep": step}


def _upload_again(submission: Submission) -> str | None:
    """What the publisher of a rejected upload can do without being refused again, and what has to
    happen on the Hub before that."""
    publisher, name = submission.publisher, submission.name
    if publisher.erased_at is not None:
        return None
    moved = refs.moved_to_for(publisher.handle, name) if name else None
    handle, _, name = moved.partition("/") if moved else (publisher.handle, "", name)
    if handle != publisher.handle:
        again = (
            f"upload it under another name, because the entry belongs to @{handle} now"
        )
        entry = None
    else:
        rows = Entry.objects.select_related("publisher").filter(publisher=publisher)
        entry = rows.filter(name=name).first() if name else None
        target = f" as {moved}" if moved else ""
        again = f"upload the version again{target}"
        if entry and refs.version_taken({"entry": entry}, submission.version):
            again = f"upload it{target} with a new version number, because this one is taken"
    if entry and entry.status == Entry.Status.REMOVED:
        return f"{_restore_step(entry)} Then the publisher can {again}."
    if publisher.suspended_at is not None:
        return f"{UNSUSPEND}, then the publisher can {again}."
    return f"The publisher can {again}."


def _entry_step(entry: Entry) -> str | None:
    if entry.status == Entry.Status.UNLISTED:
        # Its page has nothing to rank then. The lower rank would still be there when a new
        # version lists it again.
        return None if entry.ranked else RANK_LATER
    blocked = [entry.name] if _blocked_besides_its_removal(entry) else []
    return f"{_restore_step(entry)}{_and_blocked(blocked)}"


def _blocked_besides_its_removal(entry: Entry) -> bool:
    """Whether the files of a removed entry stay on the blocklist when it is restored."""
    together = moderation.removed_by_suspension(entry.publisher)
    entries = together if entry in together else [entry]
    return entry.pk in blocklist.blocked_besides(entries)


def _and_blocked(names: list[str]) -> str:
    """A restore lifts the blocks of the removal, not one that somebody set for another reason."""
    if not names:
        return ""
    return (
        f" The files of {_named(names)} are on the blocklist for another reason. Lift the block "
        "if it is wrong. Otherwise a restore leaves the blocked version off the Hub."
    )


def _named(names: list[str]) -> str:
    more = f" and {len(names) - NAMED} more" if len(names) > NAMED else ""
    return f"{', '.join(names[:NAMED])}{more}"


def _restore_step(entry: Entry) -> str:
    if entry.publisher.suspended_at is not None:
        return _unsuspend_first(entry)
    return AFTER_AN_APPEAL[("entry", "removed")]


def _version_step(version: Version) -> str:
    """A version is removed with its entry; one that was yanked before is yanked again then."""
    entry = version.entry
    removed = entry.status == Entry.Status.REMOVED
    if version.status == Version.Status.REMOVED and not removed:
        # A restore left it off the Hub, and the lift of the block brings it back.
        return f"{LIFT_ITS_BLOCK} {UNDO_YANK}." if version.yanked_at else LIFT_ITS_BLOCK
    restore = f"{_restore_step(entry)} " if removed else ""
    if restore and not version.yanked_at:
        return restore.strip()
    # The yank cannot be undone while its files are blocked. A restore lifts the block of the
    # removal, not one that somebody set for another reason.
    blocked = blocklist.is_blocked(
        version.digest, version.bundle_sha256, besides=entry if removed else None
    )
    lift = f"{LIFT_ITS_BLOCK} " if blocked else ""
    off = entry.status == Entry.Status.UNLISTED or moderation.unlisted_before(entry)
    later = " when it is public again" if off else ""
    return f"{restore}{lift}{UNDO_YANK}{later}."


def _entries_to_restore(publisher: Publisher) -> str | None:
    """A suspension can end without bringing back the entries it removed."""
    left = moderation.left_by_suspension(publisher)
    if not left:
        return None
    names = {entry.pk: moderation.called(entry, publisher) for entry in left}
    off = blocklist.blocked_besides(left)
    blocked = [name for key, name in names.items() if key in off]
    return (
        "Restore the entries that the suspension removed, each on its page: "
        f"{_named(list(names.values()))}.{_and_blocked(blocked)}"
    )


def _unsuspend_first(entry: Entry) -> str:
    """While its publisher is suspended an entry cannot be restored."""
    publisher = entry.publisher
    if (
        not moderation.files_may_be_gone(publisher)
        and entry in moderation.removed_by_suspension(publisher)
        and not _blocked_besides_its_removal(entry)
    ):
        return f"{UNSUSPEND} and bring back the entries there."
    return f"{UNSUSPEND}, then restore the entry on its page."


@transaction.atomic
def record_appeal(user, *, target_type, target_id, outcome, note) -> AuditEvent:
    if outcome not in ("upheld", "granted"):
        raise HubError("OMEGA_HUB_INVALID", 400, "outcome is upheld or granted")
    note = moderation.text(note, "note")
    target_id = _appealed_id(target_type, target_id)
    deciders = _deciders(target_type, target_id)
    if not deciders or deciders[0] is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404, "no decision to appeal")
    if user.pk in deciders:
        raise HubError("OMEGA_HUB_APPEAL_SELF", 403)
    return audit.record(
        f"appeal.{outcome}",
        target_type=target_type,
        target_id=target_id,
        actor=user,
        publisher=_publisher_of(target_type, target_id),
        data={"note": note, "originalActor": str(deciders[0])},
    )


def monday(value: date | None = None) -> date:
    value = value or timezone.now().date()
    return value - timedelta(days=value.weekday())


@transaction.atomic
def add_pick(user, entry: Entry, *, week, why) -> Pick:
    _listed(entry)
    if not entry.ranked:
        raise HubError("OMEGA_HUB_BAD_STATE", 409, "an unranked entry cannot be a pick")
    if entry.latest_version_id is None:
        raise HubError(
            "OMEGA_HUB_BAD_STATE",
            409,
            "Every version of this entry is yanked, so nobody could use the pick.",
        )
    try:
        week_date = date.fromisoformat(str(week)) if week else monday()
    except ValueError as exc:
        raise HubError("OMEGA_HUB_INVALID", 400, "week is YYYY-MM-DD") from exc
    if week_date.weekday() != 0:
        raise HubError("OMEGA_HUB_INVALID", 400, "week is a Monday")
    why = moderation.text(why, "why", 20, 140)
    if Pick.objects.select_for_update().filter(week=week_date).count() >= MAX_PICKS:
        raise HubError("OMEGA_HUB_PICKS_FULL", 409)
    if Pick.objects.filter(entry=entry, week=week_date).exists():
        raise HubError("OMEGA_HUB_INVALID", 409, "already picked that week")
    # A removed pick keeps its row, and an entry has one row a week: take that row back into use.
    pick = Pick.all_objects.filter(entry=entry, week=week_date).first() or Pick(
        entry=entry, week=week_date
    )
    pick.deleted, pick.deleted_at = False, None
    pick.why, pick.picked_by = why, user
    pick.save()
    audit.record(
        "pick.added",
        target_type="pick",
        target_id=pick.pk,
        actor=user,
        publisher=entry.publisher,
        data={"ref": entry.ref, "week": week_date.isoformat()},
    )
    cache_keys.invalidate_listing()
    return pick


@transaction.atomic
def remove_pick(user, pick_id) -> None:
    pick = Pick.objects.select_related("entry__publisher").filter(pk=pick_id).first()
    if pick is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404)
    audit.record(
        "pick.removed",
        target_type="pick",
        target_id=pick.pk,
        actor=user,
        publisher=pick.entry.publisher,
        data={"ref": pick.entry.ref, "week": pick.week.isoformat()},
    )
    pick.delete()
    cache_keys.invalidate_listing()


def publisher_by_handle(handle: str) -> Publisher:
    publisher = Publisher.objects.filter(handle=handle).first()
    if publisher is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404)
    return publisher
