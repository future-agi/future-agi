"""
Tools for editing a lens's topics.

POST   /tracer/topics/split-suggest/    how one topic splits into smaller ones
POST   /tracer/topics/add-preview/      how many sessions a new topic would hold

Both need Topics live for the project (409 otherwise). A split suggestion
names its groups with the thinking model, so it needs the model gate (402)
and a place in the organization's hourly bound (429), and its model spend is
charged as Topics credits; one is kept for an hour per topic and taxonomy
version. The add preview only embeds the texts typed, so it needs the hourly
bound alone and is not charged.

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only projects in the caller's
organization and workspace. Both need write access to the workspace.
"""

import math
from collections import Counter
from datetime import timedelta

import structlog
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.omega_rate_window import Window, take, window_key
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics_edit_tools import (
    TopicAddPreviewRequestSerializer,
    TopicAddPreviewResponseSerializer,
    TopicSplitSuggestRequestSerializer,
    TopicSplitSuggestResponseSerializer,
)
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    OPEN_TOPICS,
    charge,
    credits_refused,
    current_version,
    lens_ids,
    model_gate,
    rate_limited,
    request_organization,
    scoped_project,
    topics_off,
    within_hourly_bound,
)

logger = structlog.get_logger(__name__)

SPLIT_SUGGESTS_PER_HOUR = 30
ADD_PREVIEWS_PER_USER_PER_HOUR = 200
ADD_PREVIEWS_PER_HOUR = 1000
SPLIT_CACHE_SECONDS = 3600
# What a split's credit check is priced as, in session reads: it reads no
# session again, and makes at most four short calls, one to name each group,
# on the larger model.
SPLIT_CREDIT_SAMPLE = 10
SPLIT_WINDOW = timedelta(days=30)
UNIT_IDS_SAMPLE = 200
BILLING_SOURCE = "topics"
# The API's outcome buckets, from what a session's reading recorded.
OUTCOME_BUCKETS = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
SPLIT_LIMIT = "Too many split requests this hour. Try again later."
# By the window that refused: the user's own, then the organization's.
PREVIEW_LIMITS = (
    "You've used this hour's previews. Try again in {n} min.",
    "Your organization has used this hour's previews. Try again in {n} min.",
)
MODEL_UNAVAILABLE = "The model couldn't suggest a split right now. Try again shortly."


def split_cache_key(topic_id, version: int) -> str:
    """Where a topic's split suggestion is kept for one taxonomy version."""
    return f"topics-split-suggest:{topic_id}:{version}"


def _split_cache_key(topic, version: int) -> str:
    return split_cache_key(topic.id, version)


def _still_sorting(topic) -> bool:
    progress = topic.sort_progress if isinstance(topic.sort_progress, dict) else {}
    return bool(progress.get("started_at")) and not progress.get("finished_at")


def _lens_mode(config, lens: str) -> str:
    for entry in (config.lenses if config else None) or []:
        if isinstance(entry, dict) and str(entry.get("id")) == lens:
            return entry.get("mode") or "auto"
    return "auto"


def _conflict(gm, message: str, code: str):
    return gm.custom_error_response(status.HTTP_409_CONFLICT, message, code=code)


def _outcomes(project, unit_ids) -> dict:
    """The units' outcomes in the API's buckets."""
    from tracer.services.topics import store

    counts: Counter[str] = Counter()
    if unit_ids:
        for fact in store.facts(project, unit_ids=set(unit_ids)):
            outcome = getattr(fact, "outcome", "") or ""
            counts[OUTCOME_BUCKETS.get(outcome, "unclear")] += 1
    return {bucket: counts.get(bucket, 0) for bucket in BUCKETS}


def _topic_total(project, topic) -> int:
    """The topic's units over the last 30 days, at least 1."""
    from tracer.services.topics import store

    now = timezone.now()
    rows = store.assignments(
        project,
        topic.lens,
        window=(now - SPLIT_WINDOW, now),
        topic_ids=[str(topic.id)],
    )
    if hasattr(rows, "filter") and hasattr(rows, "count"):
        total = rows.count()
    else:
        total = len(list(rows))
    return max(int(total), 1)


def _suggestions(project, topic, parts, total: int) -> list[dict]:
    shown = []
    for part in parts:
        unit_ids = [str(unit_id) for unit_id in part.get("unit_ids") or []]
        shown.append(
            {
                "name": part["name"],
                "sessions": int(part["sessions"]),
                "share": round(int(part["sessions"]) / total, 3),
                "outcomes": _outcomes(project, unit_ids),
                "unit_ids_sample": unit_ids[:UNIT_IDS_SAMPLE],
                "from": part.get("from") or "cluster",
            }
        )
    return shown


class TopicSplitSuggestView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicSplitSuggestRequestSerializer,
        responses={
            200: TopicSplitSuggestResponseSerializer,
            409: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """The smaller topics one topic splits into, largest first: along
        its subtopics when its sessions sit in them, else groups of its
        sessions named by the model. Nothing is changed."""
        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        off = topics_off(self._gm, config)
        if off:
            return off
        topic = Topic.objects.filter(
            project=project, id=data["topic_id"], status__in=OPEN_TOPICS
        ).first()
        if topic is None:
            return self._gm.not_found("Topic not found")
        if _still_sorting(topic):
            return _conflict(self._gm, "This topic is still sorting.", "still_sorting")
        key = _split_cache_key(topic, current_version(project, topic.lens))
        kept = cache.get(key)
        if kept is not None:
            return self._gm.success_response(kept)
        denied = model_gate(self._gm, organization)
        if denied:
            return denied
        if not within_hourly_bound(
            "split_suggest", organization.id, SPLIT_SUGGESTS_PER_HOUR
        ):
            return rate_limited(self._gm, SPLIT_LIMIT)
        refused = credits_refused(
            self._gm, organization, project, sample_size=SPLIT_CREDIT_SAMPLE
        )
        if refused:
            return refused
        try:
            from ee.agenthub.insights.llm import InsightModelError, Spend
            from ee.agenthub.topics.split_suggest import propose_split
        except ImportError:
            return _conflict(
                self._gm, "Splitting isn't available in this build.", "unavailable"
            )
        spend = Spend()
        try:
            parts = propose_split(project, topic, spend=spend)
        except InsightModelError:
            logger.warning("topics_split_suggest_unread", topic_id=str(topic.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                MODEL_UNAVAILABLE,
                code="model_unavailable",
            )
        charge(
            organization,
            spend,
            BILLING_SOURCE,
            topic.id,
            workspace_id=project.workspace_id,
        )
        # The shares are over the topic's last 30 days; the drawer heads
        # them with that count, not the page's window.
        total = _topic_total(project, topic)
        result = {
            "suggestions": _suggestions(project, topic, parts, total),
            "total": total,
        }
        cache.set(key, result, timeout=SPLIT_CACHE_SECONDS)
        return self._gm.success_response(result)


class TopicAddPreviewView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicAddPreviewRequestSerializer,
        responses={
            200: TopicAddPreviewResponseSerializer,
            409: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """How many sessions a week a topic described by a name, a
        description and example phrases would hold, the topics they are in
        now, and five of them. Nothing is changed."""
        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        off = topics_off(self._gm, config)
        if off:
            return off
        lens = data["lens"]
        if lens not in lens_ids(config):
            return self._gm.bad_request("Choose a grouping.")
        if _lens_mode(config, lens) == "list":
            return _conflict(
                self._gm, "Topics in this grouping come from its list.", "list_lens"
            )
        org_id, user_id = str(organization.id), str(request.user.id)
        decision = take(
            [
                Window(
                    window_key("topics_add_preview", "user", org_id, user_id),
                    ADD_PREVIEWS_PER_USER_PER_HOUR,
                    3600,
                ),
                Window(
                    window_key("topics_add_preview", "org", org_id),
                    ADD_PREVIEWS_PER_HOUR,
                    3600,
                ),
            ]
        )
        if not decision.allowed:
            minutes = max(1, math.ceil(decision.wait_seconds / 60))
            assert decision.refused_by is not None
            message = PREVIEW_LIMITS[decision.refused_by]
            return rate_limited(self._gm, message.format(n=minutes))
        from tracer.services.topics import add_preview

        try:
            result = add_preview.preview(
                project,
                config,
                lens,
                name=data["name"],
                description=data["description"],
                examples=data["examples"],
            )
        except add_preview.PreviewUnavailable:
            return _conflict(
                self._gm,
                "Preview isn't available right now.",
                "embeddings_unavailable",
            )
        return self._gm.success_response(result)
