"""
Track something found elsewhere as a topic.

POST   /tracer/topics/track/     a category of an Insights report, or an answer
                                 to an Ask question, as a topic of a lens
GET    /tracer/topics/track/     the categories of one report tracked so far
                                 (?project_id&config_id), for the report's
                                 "In Topics" marker

The new topic waits as a candidate while sessions are sorted into it; the
sort starts once the topic is saved. A source tracked before returns its
topic again (the legacy three keys), even with ``force``: a report's category
is the same source on every run of that report. Otherwise, when Topics
already counts the same thing (most of the source's sorted units sit in one
open topic, or an active topic has the same name), that topic comes back as
``existing`` and nothing is added unless ``force`` is set. A new topic whose
name shares two or more words with an open topic of the lens names that
topic as ``near_duplicate``, so it can be merged. Tracking needs Topics live
for the project, so POST answers 409 until Topics is turned on; GET then
lists nothing.

The view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only projects in the caller's
organization and workspace. Tracking leads to model calls, so POST needs the
model gate, a place in the organization's hourly bound, and write access to
the workspace. GET only reads, so Viewers may use it.
"""

import re
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from types import ModuleType
from typing import Any

from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRun
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicEdit,
    TopicOrigin,
    TopicStatus,
)
from tracer.serializers.topics_track_v2 import (
    TopicTrackedQuerySerializer,
    TopicTrackedResponseSerializer,
    TopicTrackV2RequestSerializer,
    TopicTrackV2ResponseSerializer,
)
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    OPEN_TOPICS,
    current_version,
    lens_ids,
    model_gate,
    rate_limited,
    request_organization,
    scoped_project,
    topics_off,
    within_hourly_bound,
)

# The Topics store (facts, assignments, merges). A build without it still
# tracks; it only can't tell which topic already counts a source.
topic_store: ModuleType | None
try:
    from tracer.services.topics import store as topic_store
except ImportError:
    topic_store = None

# Starts sorting the last 30 days into a new topic.
start_resort: Callable[[str, str, str, list[str], str], str] | None
try:
    from tfc.temporal.topics.starters import start_resort
except ImportError:
    start_resort = None

TRACKS_PER_HOUR = 60
# The lens's catch-all topic, as Topics names it (services/topics/analytics).
OTHER_LABEL = "Other"
# What an Ask answer is when it isn't one: the row failed or was skipped.
NOT_ANSWERS = ("__error__", "__skipped__")
# A source's units read to find the topic that already counts them.
MATCH_UNITS = 500
# A source is already a topic when at least this many of its sorted units,
# and this share of them, sit in that one open topic.
MATCH_MIN_UNITS = 10
MATCH_SHARE = 0.6
# A near duplicate shares at least this many words; open topics compared.
NEAR_DUPLICATE_WORDS = 2
NEAR_DUPLICATE_SCAN = 500
# Tracked topics a report's marker reads, newest first.
TRACKED_READ = 500
SORTING_WINDOW = timedelta(days=7)

# Words too common to make two names look alike.
_STOP = frozenset(
    {"the", "and", "for", "with", "that", "this", "from", "user", "users"}
)
_NOT_LETTERS = re.compile(r"[^a-z]+")
_ENDING = re.compile(r"(ed|s)$")


def _insights_category(project, source: dict) -> dict | None:
    """The category of the report's run, in this project, or None."""
    run = InsightRun.objects.filter(
        id=source["run_id"],
        config_id=source["config_id"],
        project=project,
        config__deleted=False,
        deleted=False,
    ).first()
    if run is None:
        return None
    categories = (run.result or {}).get("categories") or []
    for category in categories:
        if isinstance(category, dict) and str(category.get("id")) == str(
            source["category_id"]
        ):
            return category
    return None


def _insights_source(project, source: dict) -> bool:
    """Whether the report's run, in this project, has the category."""
    return _insights_category(project, source) is not None


def _ask_source(project, organization, source: dict) -> bool:
    """Whether the Ask question, in this project, has the answer."""
    if source["answer"] in NOT_ANSWERS:
        return False
    run = (
        InstantEvalRun.objects.filter(
            eval_task_id=source["task_id"],
            project=project,
            organization=organization,
            eval_task__deleted=False,
        )
        .select_related("eval_task")
        .first()
    )
    if run is None or not run.eval_task.evals.filter(id=source["config_id"]).exists():
        return False
    return InstantEvalAnswer.objects.filter(
        task_id=source["task_id"],
        config_id=source["config_id"],
        label=source["answer"],
    ).exists()


def _origin_ref(source: dict) -> dict:
    return {key: str(value) for key, value in source.items()}


def _lens_enabled(config: TopicConfig | None, lens: str) -> bool:
    """False only for a lens the project's settings turned off."""
    for entry in (config.lenses if config else None) or []:
        if isinstance(entry, dict) and str(entry.get("id")) == lens:
            return entry.get("enabled") is not False
    return True


def _has_field(model, name: str) -> bool:
    try:
        model._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def _sorting_started() -> dict:
    """The new topic's sort progress: started now, nothing sorted yet."""
    if not _has_field(Topic, "sort_progress"):
        return {}
    return {
        "sort_progress": {
            "done": 0,
            "total": 0,
            "started_at": timezone.now().isoformat(),
            "finished_at": None,
        }
    }


def _is_sorting(topic: Topic) -> bool:
    progress = getattr(topic, "sort_progress", None) or {}
    if not isinstance(progress, dict):
        return False
    return bool(progress.get("started_at") and not progress.get("finished_at"))


def _canonical(unit_id) -> str:
    """A unit id as Topics keys it: a dashed lower-case UUID when it parses,
    else as stored."""
    text = str(unit_id).strip()
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _resolve(topic: Topic) -> Topic:
    """The live topic: a merged topic is followed into the one it went into."""
    if topic_store is not None:
        resolved: Topic = topic_store.resolve_topic(topic)
        return resolved
    seen = set()
    while topic.merged_into_id and topic.pk not in seen:
        seen.add(topic.pk)
        target = Topic.objects.filter(pk=topic.merged_into_id).first()
        if target is None:
            break
        topic = target
    return topic


def _same_source(project, origin: str, source: dict) -> Topic | None:
    """The topic this source became before, followed through merges. A
    report's category is one source on every run of the report: category ids
    are minted once per discovery and kept by the runs that classify into
    the saved categories."""
    tracked = Topic.objects.filter(project=project, origin=origin)
    if origin == TopicOrigin.INSIGHTS:
        tracked = tracked.filter(
            origin_ref__config_id=str(source["config_id"]),
            origin_ref__category_id=str(source["category_id"]),
        )
    else:
        tracked = tracked.filter(origin_ref=_origin_ref(source))
    found = tracked.order_by("created_at").first()
    return _resolve(found) if found is not None else None


def _unit_ids(project, source: dict) -> list[str]:
    """The source's units (at most MATCH_UNITS), keyed as Topics keys them:
    the category's units in the report's run, or the rows that got the Ask
    answer."""
    if source["kind"] == "insights":
        category_id = str(source["category_id"])
        rows: QuerySet[Any, str] = (
            InsightUnit.objects.filter(
                run_id=source["run_id"],
                run__project=project,
                status="done",
                included=True,
            )
            .filter(Q(category_id=category_id) | Q(sub_category_id=category_id))
            .values_list("unit_id", flat=True)[:MATCH_UNITS]
        )
    else:
        rows = InstantEvalAnswer.objects.filter(
            task_id=source["task_id"],
            config_id=source["config_id"],
            label=source["answer"],
        ).values_list("row__row_id", flat=True)[:MATCH_UNITS]
    return list(dict.fromkeys(_canonical(row) for row in rows if row))


def _is_catch_all(topic: Topic) -> bool:
    """The lens's catch-all ("Other", any case), as Topics names it. It
    counts what no topic holds yet, so a group found inside it is new, not
    already a topic."""
    return str(topic.name or "").strip().casefold() == OTHER_LABEL.casefold()


def _dominant_topic(project, lens: str, unit_ids: list[str]) -> Topic | None:
    """The open topic of the lens that most of these units are sorted into:
    at least MATCH_MIN_UNITS of them and MATCH_SHARE of the sorted ones.
    Never the catch-all: units most of which sit in Other are what Other
    promises to turn into new topics."""
    if topic_store is None or not unit_ids:
        return None
    by_unit = topic_store.topics_for_units(project, unit_ids, [lens]) or {}
    sorted_units = 0
    counts: Counter[str] = Counter()
    for entries in by_unit.values():
        mine = [
            entry
            for entry in entries or []
            if isinstance(entry, dict) and entry.get("lens") == lens
        ]
        if not mine:
            continue
        sorted_units += 1
        topic_id = mine[0].get("topic_id")
        if topic_id:
            counts[str(topic_id)] += 1
    if not counts:
        return None
    top_id, top_count = counts.most_common(1)[0]
    if top_count < MATCH_MIN_UNITS or top_count / sorted_units < MATCH_SHARE:
        return None
    try:
        topic_pk = uuid.UUID(top_id)
    except ValueError:
        return None
    topic = Topic.objects.filter(project=project, pk=topic_pk).first()
    if topic is None:
        return None
    live = _resolve(topic)
    if _is_catch_all(live):
        return None
    return live if live.status in OPEN_TOPICS else None


def _same_name_topic(project, lens: str, name: str) -> Topic | None:
    """An active topic of the lens with the same name, case and spacing
    aside. A candidate does not count: it may be another source just
    tracked."""
    normal = " ".join(str(name).split())
    if not normal:
        return None
    return (
        Topic.objects.filter(
            project=project,
            lens=lens,
            status=TopicStatus.ACTIVE,
            name__iexact=normal,
        )
        .order_by("created_at")
        .first()
    )


def _sessions_week(project, lens: str, topic_id) -> int | None:
    """Units sorted into the topic over the topic page's default window (the
    7 days to the next whole hour), so the count is the one its page shows;
    None unknown."""
    if topic_store is None:
        return None
    now = timezone.now()
    hour = now.replace(minute=0, second=0, microsecond=0)
    end = hour + timedelta(hours=1) if now > hour else hour
    count: int = topic_store.assignments(
        project,
        lens,
        window=(end - SORTING_WINDOW, end),
        topic_ids=[str(topic_id)],
        include_other=False,
    ).count()
    return count


def _matching_topic(project, lens: str, source: dict, name: str) -> dict | None:
    """The topic that already counts what the source is about: the one most
    of its units are sorted into, else an active topic with the same name."""
    live = _dominant_topic(project, lens, _unit_ids(project, source))
    reason = "matches"
    if live is None:
        live = _same_name_topic(project, lens, name)
        reason = "same_name"
    if live is None:
        return None
    return {
        "topic_id": live.id,
        "name": live.name,
        "lens": live.lens,
        "sessions_week": _sessions_week(project, live.lens, live.id),
        "reason": reason,
    }


def _words(text: str) -> list[str]:
    """A name's telling words: lower case, letters only, longer than three
    letters, not a stop word, with one ending "ed" or "s" taken off."""
    words = _NOT_LETTERS.split(str(text or "").lower())
    return [
        _ENDING.sub("", word, count=1)
        for word in words
        if len(word) > 3 and word not in _STOP
    ]


def _near_duplicate(
    project, lens: str, name: str, *, extra: str = "", exclude=None
) -> dict | None:
    """The open topic of the lens whose name shares the most words (two or
    more) with the new name and ``extra`` (the category's own name); the
    older one on a tie. None when no topic is that close."""
    wanted = set(_words(f"{name} {extra}"))
    if not wanted:
        return None
    topics = Topic.objects.filter(project=project, lens=lens, status__in=OPEN_TOPICS)
    if exclude is not None:
        topics = topics.exclude(pk=exclude)
    best, best_count = None, NEAR_DUPLICATE_WORDS - 1
    for topic in topics.order_by("created_at").only("id", "name")[:NEAR_DUPLICATE_SCAN]:
        shared = sum(1 for word in _words(topic.name) if word in wanted)
        if shared > best_count:
            best, best_count = topic, shared
    if best is None:
        return None
    return {"topic_id": best.id, "name": best.name}


def _start_resort(project_id, organization_id, lens: str, topic_id, edit_id) -> None:
    """Sorts the last 30 days into the new topic; nothing where the starters
    are not installed (the topic then waits as a candidate)."""
    if start_resort is None:
        return
    start_resort(
        str(project_id), str(organization_id), lens, [str(topic_id)], str(edit_id)
    )


def _tracked(project, config_id) -> list[dict]:
    """The report's categories tracked as topics, newest first: one per
    category, each as the live topic it became; hidden ones left out."""
    topics = Topic.objects.filter(
        project=project,
        origin=TopicOrigin.INSIGHTS,
        origin_ref__config_id=str(config_id),
    ).order_by("-created_at")[:TRACKED_READ]
    seen = set()
    tracked = []
    for topic in topics:
        category_id = str((topic.origin_ref or {}).get("category_id") or "")
        if not category_id or category_id in seen:
            continue
        seen.add(category_id)
        live = _resolve(topic)
        if live.status == TopicStatus.HIDDEN:
            continue
        tracked.append(
            {
                "category_id": category_id,
                "topic_id": live.id,
                "lens": live.lens,
                "name": live.name,
                "status": live.status,
                "sorting": _is_sorting(live),
            }
        )
    return tracked


def _report_categories(project, config_id) -> list[dict]:
    """The categories (tops and subs) of the report's latest completed run,
    as its table lists them: ``[{"id", "name"}]``. One row read, and only its
    categories out of the run's result."""
    categories = (
        InsightRun.objects.filter(
            project=project, config_id=config_id, status="completed"
        )
        .order_by("-created_at")
        .values_list("result__categories", flat=True)
        .first()
    )
    if not isinstance(categories, list):
        return []
    out = []
    for category in categories:
        if not isinstance(category, dict):
            continue
        category_id = str(category.get("id") or "")
        name = " ".join(str(category.get("name") or "").split())
        if category_id and name:
            out.append({"id": category_id, "name": name})
    return out


def _name_matches(project, config_id, lens: str, tracked: list[dict]) -> list[dict]:
    """The report's categories an active topic of the lens already counts
    under the same name (case and spacing aside), so the row says so before
    it is clicked. Tracked categories are left out. The report's catch-all
    matches too when the lens has an active topic of that name, as POST
    then answers "Already a topic", so the row never offers a Track that
    can only say so. One query for every name, however many categories
    there are."""
    done = {str(item["category_id"]) for item in tracked}
    categories = [
        c for c in _report_categories(project, config_id) if c["id"] not in done
    ]
    if not categories:
        return []
    names = {c["name"].casefold() for c in categories}
    first: dict[str, Topic] = {}
    topics = (
        Topic.objects.filter(project=project, lens=lens, status=TopicStatus.ACTIVE)
        .annotate(lowered=Lower("name"))
        .filter(lowered__in=list(names)[:TRACKED_READ])
        .order_by("created_at")
        .only("id", "name", "lens")
    )
    # Each category's first match below may be none.
    topic: Topic | None
    for topic in topics:
        first.setdefault(" ".join(str(topic.name).split()).casefold(), topic)
    matches = []
    for category in categories:
        topic = first.get(category["name"].casefold())
        if topic is None:
            continue
        matches.append(
            {
                "category_id": category["id"],
                "topic_id": topic.id,
                "name": topic.name,
                "lens": topic.lens,
                "reason": "same_name",
            }
        )
    return matches


class TopicTrackView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicTrackedQuerySerializer,
        responses={200: TopicTrackedResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """The categories of one Insights report already tracked as topics,
        each with the topic it became and whether it is still sorting. Empty
        while Topics is not live for the project."""
        query = request.validated_query_data
        project = scoped_project(request, query["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        if config is None or config.status != TopicConfigStatus.LIVE:
            return self._gm.success_response({"tracked": []})
        tracked = _tracked(project, query["config_id"])
        out: dict[str, Any] = {"tracked": tracked}
        # With the lens the report's categories go to, the ones Topics
        # already counts by name come too, so the row reads "Open in
        # Topics" before it is clicked rather than after.
        if query.get("lens"):
            out["matches"] = _name_matches(
                project, query["config_id"], query["lens"], tracked
            )
        return self._gm.success_response(out)

    @topics_gated
    @validated_request(
        request_serializer=TopicTrackV2RequestSerializer,
        responses={
            200: TopicTrackV2ResponseSerializer,
            409: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Track an Insights category or an Ask answer as a topic of a lens.
        Returns the topic, whether the source was tracked before, the topic
        that already counts it (unless ``force``), and an open topic whose
        name looks close."""
        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        off = topics_off(self._gm, TopicConfig.objects.filter(project=project).first())
        if off:
            return off
        denied = model_gate(self._gm, organization)
        if denied:
            return denied
        if not within_hourly_bound("track", organization.id, TRACKS_PER_HOUR):
            return rate_limited(self._gm, "Too many topics tracked this hour.")
        source = data["from"]
        category_name = ""
        if source["kind"] == "insights":
            category = _insights_category(project, source)
            found = category is not None
            category_name = str((category or {}).get("name") or "")
            origin = TopicOrigin.INSIGHTS
        else:
            found = _ask_source(project, organization, source)
            origin = TopicOrigin.ASK
        if not found:
            return self._gm.not_found("Nothing to track was found there")
        origin_ref = _origin_ref(source)
        lens = data["lens"]
        with transaction.atomic():
            # One track at a time per project, so a source makes one topic.
            configs = TopicConfig.objects.select_for_update(of=("self",))
            config = configs.filter(project=project).first()
            off = topics_off(self._gm, config)
            if off:
                return off
            if lens not in lens_ids(config):
                return self._gm.bad_request("This project has no such lens.")
            if not _lens_enabled(config, lens):
                return self._gm.bad_request("This grouping is turned off.")
            same = _same_source(project, origin, source)
            if same is not None:
                # The legacy shape, kept exactly.
                return self._gm.success_response(
                    {
                        "topic_id": same.id,
                        "status": "sorting",
                        "already_exists": True,
                    }
                )
            if not data.get("force"):
                match = _matching_topic(project, lens, source, data["name"])
                if match is not None:
                    return self._gm.success_response(
                        {
                            "topic_id": match["topic_id"],
                            "status": "sorting",
                            "already_exists": True,
                            "existing": match,
                            "near_duplicate": None,
                        }
                    )
            topic = Topic.objects.create(
                project=project,
                lens=lens,
                name=data["name"],
                description=data["description"].strip(),
                status=TopicStatus.CANDIDATE,
                origin=origin,
                origin_ref=origin_ref,
                **_sorting_started(),
            )
            edit = TopicEdit.objects.create(
                project=project,
                lens=lens,
                op="add",
                payload={
                    "topic_id": str(topic.id),
                    "name": topic.name,
                    "origin": origin,
                    "origin_ref": origin_ref,
                },
                actor=request.user,
                taxonomy_version=current_version(project, lens) or None,
            )
            near = _near_duplicate(
                project,
                lens,
                data["name"],
                extra=category_name,
                exclude=topic.id,
            )
            # After the commit, so the sort finds the topic; a failure to
            # start is logged and the topic waits as a candidate.
            transaction.on_commit(
                partial(
                    _start_resort,
                    project.id,
                    organization.id,
                    lens,
                    topic.id,
                    edit.id,
                ),
                robust=True,
            )
        return self._gm.success_response(
            {
                "topic_id": topic.id,
                "status": "sorting",
                "already_exists": False,
                "existing": None,
                "near_duplicate": near,
            }
        )
