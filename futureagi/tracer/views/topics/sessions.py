"""
A topic's units, one unit's transcript, and why the topic ends badly.

GET  /tracer/topics/<topic_id>/sessions/     E11: examples, every unit, or
                                             the units that ended badly
GET  /tracer/topics/transcript/              E12: one unit's conversation
POST /tracer/topics/<topic_id>/root-cause/   E13: read why it ends badly

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, reads only projects in the caller's organization
and workspace, and answers 409 until Topics is live for the project. E11 and
E12 are reads. E13 spends model credits, so Viewers may not call it (403);
it needs the model gate (402) and a place in the organization's hourly bound
(429), and a cause under a day old is returned without a call.
"""

from datetime import UTC, timedelta

import structlog
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics_sessions import (
    TopicRootCauseRequestSerializer,
    TopicRootCauseResponseSerializer,
    TopicSessionsQuerySerializer,
    TopicSessionsResponseSerializer,
    TopicTranscriptQuerySerializer,
    TopicTranscriptResponseSerializer,
    encode_cursor,
)
from tracer.services.topics import store, transcript, verdicts
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    TopicFilterError,
    charge,
    credits_refused,
    filtered_unit_ids,
    model_gate,
    rate_limited,
    request_organization,
    scoped_project,
    topics_off,
    within_hourly_bound,
)

logger = structlog.get_logger(__name__)

# Fact outcomes that ended badly for the Ended badly card.
ENDED_BADLY = ("escalated", "unresolved", "abandoned")
# Fact outcomes a root cause reads (with failure_present).
FAILING = ("unresolved", "abandoned", "escalated", "partially_resolved")
FAILING_BUCKETS = ("unresolved", "escalated")
EXAMPLE_POOL = 200
EXAMPLES = 3
CARD_CHARS = 200
DAILY_DAYS = 14

ROOT_CAUSE_BOUND = "root_cause"
ROOT_CAUSES_PER_HOUR = 30
ROOT_CAUSE_FRESH = timedelta(hours=24)
ROOT_CAUSE_WINDOW = timedelta(days=14)
ROOT_CAUSE_SUMMARIES = 20
ROOT_CAUSE_MIN = 3
BILLING_SOURCE = "topics"
CAUSE_LIMIT = "Too many cause reads this hour. Try again later."
CAUSE_UNREAD = "The cause couldn't be read right now. Try again shortly."


def _unit(config) -> str:
    return getattr(config, "unit", None) or "sessions"


def _unit_label(project, config) -> dict:
    unit = _unit(config)
    if unit == "sessions":
        return {"one": "session", "many": "sessions"}
    if getattr(project, "source", "") == "simulator":
        return {"one": "call", "many": "calls"}
    return {"one": "run", "many": "runs"}


def _iso(value):
    return value.isoformat() if value is not None else None


def _fallback_ask(fact) -> str:
    want = (fact.lens_readings or {}).get("want") or {}
    answer = want.get("answer") if isinstance(want, dict) else None
    return transcript.cut(answer or fact.summary or "", CARD_CHARS)


def _reading(fact) -> dict:
    """What a unit's reading recorded, for a drawer whose conversation text
    can't be read: what the user asked for and what the agent did, each in
    one line, and the words quoted from it."""
    readings = fact.lens_readings if isinstance(fact.lens_readings, dict) else {}

    def answer(lens: str) -> str:
        reading = readings.get(lens)
        value = reading.get("answer") if isinstance(reading, dict) else None
        return transcript.cut(str(value or ""), CARD_CHARS)

    quotes = [
        transcript.cut(str(quote.get("quote") or ""), CARD_CHARS)
        for quote in fact.quotes or []
        if isinstance(quote, dict) and quote.get("quote")
    ]
    return {"asked": answer("want"), "did": answer("did"), "quotes": quotes[:3]}


def _turn(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fallback_reply(fact) -> str:
    """The quote at the turn where the unit broke, as the cross view reads
    it; '' without one. Any other quote (often the user's own words) is
    never shown as the agent's reply. A run or a call is one exchange, so
    its user's ask and the reply that broke share turn 1: the reply is the
    last quote there, and a turn holding only the ask has no reply."""
    turn = transcript.broke_turn_of(fact)
    if turn is None:
        return ""
    at_turn = [
        str(quote.get("quote") or "")
        for quote in fact.quotes or []
        if isinstance(quote, dict) and _turn(quote.get("turn")) == turn
    ]
    if not at_turn or (turn == 1 and len(at_turn) == 1):
        return ""
    return transcript.cut(at_turn[-1], CARD_CHARS)


def example_card(
    fact,
    *,
    ask=None,
    reply=None,
    broke=None,
    tool_failed=False,
    diagnosis=None,
) -> dict:
    """ExampleCard (CONTRACT §2.7.0) for a fact. ``tool_failed``: a tool
    reply in its text says the step did not happen. ``diagnosis``: what its
    reading found (``transcript.diagnosis``)."""
    return {
        "unit_id": fact.unit_id,
        "started_at": _iso(fact.started_at),
        "outcome": transcript.bucket(fact.outcome),
        "user_id": fact.user_id or "",
        "chips": transcript.chips_for(fact.attrs),
        "ask": _fallback_ask(fact) if ask is None else transcript.cut(ask, CARD_CHARS),
        "broke_reply": _fallback_reply(fact)
        if reply is None
        else transcript.cut(reply, CARD_CHARS),
        "broke_turn": transcript.broke_turn_of(fact) if broke is None else broke,
        "summary": fact.summary or "",
        "moved_out": False,
        "tool_failed": tool_failed,
        "diagnosis": diagnosis,
    }


def _first_chip(fact):
    chips = transcript.chips_for(fact.attrs, limit=1)
    return chips[0]["value"] if chips else None


def pick_examples(facts: list) -> list:
    """Three units that cover how the topic ends, newest first within each
    rule: the newest failing unit that broke at a known turn (else any
    failing one); a failing unit unlike it (another first chip or outcome);
    the newest resolved unit (else partial, else unclear); then the newest
    of the rest. Failing ones come first."""
    failing = [f for f in facts if transcript.bucket(f.outcome) in FAILING_BUCKETS]
    picks = []
    first = next((f for f in failing if transcript.broke_turn_of(f) is not None), None)
    first = first or (failing[0] if failing else None)
    if first is not None:
        picks.append(first)
        second = next(
            (
                f
                for f in failing
                if f is not first
                and (
                    _first_chip(f) != _first_chip(first)
                    or transcript.bucket(f.outcome) != transcript.bucket(first.outcome)
                )
            ),
            None,
        )
        if second is not None:
            picks.append(second)
    for wanted in ("resolved", "partial", "unclear"):
        good = next(
            (
                f
                for f in facts
                if f not in picks and transcript.bucket(f.outcome) == wanted
            ),
            None,
        )
        if good is not None:
            picks.append(good)
            break
    for fact in facts:
        if len(picks) >= EXAMPLES:
            break
        if fact not in picks:
            picks.append(fact)
    picks = picks[:EXAMPLES]
    return sorted(
        picks,
        key=lambda f: 0 if transcript.bucket(f.outcome) in FAILING_BUCKETS else 1,
    )


class DeletionsUnread(Exception):
    """Which units of a list were deleted can't be told right now."""


def _still_there(project, unit: str, facts: list, loaded=()) -> list:
    """The facts whose unit was not deleted: the reading of a deleted one
    holds its words until the clean-up has run, so it is no row of a list.
    ``loaded``: the units whose text was just read. Raises DeletionsUnread
    rather than showing words of a unit that may be gone."""
    ids = [fact.unit_id for fact in facts]
    live = [one for one in ids if transcript.canonical_unit_id(unit, one) in loaded]
    try:
        gone = transcript.deleted_units(project.id, unit, ids, live=live)
    except Exception as exc:  # noqa: BLE001 - any read failure is a retryable 503
        logger.warning("topic_units_deletion_unread", project_id=str(project.id))
        raise DeletionsUnread from exc
    return [fact for fact in facts if str(fact.unit_id) not in gone]


def _diagnoses(project, facts: list, said: dict | None = None) -> dict:
    """What each fact's reading found, by the fact's id, with the newest word
    of a person on it (``said``: ``verdicts.newest``)."""
    names = transcript.eval_names(project, facts)
    return {
        fact.pk: {
            **transcript.diagnosis(fact, names),
            "verdict": (said or {}).get(fact.pk),
        }
        for fact in facts
    }


def _example_cards(
    project, unit: str, facts: list, said: dict | None = None
) -> list[dict]:
    """The cards of the units that were not deleted, with the ask and the
    reply read from each unit's text; a unit that can't be read keeps its
    reading's words."""
    try:
        loaded = transcript.load_turns(project.id, unit, [f.unit_id for f in facts])
    except Exception:  # noqa: BLE001 - an unread transcript falls back to the reading
        logger.warning(
            "topic_examples_unread", project_id=str(project.id), units=len(facts)
        )
        loaded = {}
    facts = _still_there(project, unit, facts, loaded)
    diagnoses = _diagnoses(project, facts, said)
    cards = []
    for fact in facts:
        text = loaded.get(transcript.canonical_unit_id(unit, fact.unit_id))
        found = diagnoses[fact.pk]
        if not text or not text.get("content"):
            # No text, or text whose full content can't be read now: the
            # card keeps its reading's words, never a preview.
            cards.append(example_card(fact, diagnosis=found))
            continue
        turns = transcript.parse_turns(
            text["content"],
            unit=unit,
            broke_turn=transcript.broke_turn_of(fact),
            quotes=fact.quotes,
        )
        call = transcript.holds_call(text["content"])
        ask, reply, _ = transcript.ask_and_reply(turns, call=call)
        found["quotes"] = transcript.in_broken_reply(found["quotes"], turns)
        cards.append(
            example_card(
                fact,
                ask=ask or None,
                # A call whose quotes hold no reply shows none, never one of
                # them, such as the caller's words, in its place.
                reply=reply if call else reply or None,
                tool_failed=transcript.tool_failed(turns),
                diagnosis=found,
            )
        )
    return cards


def _daily(rows, end) -> list[dict]:
    last = end.astimezone(UTC).date()
    days = [last - timedelta(days=DAILY_DAYS - 1 - i) for i in range(DAILY_DAYS)]
    counts = {
        row["day"]: row["n"]
        for row in rows.annotate(day=TruncDate("started_at", tzinfo=UTC))
        .values("day")
        .annotate(n=Count("id"))
        .order_by()
    }
    week = (end - timedelta(days=7)).astimezone(UTC).date()
    return [
        {
            "date": day.isoformat(),
            "sessions": counts.get(day, 0),
            "this_week": day > week,
        }
        for day in days
    ]


def _outcomes(rows) -> dict[str, int]:
    """How many of these units ended each way, by the API's buckets."""
    counts = dict.fromkeys(transcript.BUCKETS, 0)
    for row in rows.order_by().values("fact__outcome").annotate(n=Count("id")):
        counts[transcript.bucket(row["fact__outcome"])] += row["n"]
    return counts


class TopicSessionsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _rows(self, project, topic, window, matched, data):
        rows = store.assignments(
            project,
            topic.lens,
            window=window,
            topic_ids=[str(topic.id)],
            unit_ids=matched,
            include_other=False,
        )
        if data.get("sub_topic_id"):
            rows = rows.filter(sub_topic_id=data["sub_topic_id"])
        if data.get("outcome"):
            rows = rows.filter(
                fact__outcome__in=transcript.BUCKET_OUTCOMES[data["outcome"]]
            )
        if data["kind"] == "ended_badly" or (
            data["ended_badly"] and data["kind"] in ("ids", "all")
        ):
            rows = rows.filter(fact__outcome__in=ENDED_BADLY)
        return rows

    def _unread(self, project, config):
        many = _unit_label(project, config)["many"]
        return self._gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"The {many} of this topic couldn't be read right now. Try again.",
            code="topics_unavailable",
        )

    @topics_gated
    @validated_request(
        query_serializer=TopicSessionsQuerySerializer,
        responses={
            200: TopicSessionsResponseSerializer,
            409: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, topic_id):
        """A topic's units in the window: three examples that cover how they
        end, every unit newest first, the units that ended badly with 14 days
        of counts, or just their ids. A unit that was deleted is no row, also
        while its reading is not removed yet; the page and the ids keep its
        place."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        topic = Topic.objects.filter(project=project, id=topic_id).first()
        if topic is None:
            return self._gm.not_found("Topic not found")
        topic = store.resolve_topic(topic)
        unit = _unit(config)
        start, end = data["start"], data["end"]
        try:
            matched = filtered_unit_ids(
                request, project, unit, data["filters"], (start, end)
            )
        except TopicFilterError as exc:
            return exc.response(self._gm)
        rows = self._rows(project, topic, (start, end), matched, data)
        kind = data["kind"]

        if kind == "ids":
            ordered = rows.order_by("-started_at", "-id")
            ids = list(ordered.values_list("unit_id", flat=True)[: data["limit"]])
            unfiltered = self._rows(project, topic, (start, end), None, data)
            answer = {
                "total": rows.count(),
                "rows": [],
                "next_cursor": None,
                "daily": None,
                "ids": ids,
                "checked": verdicts.checked(project, topic.lens, unfiltered, matched),
            }
            if data["outcomes"]:
                # Of the whole list, whichever part of it the ids are.
                whole = {**data, "outcome": None, "ended_badly": False}
                answer["outcomes"] = _outcomes(
                    self._rows(project, topic, (start, end), matched, whole)
                )
            return self._gm.success_response(answer)

        if kind == "examples":
            pool = list(
                rows.select_related("fact").order_by("-started_at", "-id")[
                    :EXAMPLE_POOL
                ]
            )
            facts = [row.fact for row in pool if row.fact is not None]
            picks = pick_examples(facts)
            said = verdicts.newest(project, topic.lens, picks, request.user)
            try:
                cards = _example_cards(project, unit, picks, said)
            except DeletionsUnread:
                return self._unread(project, config)
            return self._gm.success_response(
                {
                    "total": rows.count(),
                    "rows": cards,
                    "next_cursor": None,
                    "daily": None,
                }
            )

        total = rows.count()
        daily = None
        if kind == "ended_badly":
            # The 14 days reach past the request's window, so the filters
            # are resolved again over them.
            day_window = (end - timedelta(days=DAILY_DAYS), end)
            day_matched = None
            if data["filters"]:
                try:
                    day_matched = filtered_unit_ids(
                        request, project, unit, data["filters"], day_window
                    )
                except TopicFilterError as exc:
                    return exc.response(self._gm)
            day_rows = self._rows(project, topic, day_window, day_matched, data)
            daily = _daily(day_rows, end)
        page_size = data["page_size"]
        page, next_cursor = [], None
        if page_size:
            ordered = rows.select_related("fact").order_by("-started_at", "-id")
            if data["cursor"]:
                at, row_id = data["cursor"]
                ordered = ordered.filter(
                    Q(started_at__lt=at) | Q(started_at=at, id__lt=row_id)
                )
            skip = data.get("offset") or 0
            page = list(ordered[skip : skip + page_size + 1])
            if len(page) > page_size:
                page = page[:page_size]
                last = page[-1]
                next_cursor = encode_cursor(last.started_at, last.id)
        facts = [row.fact for row in page if row.fact is not None]
        said = verdicts.newest(project, topic.lens, facts, request.user)
        try:
            if data["words"]:
                cards = _example_cards(project, unit, facts, said)
            else:
                facts = _still_there(project, unit, facts)
                found = _diagnoses(project, facts, said)
                cards = [example_card(fact, diagnosis=found[fact.pk]) for fact in facts]
        except DeletionsUnread:
            return self._unread(project, config)
        return self._gm.success_response(
            {
                "total": total,
                "rows": cards,
                "next_cursor": next_cursor,
                "daily": daily,
            }
        )


class TopicTranscriptView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _text(self, project, unit: str, stored_id: str, data) -> dict:
        """The unit's words and what stands beside them or, without ``words``,
        what is known by its ids alone; empty when nothing of it is left."""
        if not data["words"]:
            return transcript.load_exchanges(project.id, unit, stored_id)
        loaded = transcript.load_turns(project.id, unit, [stored_id], whole=True)
        return loaded.get(stored_id) or {}

    @topics_gated
    @validated_request(
        query_serializer=TopicTranscriptQuerySerializer,
        responses={
            200: TopicTranscriptResponseSerializer,
            409: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """One unit's conversation: its messages, a timeline marking where it
        broke, its topic in the lens, and where it opens in Observe. Without
        ``words`` only its reading, with the traces of the turns that names."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        unit = _unit(config)
        label = _unit_label(project, config)
        unit_id = transcript.canonical_unit_id(unit, data["unit_id"])
        lens = data["lens"]
        fact = store.facts(project, unit=unit, unit_ids={unit_id}).first()
        # The fact is found by any spelling of its id; its spans have only one.
        stored_id = fact.unit_id if fact else unit_id
        # Whether a run or a call is still there is not told by its id.
        unseen = unit == "traces" and not data["words"]
        try:
            text = self._text(project, unit, stored_id, data)
            if fact is None and unseen:
                text = {}
            elif (
                fact
                and (unseen or not text)
                and transcript.was_deleted(project.id, unit, stored_id)
            ):
                # Its reading is on its way out too: nothing of it is shown.
                fact, text = None, {}
        except transcript.TooManyExchanges:
            if data["all_traces"]:
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST,
                    f"This {label['one']} has more than "
                    f"{transcript.MOST_EXCHANGES:,} traces, too many to list.",
                    code="too_many_traces",
                )
            # Its reading is told; which trace each of its turns is, is not.
            text = {"exchanges": []}
        except Exception:  # noqa: BLE001 - any read failure is a retryable 503
            logger.warning("topic_transcript_unread", project_id=str(project.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"This {label['one']} couldn't be read right now. Try again.",
                code="transcript_unavailable",
            )
        if not text and fact is None:
            return self._gm.not_found(f"This {label['one']} is no longer available")
        entries = store.topics_for_units(project, [unit_id], [lens]).get(unit_id) or []
        entry = next((e for e in entries if e.get("lens") == lens), None)
        topic = (
            {
                "id": str(entry["topic_id"]),
                "name": entry.get("name") or "",
                "lens": entry.get("lens") or lens,
            }
            if entry and entry.get("topic_id")
            else None
        )
        # The conversation's text is no longer stored (or was never kept):
        # the drawer reads what its reading recorded instead of nothing. A
        # text that is stored but whose full content can't be read is said
        # so (``content_unavailable``): it can't be shown, it isn't gone.
        # Without ``words`` nobody looked: only a unit with no trace left has
        # none.
        words = data["words"]
        missing = not (text.get("content") if words else text)
        unavailable = bool(text.get("content_unavailable"))
        turns: list[dict] = []
        if words and not missing:
            broke_turn = transcript.broke_turn_of(fact) if fact else None
            turns = transcript.parse_turns(
                text["content"],
                unit=unit,
                broke_turn=broke_turn,
                quotes=fact.quotes if fact else None,
            )
            # Nothing marked in a recorded call means that no quote holds the
            # agent's words: its last reply is not where it broke either.
            if transcript.holds_call(text["content"]):
                broke_turn = None
            # A person reads what was written, every turn of it, not the
            # one-line, cut text the model reads.
            turns = transcript.whole_messages(
                turns, text.get("said"), broke_turn=broke_turn
            )
        reading = _reading(fact) if fact and missing else None
        # Nothing is known of a unit whose reading went out with it (above).
        found = (
            transcript.diagnosis(fact, transcript.eval_names(project, [fact]))
            if fact
            else None
        )
        started_at = fact.started_at if fact else text.get("time")
        said = verdicts.of_reading(project, lens, fact, request.user) if fact else []
        listed = (
            [] if missing else transcript.exchanges(project.id, text.get("exchanges"))
        )
        if not (words or data["all_traces"]):
            named = transcript.named_turns(found, said)
            listed = [one for one in listed if one["turn"] in named]
        return self._gm.success_response(
            {
                "unit_id": unit_id,
                "unit": unit,
                "unit_label": label,
                "started_at": _iso(started_at),
                "outcome": transcript.bucket(fact.outcome) if fact else "unclear",
                "topic": topic,
                "summary": fact.summary if fact else "",
                "chips": transcript.chips_for(fact.attrs if fact else {}),
                "timeline": transcript.timeline(turns),
                "turns": turns,
                "links": transcript.links(
                    project.id, unit, unit_id, text.get("trace_ids")
                ),
                "text_missing": missing,
                "content_unavailable": unavailable,
                "reading": reading,
                "diagnosis": found,
                "verdicts": said,
                "exchanges": listed,
            }
        )


def failing_summaries(project, topic, now) -> list[dict]:
    """Up to 20 of the topic's units that ended badly in the last 14 days,
    newest first, as the root cause reads them."""
    rows = (
        store.assignments(
            project,
            topic.lens,
            window=(now - ROOT_CAUSE_WINDOW, now),
            topic_ids=[str(topic.id)],
            include_other=False,
        )
        .filter(Q(fact__outcome__in=FAILING) | Q(fact__failure_present=True))
        .select_related("fact")
        .order_by("-started_at", "-id")[:ROOT_CAUSE_SUMMARIES]
    )
    out = []
    for row in rows:
        fact = row.fact
        if fact is None:
            continue
        attrs = fact.attrs or {}
        out.append(
            {
                "unit_id": fact.unit_id,
                "fact_id": str(fact.pk),
                "outcome": transcript.bucket(fact.outcome),
                "summary": fact.summary or "",
                "failure_mode": fact.failure_mode or "",
                "quotes": [
                    q.get("quote") if isinstance(q, dict) else str(q)
                    for q in fact.quotes or []
                    if q
                ],
                "attrs": {
                    key: attrs[key]
                    for key in ("prompt_version", "service_version", "model")
                    if attrs.get(key) not in (None, "")
                },
                "started_at": _iso(fact.started_at),
            }
        )
    return out


def _kept_cause(topic, now) -> dict | None:
    kept = getattr(topic, "root_cause", None) or {}
    if not isinstance(kept, dict) or not kept.get("text"):
        return None
    try:
        as_of = parse_datetime(str(kept.get("as_of") or ""))
    except ValueError:
        as_of = None
    if as_of is None:
        return None
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    return kept if now - as_of < ROOT_CAUSE_FRESH else None


class TopicRootCauseView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicRootCauseRequestSerializer,
        responses={
            200: TopicRootCauseResponseSerializer,
            409: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request, topic_id):
        """Read why the topic's units end badly: one sentence, up to two
        quotes as evidence, and a suggested fix. A cause under a day old is
        returned as it is unless `refresh` is set."""
        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config)
        if refused is not None:
            return refused
        topic = Topic.objects.filter(project=project, id=topic_id).first()
        if topic is None:
            return self._gm.not_found("Topic not found")
        topic = store.resolve_topic(topic)
        now = timezone.now()
        if not data["refresh"]:
            kept = _kept_cause(topic, now)
            if kept is not None:
                return self._gm.success_response(
                    {
                        "text": kept.get("text") or "",
                        "evidence": kept.get("evidence") or [],
                        "fix": kept.get("fix"),
                        "as_of": kept.get("as_of"),
                        "why": None,
                    }
                )
        denied = model_gate(self._gm, organization)
        if denied:
            return denied
        summaries = failing_summaries(project, topic, now)
        if len(summaries) < ROOT_CAUSE_MIN:
            return self._gm.success_response(
                {
                    "text": "",
                    "evidence": [],
                    "fix": None,
                    "as_of": now.isoformat(),
                    "why": None,
                }
            )
        if not within_hourly_bound(
            ROOT_CAUSE_BOUND, organization.id, ROOT_CAUSES_PER_HOUR
        ):
            return rate_limited(self._gm, CAUSE_LIMIT)
        refused = credits_refused(
            self._gm, organization, project, sample_size=len(summaries)
        )
        if refused:
            return refused
        try:
            from ee.agenthub.insights.llm import InsightModelError, Spend
            from ee.agenthub.topics.root_cause import write_root_cause
        except ImportError:
            return self._gm.custom_error_response(
                status.HTTP_403_FORBIDDEN,
                "Topics is not available in this edition.",
                code="feature_unavailable",
            )
        spend = Spend()
        try:
            result = write_root_cause(project, topic, summaries, spend=spend)
        except InsightModelError:
            logger.warning("topic_root_cause_unread", project_id=str(project.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                CAUSE_UNREAD,
                code="topics_unavailable",
            )
        finally:
            charge(organization, spend, BILLING_SOURCE, f"root_cause:{topic.id}")
        result = result or {}
        return self._gm.success_response(
            {
                "text": result.get("text") or "",
                "evidence": result.get("evidence") or [],
                "fix": result.get("fix"),
                "as_of": result.get("as_of") or now.isoformat(),
                "why": None,
            }
        )
