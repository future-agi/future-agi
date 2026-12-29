"""
Possible new topics waiting for a person.

GET    /tracer/topics/review/?project_id=…&lens=…   the open ones, largest first
POST   /tracer/topics/review/<id>/                  accept, merge, ignore or reopen one

Accepting makes it an active topic and starts sorting the last 30 days into
it; merging adds it to an existing topic of its lens, whose units move there
at the nightly refit; ignoring records it so it isn't proposed again.
Reopening undoes an ignore or a merge within a day. Each decision is
recorded as a topic edit, and accepting or merging makes the lens's next
taxonomy version. An item is decided once.

The map-only "did" lens never reaches the queue.

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only projects in the caller's
organization and workspace. Decisions need write access to the workspace.
"""

import inspect
from datetime import datetime, timedelta
from typing import cast

import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import (
    Topic,
    TopicEdit,
    TopicOrigin,
    TopicReviewItem,
    TopicReviewState,
    TopicStatus,
)
from tracer.serializers.topics import TopicReviewQuerySerializer
from tracer.serializers.topics_review_extra import (
    TopicReviewDecisionV2RequestSerializer,
    TopicReviewDecisionV2ResponseSerializer,
    TopicReviewListV2ResponseSerializer,
)
from tracer.services.topics import night
from tracer.services.topics.erasure import example_text
from tracer.services.topics.gate import topics_gated
from tracer.services.topics.store import lock_project
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    OPEN_TOPICS,
    current_version,
    edit_conflict,
    next_version,
    request_organization,
    scoped_project,
    scoped_projects,
)

logger = structlog.get_logger(__name__)

ALREADY_DECIDED = "already_decided"
NOT_DECIDED = "not_decided"
CANNOT_REOPEN = "cannot_reopen"
UNDO_EXPIRED = "undo_expired"
ITEMS_SHOWN = 100
# The lens only the map shows; its groups are never proposed as topics.
MAP_ONLY_LENS = "did"
# How long an ignore or a merge can be undone.
UNDO_WINDOW = timedelta(hours=24)
# The stored daily counts that make a two-week axis.
DAILY_DAYS = 14
# Accepted topics carry up to three of the suggestion's quotes as examples,
# the seed text the resort sorts the last 30 days with.
EXAMPLES_KEPT = 3
# Following merges stops here, so a cycle can't loop.
MAX_MERGE_HOPS = 10
RESORT_NONE = "none"
RESORT_QUEUED = "queued"
# The assignments the nightly refit moved into a merge target.
REFIT_ASSIGNED = "refit"
DECIDED = {
    "accept": TopicReviewState.ACCEPTED,
    "merge": TopicReviewState.MERGED,
    "ignore": TopicReviewState.IGNORED,
}


def _quote(quote) -> dict:
    if isinstance(quote, dict):
        return {
            "quote": str(quote.get("quote") or ""),
            "session_id": str(quote.get("session_id") or ""),
        }
    return {"quote": str(quote or ""), "session_id": ""}


def _daily(daily) -> list[int]:
    counts = daily if isinstance(daily, list) else []
    return [
        int(count)
        for count in counts
        if isinstance(count, int | float) and not isinstance(count, bool)
    ]


def _resolve(topic):
    """The live topic ``topic`` went into, following merges: the store's
    rule when the store is present, else the same walk here."""
    if topic is None:
        return None
    try:
        from tracer.services.topics.store import resolve_topic
    except ImportError:
        pass
    else:
        return resolve_topic(topic)
    seen = 0
    while topic.merged_into_id and seen < MAX_MERGE_HOPS:
        topic = topic.merged_into
        seen += 1
    return topic


def _merge_suggestion(item: TopicReviewItem) -> dict | None:
    """The open topic of the item's lens it would merge into, or None."""
    suggested = getattr(item, "merge_suggestion", None)
    target = _resolve(suggested)
    if (
        target is None
        or target.deleted
        or target.lens != item.lens
        or target.project_id != item.project_id
        or target.status not in OPEN_TOPICS
    ):
        return None
    return {"topic_id": target.id, "name": target.name}


def _daily_end(item: TopicReviewItem, daily: list[int]):
    """The last day a two-week daily series covers: the day before the
    nightly run last wrote the item. None for any other length."""
    if len(daily) != DAILY_DAYS:
        return None
    # A row not yet saved has no timestamps.
    written = cast(datetime | None, item.updated_at or item.created_at)
    if written is None:
        return None
    return written.date() - timedelta(days=1)


class _ListContext:
    """What every item of one listing shares: whether the map is on for the
    organization (asked once) and each lens's latest map layout (asked once
    per lens). Without the map modules, nothing has a mini-map."""

    def __init__(self, request, project):
        self._request = request
        self._project = project
        self._map_on = None
        self._layouts = {}

    @property
    def map_on(self) -> bool:
        if self._map_on is None:
            try:
                from tracer.services.topics.map_gate import map_enabled
            except ImportError:
                self._map_on = False
            else:
                self._map_on = bool(
                    map_enabled(
                        request_organization(self._request),
                        getattr(self._request, "user", None),
                    )
                )
        return self._map_on

    def layout(self, lens: str):
        if lens not in self._layouts:
            try:
                from tracer.services.topics.map_read import latest_layout
            except ImportError:
                self._layouts[lens] = None
            else:
                self._layouts[lens] = latest_layout(self._project, lens)
        return self._layouts[lens]


def _item(item: TopicReviewItem, ctx: _ListContext) -> dict:
    daily = _daily(item.daily)
    centroid = getattr(item, "centroid", None)
    return {
        "id": item.id,
        "lens": item.lens,
        "name": item.proposed_name,
        "description": getattr(item, "description", "") or "",
        "sessions": item.sessions,
        "first_seen": item.first_seen,
        "daily": daily,
        "daily_end": _daily_end(item, daily),
        "quotes": [_quote(quote) for quote in item.quotes or []],
        "merge_suggestion": _merge_suggestion(item),
        "mini_map": bool(centroid and ctx.map_on and ctx.layout(item.lens) is not None),
    }


class _Refused(Exception):
    def __init__(self, response):
        super().__init__()
        self.response = response


def _conflict(gm, message: str, code: str):
    return gm.custom_error_response(status.HTTP_409_CONFLICT, message, code=code)


def _examples(item: TopicReviewItem) -> list[str]:
    """Up to three of the suggestion's quotes, short, as the accepted
    topic's examples."""
    kept = []
    for quote in item.quotes or []:
        text = example_text(quote)
        if text:
            kept.append(text)
        if len(kept) == EXAMPLES_KEPT:
            break
    return kept


def _awaited(started):
    """The result of a starter, awaited when it is a coroutine."""
    if not inspect.isawaitable(started):
        return started
    from asgiref.sync import async_to_sync

    async def wait():
        return await started

    return async_to_sync(wait)()


class TopicReviewListView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicReviewQuerySerializer,
        responses={200: TopicReviewListV2ResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """The possible new topics still waiting for a decision, the largest
        first, of one lens, or of every lens when none is named."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        opened = TopicReviewItem.objects.filter(
            project=project, state=TopicReviewState.OPEN
        )
        # Those a nightly run under way has found are listed at its end.
        items = night.from_before(project, opened).exclude(lens=MAP_ONLY_LENS)
        if data.get("lens"):
            items = items.filter(lens=data["lens"])
        items = items.select_related("merge_suggestion").order_by(
            "-sessions", "-created_at"
        )[:ITEMS_SHOWN]
        ctx = _ListContext(request, project)
        return self._gm.success_response(
            {"items": [_item(item, ctx) for item in items]}
        )


class TopicReviewDecisionView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _decide(self, request, item: TopicReviewItem, data: dict):
        """Records the decision on ``item`` (locked); returns the topic it
        made or went into, the lens's taxonomy version and the edit."""
        action = data["action"]
        project, lens = item.project, item.lens
        topic_id = None
        if action == "ignore":
            version = current_version(project, lens)
            payload = {"review_id": str(item.id), "centroid_ref": item.centroid_ref}
        elif action == "merge":
            targets = Topic.objects.select_for_update(of=("self",)).filter(
                project=project, lens=lens, status__in=OPEN_TOPICS
            )
            target = targets.filter(id=data["into"]).first()
            if target is None:
                raise _Refused(
                    self._gm.bad_request("Choose a topic of this lens to merge into.")
                )
            version = next_version(project, lens)
            topic_id = target.id
            # The names, so Topic list history can say what went where.
            payload = {
                "review_id": str(item.id),
                "action": action,
                "topic_id": str(topic_id),
                "name": item.proposed_name,
                "into_name": target.name,
            }
        else:
            named = (data.get("name") or "").strip()
            version = next_version(project, lens)
            topic = Topic.objects.create(
                project=project,
                lens=lens,
                name=named or item.proposed_name,
                description=getattr(item, "description", "") or "",
                examples=_examples(item),
                status=TopicStatus.ACTIVE,
                origin=TopicOrigin.REVIEW,
                origin_ref={"review_id": str(item.id)},
                human_locked=bool(named),
                created_version=version,
                first_seen_at=item.first_seen,
            )
            topic_id = topic.id
            payload = {
                "review_id": str(item.id),
                "action": action,
                "topic_id": str(topic_id),
                "name": topic.name,
            }
        edit = TopicEdit.objects.create(
            project=project,
            lens=lens,
            op="ignore" if action == "ignore" else "accept",
            payload=payload,
            actor=request.user,
            taxonomy_version=version or None,
        )
        item.state = DECIDED[action]
        item.decided_by = request.user
        item.decided_at = timezone.now()
        item.save(update_fields=["state", "decided_by", "decided_at", "updated_at"])
        return topic_id, version, edit

    def _revert_absorbed(self, item: TopicReviewItem, target_id, merge_version):
        """Sends the units the nightly refit moved into the merge target
        back to Other: only rows the refit wrote under the merge's version,
        also those of a refit under way, which wait to go there (``night``).
        A person's rows are never touched."""
        if not target_id or not merge_version:
            return 0
        try:
            from tracer.services.topics.store import assignments
        except ImportError:
            # Without the store nothing was ever moved.
            return 0
        project, lens = item.project, item.lens
        holding = [str(target_id), *night.waiting_for(project, lens, target_id)]
        moved = assignments(project, lens, topic_ids=holding)
        ids = list(
            moved.filter(
                assigned_by=REFIT_ASSIGNED, taxonomy_version=merge_version
            ).values_list("id", flat=True)
        )
        if not ids:
            return 0
        return moved.model._base_manager.filter(id__in=ids).update(
            topic=None, sub_topic=None, distance=None
        )

    def _reopen(self, request, item: TopicReviewItem):
        """Undoes an ignore or a merge made within the last day; returns the
        lens's taxonomy version after it."""
        project, lens = item.project, item.lens
        if item.state == TopicReviewState.OPEN:
            raise _Refused(
                _conflict(
                    self._gm, "This is still waiting for a decision.", NOT_DECIDED
                )
            )
        if item.state == TopicReviewState.ACCEPTED:
            raise _Refused(
                # An added topic is a topic of the list now: Edit topics
                # hides it, which is the way back that exists.
                _conflict(
                    self._gm,
                    "An added topic is part of your topic list now. Hide it "
                    "in Edit topics if you don't want it.",
                    CANNOT_REOPEN,
                )
            )
        now = timezone.now()
        if item.decided_at is None or item.decided_at < now - UNDO_WINDOW:
            raise _Refused(
                _conflict(
                    self._gm,
                    "It's been more than a day, so this can't be undone.",
                    UNDO_EXPIRED,
                )
            )
        payload: dict[str, object]
        if item.state == TopicReviewState.IGNORED:
            version = current_version(project, lens)
            payload = {"review_id": str(item.id), "undo_of": "ignore"}
        else:
            merge = (
                TopicEdit.objects.filter(
                    project=project,
                    lens=lens,
                    op="accept",
                    payload__review_id=str(item.id),
                    payload__action="merge",
                )
                .order_by("-at")
                .first()
            )
            target_id = (merge.payload or {}).get("topic_id") if merge else None
            reverted = self._revert_absorbed(
                item, target_id, merge.taxonomy_version if merge else None
            )
            version = next_version(project, lens)
            payload = {
                "review_id": str(item.id),
                "undo_of": "merge",
                "topic_id": str(target_id) if target_id else None,
                "reverted": reverted,
            }
        TopicEdit.objects.create(
            project=project,
            lens=lens,
            op="undo",
            payload=payload,
            actor=request.user,
            taxonomy_version=version or None,
        )
        item.state = TopicReviewState.OPEN
        item.decided_by = None
        item.decided_at = None
        item.save(update_fields=["state", "decided_by", "decided_at", "updated_at"])
        return version

    def _start_resort(self, project, lens: str, topic_id, edit_id) -> str:
        """Starts sorting the last 30 days into an accepted topic. Without
        the starter, or when it fails, the topic fills from new units only."""
        try:
            from tfc.temporal.topics.starters import start_resort
        except ImportError:
            logger.info("topics_review_resort_unavailable", project_id=str(project.id))
            return RESORT_NONE
        try:
            _awaited(
                start_resort(
                    str(project.id),
                    str(project.organization_id),
                    lens,
                    [str(topic_id)],
                    str(edit_id),
                )
            )
            Topic.objects.filter(id=topic_id).update(
                sort_progress={
                    "done": 0,
                    "total": None,
                    "started_at": timezone.now().isoformat(),
                    "finished_at": None,
                }
            )
        except Exception:  # noqa: BLE001 - sorting is best effort
            logger.exception(
                "topics_review_resort_failed",
                project_id=str(project.id),
                topic_id=str(topic_id),
            )
            return RESORT_NONE
        return RESORT_QUEUED

    def _start_absorb(self, project, lens: str, edit_id) -> str:
        """Moves a merged suggestion's sessions into its target now: a
        re-sort that asks for no topic moves the sessions of suggestions
        merged lately (``refit.absorb_merged``). Without the starter, or when
        it fails, they move at the nightly refit."""
        try:
            from tfc.temporal.topics.starters import start_resort
        except ImportError:
            logger.info("topics_review_absorb_unavailable", project_id=str(project.id))
            return RESORT_NONE
        try:
            _awaited(
                start_resort(
                    str(project.id),
                    str(project.organization_id),
                    lens,
                    [],
                    str(edit_id),
                )
            )
        except Exception:  # noqa: BLE001 - moving is best effort
            logger.exception("topics_review_absorb_failed", project_id=str(project.id))
            return RESORT_NONE
        return RESORT_QUEUED

    @topics_gated
    @validated_request(
        request_serializer=TopicReviewDecisionV2RequestSerializer,
        responses={
            200: TopicReviewDecisionV2ResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request, item_id):
        """Accept a possible new topic as a topic, merge it into an existing
        topic of its lens, ignore it, or reopen an ignore or merge made in
        the last day."""
        data = request.validated_data
        action = data["action"]
        accepted = None
        merged = None
        topic_id = None
        try:
            with transaction.atomic():
                asked = TopicReviewItem.objects.filter(
                    id=item_id, project__in=scoped_projects(request)
                )
                # The item's project before the item: a removal holds the
                # project while it drops quotes from the item, and saving the
                # decision takes the project again.
                for project_id in asked.values_list("project_id", flat=True):
                    lock_project(project_id)
                item = (
                    asked.select_for_update(of=("self",))
                    .select_related("project")
                    .first()
                )
                if item is None:
                    raise _Refused(self._gm.not_found("Review item not found"))
                if action == "reopen":
                    version = self._reopen(request, item)
                else:
                    if item.state != TopicReviewState.OPEN:
                        raise _Refused(
                            _conflict(
                                self._gm, "This was already decided.", ALREADY_DECIDED
                            )
                        )
                    topic_id, version, edit = self._decide(request, item, data)
                    if action == "accept":
                        accepted = (item.project, item.lens, topic_id, edit.id)
                    elif action == "merge":
                        merged = (item.project, item.lens, edit.id)
        except _Refused as refused:
            return refused.response
        except IntegrityError:
            return edit_conflict(self._gm)
        if accepted:
            resort = self._start_resort(*accepted)
        elif merged:
            resort = self._start_absorb(*merged)
        else:
            resort = RESORT_NONE
        return self._gm.success_response(
            {"topic_id": topic_id, "taxonomy_version": version, "resort": resort}
        )
