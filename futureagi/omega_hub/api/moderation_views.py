"""Maintainer moderation (SPEC §5.5, §9.4): reports, removal, unrank, moves, likers, blocklist,
appeals, picks, publisher verification and suspension, and the audit log."""

from __future__ import annotations

from rest_framework.response import Response

from accounts.authentication import workspace_read_only
from omega_hub.api.base import MaintainerView, body, paginate
from omega_hub.api.serializers.publishers import owned
from omega_hub.errors import HubError
from omega_hub.models import (
    AuditEvent,
    BlockedDigest,
    Entry,
    Like,
    Pick,
    Publisher,
    Report,
)
from omega_hub.services import (
    blocklist,
    community,
    find_publishers,
    moderation,
    moves,
    names,
    waiting,
)


def _entry(handle, name) -> Entry:
    entry = (
        Entry.objects.select_related("publisher")
        .filter(publisher__handle=handle, name=name)
        .first()
    )
    if entry is None:
        raise HubError("OMEGA_HUB_NOT_FOUND", 404)
    return entry


def _entry_state(entry: Entry) -> dict:
    return {
        "ref": entry.ref,
        "status": entry.status,
        "ranked": entry.ranked,
        "unrankedReason": entry.unranked_reason or None,
        "removedCategory": entry.removed_category or None,
    }


class ReviewReportsView(MaintainerView):
    def get(self, request):
        status = request.query_params.get("status") or "open"
        rows = list(
            Report.objects.select_related(
                "entry__publisher", "version", "reporter"
            ).filter(status=status)
        )
        asked = waiting.asked_at(r.pk for r in rows)
        return Response(
            [
                {
                    "id": str(r.pk),
                    "entry": r.entry.ref,
                    "version": r.version.version if r.version is not None else None,
                    "reason": r.reason,
                    "details": r.details,
                    "reporter": r.reporter.email if r.reporter is not None else None,
                    "reporterLabel": r.reporter_label or None,
                    "status": r.status,
                    "createdAt": r.created_at.isoformat(),
                    "resolution": r.resolution or None,
                    "publisherAskedAt": asked[str(r.pk)].isoformat()
                    if str(r.pk) in asked
                    else None,
                }
                for r in rows
            ]
        )


@workspace_read_only
class ReportResolveView(MaintainerView):
    def post(self, request, report_id):
        report = Report.objects.filter(pk=report_id).first()
        if report is None:
            raise HubError("OMEGA_HUB_NOT_FOUND", 404)
        data = body(request)
        report = community.resolve_report(
            request.user,
            report,
            action=data.get("action"),
            note=data.get("note"),
            category=data.get("category"),
            reason=data.get("reason"),
            version=data.get("version"),
        )
        entry = Entry.objects.select_related("publisher").get(pk=report.entry_id)
        return Response(
            {
                "id": str(report.pk),
                "status": report.status,
                "resolution": report.resolution,
                # A restore leaves an entry off the Hub that its publisher had unlisted.
                "entryStatus": entry.status,
                "publisherDeleted": entry.publisher.erased_at is not None,
            }
        )


@workspace_read_only
class EntryActionView(MaintainerView):
    # Not `action`: drf-yasg treats an APIView with an `action` attribute as a viewset.
    hub_action = ""

    def post(self, request, publisher, name):
        entry, data, user = _entry(publisher, name), body(request), request.user
        if self.hub_action == "remove":
            entry = moderation.remove_entry(
                user, entry, data.get("category"), data.get("note")
            )
        elif self.hub_action == "restore":
            named = data.get("blockedVersions")
            entry = moderation.restore_entry(
                user,
                entry,
                data.get("note"),
                removed_at=data.get("removedAt"),
                blocked_versions=named if isinstance(named, list) else None,
            )
        elif self.hub_action == "unrank":
            entry = moderation.unrank(user, entry, data.get("reason"), data.get("note"))
        elif self.hub_action == "rerank":
            entry = moderation.rerank(user, entry, data.get("note"))
        elif self.hub_action == "move":
            entry = moves.move_entry(
                user,
                entry,
                to_publisher=data.get("toPublisher"),
                to_name=data.get("toName"),
                note=data.get("note"),
            )
        return Response(_entry_state(entry))


class LikersView(MaintainerView):
    def get(self, request, publisher, name):
        likes = (
            Like.objects.select_related("user")
            .filter(entry=_entry(publisher, name))
            .order_by("-created_at")
        )
        return Response(
            [
                {"user": like.user.email, "at": like.created_at.isoformat()}
                for like in likes
            ]
        )


@workspace_read_only
class PublisherRenameView(MaintainerView):
    def post(self, request, handle):
        publisher = community.publisher_by_handle(handle)
        data = body(request)
        return Response(
            owned(
                moves.rename_publisher(
                    request.user,
                    publisher,
                    to_handle=data.get("toHandle"),
                    note=data.get("note"),
                )
            )
        )


def _block_row(row: BlockedDigest, versions: dict | None = None) -> dict:
    """`versions`: blocklist.versions_of these rows."""
    if versions is None:
        versions = blocklist.versions_of([row])
    version = versions.get(row.pk)
    entry = version.entry if version is not None else row.entry
    return {
        "id": str(row.pk),
        "digest": row.digest,
        "bundleSha256": row.bundle_sha256,
        "entry": entry.ref if entry is not None else None,
        "version": version.version if version is not None else None,
        "category": row.category,
        "note": row.note,
        "addedBy": row.added_by.email if row.added_by is not None else None,
        "addedAt": row.added_at.isoformat(),
        "liftedAt": row.lifted_at.isoformat() if row.lifted_at else None,
    }


@workspace_read_only
class ReviewBlocklistView(MaintainerView):
    def get(self, request):
        rows = list(
            BlockedDigest.objects.select_related(
                "entry__publisher", "version__entry__publisher", "added_by"
            )
        )
        versions = blocklist.versions_of(rows)
        return Response([_block_row(row, versions) for row in rows])

    def post(self, request):
        data = body(request)
        row, off = moderation.block_files(
            request.user,
            digest=data.get("digest"),
            bundle_sha256=data.get("bundleSha256"),
            category=data.get("category"),
            note=data.get("note"),
        )
        return Response({**_block_row(row), "takenOff": off}, status=201)


@workspace_read_only
class BlocklistLiftView(MaintainerView):
    def post(self, request, block_id):
        return Response(_block_row(moderation.lift_block(request.user, block_id)))


@workspace_read_only
class AppealsView(MaintainerView):
    def post(self, request):
        data = body(request)
        event = community.record_appeal(
            request.user,
            target_type=data.get("targetType"),
            target_id=data.get("targetId"),
            outcome=data.get("outcome"),
            note=data.get("note"),
        )
        target = community.appealed(event.target_type, event.target_id)
        if data.get("outcome") != "granted":
            target["nextStep"] = None
        return Response(
            {"id": str(event.pk), "action": event.action, **target}, status=201
        )


@workspace_read_only
class MaintainerYankView(MaintainerView):
    def post(self, request, publisher, name, version):
        found = _entry(publisher, name).versions.filter(version=version).first()
        if found is None:
            raise HubError("OMEGA_HUB_NOT_FOUND", 404)
        found = moderation.yank_version(
            request.user, found, body(request).get("reason"), by_maintainer=True
        )
        return Response({"version": found.version, "status": found.status})


@workspace_read_only
class MaintainerUnyankView(MaintainerView):
    def post(self, request, publisher, name, version):
        found = _entry(publisher, name).versions.filter(version=version).first()
        if found is None:
            raise HubError("OMEGA_HUB_NOT_FOUND", 404)
        found = moderation.unyank_version(
            request.user, found, body(request).get("note")
        )
        return Response({"version": found.version, "status": found.status})


def _pick_row(pick: Pick) -> dict:
    return {
        "id": str(pick.pk),
        "entry": pick.entry.ref,
        "week": pick.week.isoformat(),
        "why": pick.why,
        "pickedBy": pick.picked_by.email if pick.picked_by is not None else None,
    }


@workspace_read_only
class ReviewPicksView(MaintainerView):
    def get(self, request):
        return Response(
            [
                _pick_row(p)
                for p in Pick.objects.select_related("entry__publisher", "picked_by")[
                    :200
                ]
            ]
        )

    def post(self, request):
        data = body(request)
        handle, _, name = str(data.get("entry") or "").partition("/")
        pick = community.add_pick(
            request.user,
            _entry(handle, name),
            week=data.get("week"),
            why=data.get("why"),
        )
        return Response(_pick_row(pick), status=201)


@workspace_read_only
class ReviewPickView(MaintainerView):
    def delete(self, request, pick_id):
        community.remove_pick(request.user, pick_id)
        return Response(status=204)


class ReviewPublishersView(MaintainerView):
    def get(self, request):
        """By handle. `q` finds publishers by handle or name; `limit` ends the list there."""
        rows = Publisher.objects.all()
        if request.query_params.get("verification") == "requested":
            rows = rows.filter(verification_request__isnull=False)
        limit = request.query_params.get("limit")
        if limit is not None:
            if not limit.isdecimal() or len(limit) > 9 or int(limit) < 1:
                raise HubError(
                    "OMEGA_HUB_INVALID", 400, "limit is a whole number above 0"
                )
            limit = int(limit)
        rows = find_publishers.find(rows, request.query_params.get("q") or "", limit)
        if limit:
            rows = rows[:limit]
        return Response([self._row(p) for p in rows])

    @staticmethod
    def _row(publisher) -> dict:
        removed = moderation.removed_by_suspension(publisher)
        versions = blocklist.blocked_versions(removed)
        blocked = {v.entry_id for v in versions if v.yanked_at is None}
        called = {e.pk: moderation.called(e, publisher) for e in removed}
        names = [(called[entry.pk], entry.pk in blocked) for entry in removed]
        gone = moderation.files_may_be_gone(publisher)
        back = [e for e in removed if e.pk not in blocked and not gone]
        stay = [e for e in removed if e not in back]
        yanked = [v for v in versions if v.entry_id not in blocked and not gone]
        return {
            **owned(publisher),
            "verificationRequest": publisher.verification_request,
            # What an unsuspend can bring back, and what it no longer can.
            "removedBySuspension": [n for n, off in names if not off and not gone],
            "blockedFromComingBack": [n for n, off in names if off and not gone],
            "tooLateToBringBack": [n for n, _ in names if gone],
            "waitingElsewhere": [
                e.ref for e in moderation.waiting_elsewhere(publisher)
            ],
            # What else a maintainer has to know before the end: yanked versions that stay off
            # with blocked files, and entries elsewhere that only waited for this suspension:
            # when what can come back does, and when it is left removed.
            "blockedYankedVersions": [
                f"{called[v.entry_id]} {v.version}" for v in yanked
            ],
            "freeAfterThis": blocklist.freed_by(removed),
            "freeIfLeftRemoved": blocklist.freed_by(stay),
        }


@workspace_read_only
class PublisherActionView(MaintainerView):
    # Not `action`: drf-yasg treats an APIView with an `action` attribute as a viewset.
    hub_action = ""

    def post(self, request, handle):
        data = body(request)
        publisher, note, user = (
            community.publisher_by_handle(handle),
            data.get("note"),
            request.user,
        )
        if self.hub_action in ("verify", "unverify"):
            publisher = moderation.set_verified(
                user, publisher, self.hub_action == "verify", note
            )
        elif self.hub_action == "suspend":
            publisher = moderation.suspend_publisher(user, publisher, note)
        elif self.hub_action == "unsuspend":
            choice, shown = data.get("restoreEntries"), data.get("shownEntries")
            publisher = moderation.unsuspend_publisher(
                user,
                publisher,
                note,
                restore_entries=choice if isinstance(choice, bool) else None,
                shown=shown if isinstance(shown, list) else None,
            )
        return Response(owned(publisher))


class AuditView(MaintainerView):
    def get(self, request):
        rows = AuditEvent.objects.select_related("actor").all()
        params = request.query_params
        if any("\x00" in value for value in params.values()):
            raise HubError("OMEGA_HUB_INVALID", 400, "a filter has a zero character")
        for param, field in (
            ("targetType", "target_type"),
            ("targetId", "target_id"),
            ("action", "action__icontains"),
        ):
            if params.get(param):
                rows = rows.filter(**{field: params[param]})
        if params.get("about", "").strip():
            rows = rows.filter(names.audited(params["about"]))

        def render(chunk):
            about = names.of_events(chunk)
            return [
                {
                    "id": str(e.pk),
                    "at": e.at.isoformat(),
                    "actor": e.actor.email if e.actor_id else None,
                    "actorLabel": e.actor_label or None,
                    "actorKind": e.actor_kind,
                    "action": e.action,
                    "targetType": e.target_type,
                    "targetId": e.target_id,
                    "about": about[e.pk],
                    "data": e.data,
                }
                for e in chunk
            ]

        return paginate(request, list(rows[:2000]), render)
