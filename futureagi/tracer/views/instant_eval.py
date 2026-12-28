"""
Instant eval's History, and what the run endpoints share.

GET /tracer/instant-eval/runs/   past Instant eval runs of a project, newest
                                 first, with their answer split
GET /tracer/instant-eval/recent/ the latest questions of each project the
                                 caller can open, for the Insights hub

The runs themselves (estimate, start, summary, rows, export, control) are in
``tracer.views.instant_eval_scale``.
"""

import hashlib
import json
from collections import Counter
from datetime import UTC, timedelta
from functools import wraps

from django.core.cache import cache
from django.db.models import CharField, Exists, F, Func, Max, OuterRef, Window
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import RowNumber
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiErrorObjectSerializer,
    ApiErrorResponseSerializer,
)
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import JsonValueField
from tracer.models.eval_task import EvalTask, RunType
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.services.insights_hub import gate as insights_hub_gate
from tracer.services.instant_eval_run import (
    IN_FLIGHT_S,
    PAUSING,
    _iso,
    _task_ids,
    asked_order,
)
from tracer.utils.workspace_scope import request_project_queryset
from tracer.views._license import InstantEvalLicenseRequired

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}

# The most rows a run that names none is taken to have answered, when its
# rows are read back from the eval logger.
MAX_ANSWER_ROWS = 2000


def _org(request):
    return getattr(request, "organization", None) or request.user.organization


def _project(request, project_id):
    return (
        request_project_queryset(
            request, organization=getattr(request, "organization", None)
        )
        .filter(id=project_id)
        .first()
    )


# ─── History ────────────────────────────────────────────────────────────────
HISTORY_SCAN = 500
INSTANT_TASK_PREFIX = "Instant eval"
# A live ("Keep answering") task in these states answers new rows, or will.
LIVE_TASK_STATUSES = ("pending", "running")
# How long a page of live tasks' answer counts is kept.
LIVE_TALLY_TTL = 60
# A finished run's history line is a few hundred bytes and its key moves with
# the run's answers version and update time, so this only bounds the cache.
# Long, because a page whose lines all expired counts up to 50 runs at once.
HISTORY_TALLY_TTL = 30 * 24 * 60 * 60


class InstantEvalRunsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit = serializers.ChoiceField(
        choices=["traces", "spans", "sessions", "users"], required=False
    )
    search = serializers.CharField(max_length=200, required=False, allow_blank=True)
    # One run, for a page that opens it by id.
    task_id = serializers.UUIDField(required=False)
    # The questions answered live ("Keep answering" tasks still running)
    # instead of the runs: the hub's "Always on" cards.
    live = serializers.BooleanField(required=False, default=False)
    page_number = serializers.IntegerField(min_value=0, required=False, default=0)
    page_size = serializers.IntegerField(
        min_value=1, max_value=50, required=False, default=20
    )


class InstantEvalRunSerializer(serializers.Serializer):
    task_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    created_at = serializers.CharField(allow_null=True)
    status = serializers.CharField()
    run_type = serializers.CharField()
    unit = serializers.CharField()
    reads = serializers.CharField(allow_blank=True, allow_null=True)
    rows = serializers.IntegerField()
    config_ids = serializers.ListField(child=serializers.CharField())
    questions = serializers.ListField(child=serializers.CharField())
    counts = serializers.DictField(
        child=serializers.DictField(child=serializers.IntegerField())
    )
    answered = serializers.IntegerField()
    pending = serializers.IntegerField()
    # When the last answer landed, once every row has one.
    finished_at = serializers.CharField(allow_null=True, required=False)
    # When the run last moved: its last answer, or its task's last change
    # (a start, a pause). History tells a live run that has stopped moving
    # by it, without asking Temporal about each run.
    last_activity_at = serializers.CharField(allow_null=True, required=False)
    # Runs started from the Ask page: who started it, what it was expected to
    # cost, and how big the view it sampled was.
    created_by = serializers.CharField(allow_null=True, required=False)
    credits_estimate = serializers.FloatField(allow_null=True, required=False)
    population = serializers.IntegerField(allow_null=True, required=False)
    is_sample = serializers.BooleanField(required=False)
    # What the run was asked about: the view's date option, how its scope
    # read, and the window it read ({"from", "to"}).
    date_preset = serializers.CharField(allow_null=True, required=False)
    label = serializers.CharField(allow_null=True, allow_blank=True, required=False)
    window = serializers.JSONField(allow_null=True, required=False)
    # A user question's sessions read; its rows and counts are its users.
    sessions = serializers.IntegerField(allow_null=True, required=False)


class InstantEvalRunsResultSerializer(serializers.Serializer):
    runs = InstantEvalRunSerializer(many=True)
    has_more = serializers.BooleanField()


class InstantEvalRunsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalRunsResultSerializer()


def _task_rows(task) -> int:
    filters = task.filters or {}
    for key in ("session_id", "trace_id", "span_id"):
        if isinstance(filters.get(key), list):
            return len(filters[key])
    return int(task.spans_limit or 0)


def _legacy_tally(task_ids: list[str], out: dict[str, list]) -> None:
    """Runs whose answers are only in the eval logger: count them there."""
    from django.db import connection

    from tracer.services.instant_eval_summary import LABEL, PENDING

    rid = "COALESCE(l.trace_session_id::text, l.trace_id::text, l.observation_span_id)"
    with connection.cursor() as cur:
        # A row is settled once none of its questions' entries is pending: a
        # row with 1 of k answers is still pending on a multi-question run.
        cur.execute(
            "SELECT t, count(rid), count(rid) FILTER (WHERE settled), max(last) FROM ("
            f"SELECT l.eval_task_id AS t, {rid} AS rid, "
            f"bool_and(({LABEL}) <> '{PENDING}') AS settled, max(l.updated_at) AS last "
            "FROM tracer_eval_logger l WHERE l.eval_task_id = ANY(%(tasks)s) AND l.deleted = false "
            "GROUP BY 1, 2) x GROUP BY t",
            {"tasks": task_ids},
        )
        for tid, seen, settled, last in cur.fetchall():
            out[tid] = [int(seen), int(settled), last, {}, 0]
        cur.execute(
            f"SELECT l.eval_task_id, l.custom_eval_config_id::text, {LABEL} AS label, count(*) "
            "FROM tracer_eval_logger l WHERE l.eval_task_id = ANY(%(tasks)s) AND l.deleted = false "
            "GROUP BY 1, 2, 3",
            {"tasks": task_ids},
        )
        for tid, cfg, label, n in cur.fetchall():
            if label != PENDING and tid in out:
                out[tid][3].setdefault(cfg, {})[label] = int(n)


def _answer_tally(task_ids: list[str], out: dict[str, list]) -> None:
    """Runs whose answers are recorded as they land: count the narrow table."""
    from django.db import connection

    with connection.cursor() as cur:
        # A row is settled once every question of its run has an answer: a
        # row with 1 of k answers is still pending on a multi-question run.
        cur.execute(
            "SELECT a.task_id::text, "
            "count(*) FILTER (WHERE a.n >= GREATEST(COALESCE(r.questions, 1), 1)), "
            "max(a.last) FROM ("
            "SELECT task_id, row_id, count(*) AS n, max(answered_at) AS last "
            "FROM tracer_instant_eval_answer WHERE task_id = ANY(%(tasks)s::uuid[]) "
            "GROUP BY task_id, row_id) a "
            "LEFT JOIN tracer_instant_eval_run r ON r.eval_task_id = a.task_id "
            "GROUP BY a.task_id",
            {"tasks": task_ids},
        )
        for tid, settled, last in cur.fetchall():
            out[tid] = [0, int(settled), last, {}, 0]
        cur.execute(
            "SELECT task_id::text, config_id::text, label, count(*) "
            "FROM tracer_instant_eval_answer WHERE task_id = ANY(%(tasks)s::uuid[]) "
            "GROUP BY 1, 2, 3",
            {"tasks": task_ids},
        )
        for tid, cfg, label, n in cur.fetchall():
            out.setdefault(tid, [0, 0, None, {}, 0])[3].setdefault(cfg, {})[label] = (
                int(n)
            )


FINISHED = frozenset({"completed", "failed", "paused"})


def _latest(*times) -> str | None:
    """The latest of these times (naive ones are UTC), as ISO 8601."""
    known = [t if t.tzinfo else t.replace(tzinfo=UTC) for t in times if t]
    return _iso(max(known)) if known else None


def _unsettled_paused_ids(page: list[tuple]) -> set[str]:
    """Paused or cancelled task ids that still have in-flight eval entries."""
    candidates = [
        str(task.id)
        for task, run, _ in page
        if str(task.status) == "paused" or (run is not None and run.cancelled_at)
    ]
    if not candidates:
        return set()
    from tracer.models.observation_span import EvalEntryStatus, EvalLogger

    cutoff = timezone.now() - timedelta(seconds=IN_FLIGHT_S)
    return {
        str(tid)
        for tid in EvalLogger.objects.filter(
            eval_task_id__in=candidates,
            status=EvalEntryStatus.RUNNING,
            deleted=False,
            updated_at__gte=cutoff,
        )
        .values_list("eval_task_id", flat=True)
        .distinct()
    }


def _history_status(task, run, pending: int, *, in_flight: bool = False) -> str:
    """A run's state for History; a run that ended with rows unanswered
    stopped before finishing."""
    if run is not None and run.cancelled_at:
        return "cancelled"
    status = str(task.status)
    if status == "paused" and in_flight:
        return PAUSING
    if run is not None and pending and status in ("completed", "failed"):
        return "stalled"
    return status


def _user_tally(task, run, config_ids: list[str], value: list) -> None:
    """A user question counts its users, each once, under their rolled-up
    answer; the rows its run stored are their sessions."""
    from tracer.services.instant_eval_summary import RunView, user_answer_counts, zone

    users, settled, counts = user_answer_counts(
        RunView(
            task_id=str(task.id),
            row_type="sessions",
            unit="users",
            config_ids=config_ids,
            tz=zone("UTC"),
            cancelled=bool(run.cancelled_at),
        )
    )
    value[:] = [users, settled, value[2], counts, users, value[4]]


def _history_tally(
    page: list[tuple], *, unsettled: set[str] | None = None
) -> dict[str, tuple]:
    """Per task: rows logged, rows with an answer, the last update, the
    answer counts per question, the rows its run stored, and for a user
    question the sessions behind its users (its rows are then its users).
    Counted in SQL (from the narrow answer table where the run records one),
    and kept for a month once a run has finished."""
    from django.db import connection

    unsettled_ids = _unsettled_paused_ids(page) if unsettled is None else unsettled
    out: dict[str, list] = {}
    keys: dict[str, str] = {}
    for task, run, _ in page:
        tid = str(task.id)
        if tid in unsettled_ids:
            continue
        if str(task.status) in FINISHED or (run is not None and run.cancelled_at):
            stamp = task.updated_at.timestamp() if task.updated_at else 0
            version = run.answers_version if run is not None else -1
            keys[tid] = f"ie-history:v2:{task.id}:{version}:{stamp}"
    cached = cache.get_many(list(keys.values())) if keys else {}
    for tid, key in keys.items():
        # A copy the cache holds but won't give back (written before its
        # signing key changed) comes as None: counted again.
        if cached.get(key) is not None:
            out[tid] = list(cached[key])
    todo = [entry for entry in page if str(entry[0].id) not in out]
    synced = [str(t.id) for t, run, _ in todo if run is not None and run.answers_synced]
    legacy = [str(t.id) for t, run, _ in todo if run is None or not run.answers_synced]
    fresh: dict[str, list] = {}
    if synced:
        _answer_tally(synced, fresh)
    if legacy:
        _legacy_tally(legacy, fresh)
    if todo:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT task_id::text, count(*) FROM tracer_instant_eval_row "
                "WHERE task_id = ANY(%(tasks)s::uuid[]) GROUP BY task_id",
                {"tasks": [str(t.id) for t, _, _ in todo]},
            )
            for tid, n in cur.fetchall():
                fresh.setdefault(tid, [0, 0, None, {}, 0])[4] = int(n)
    for value in fresh.values():
        value.append(None)
    for task, run, config_ids in todo:
        tid = str(task.id)
        if tid in synced and run.unit == "users" and tid in fresh and config_ids:
            _user_tally(task, run, config_ids, fresh[tid])
    for tid, value in fresh.items():
        if tid in synced:
            # Every stored row is logged once the run has picked them.
            value[0] = value[4]
        out[tid] = value
        if tid in keys:
            cache.set(keys[tid], value, HISTORY_TALLY_TTL)
    return {tid: tuple(v) for tid, v in out.items()}


class InstantEvalRunsView(InstantEvalLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=InstantEvalRunsQuerySerializer,
        responses={200: InstantEvalRunsResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """Past Instant eval runs of a project, newest first, with their answer split."""
        params = request.validated_query_data
        project = _project(request, params["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        # A "Keep answering" task is continuous: it never finishes and isn't
        # a run, so History leaves it out (a page polls while a run is live).
        # A change explanation's re-score is that explanation's, not History's.
        tasks = EvalTask.objects.filter(
            project=project, deleted=False, name__startswith=INSTANT_TASK_PREFIX
        ).exclude(evals__config__has_key=RESCORE_CONFIG_KEY)
        if params.get("live"):
            # Only the live tasks still answering, for the "Always on" cards.
            tasks = tasks.filter(
                run_type=RunType.CONTINUOUS, status__in=LIVE_TASK_STATUSES
            )
        else:
            tasks = tasks.exclude(run_type=RunType.CONTINUOUS)
        if params.get("task_id"):
            tasks = tasks.filter(id=params["task_id"])
        if search := params.get("search"):
            # Match any question the run asked, not its task name prefix.
            matching_question = EvalTask.evals.through.objects.filter(
                evaltask_id=OuterRef("pk"),
                customevalconfig__config__instant_eval__question__icontains=search,
            )
            tasks = tasks.filter(Exists(matching_question))
        scanned = list(
            tasks.order_by("-created_at").prefetch_related("evals")[:HISTORY_SCAN]
        )
        runs = [
            entry
            for entry in _history_entries(scanned)
            if not params.get("unit") or entry[1] == params["unit"]
        ]
        start = params["page_number"] * params["page_size"]
        page = runs[start : start + params["page_size"]]
        # A live task never finishes, so its tally is never kept for good:
        # it is kept briefly instead, so the rails that read it every 30 s
        # count each task's answers once a minute at most.
        key = _live_key(project, page) if params.get("live") else None
        kept = _cache_read(key) if key else None
        if kept is not None:
            return self._gm.success_response(kept)
        body = {
            "runs": _history_rows(page, _billed()),
            "has_more": start + params["page_size"] < len(runs),
        }
        if key:
            _cache_write(key, body, LIVE_TALLY_TTL)
        return self._gm.success_response(body)


def _live_key(project, page: list[tuple]) -> str:
    """The cache key of a page of live tasks: the project and its tasks."""
    tasks = ",".join(str(task.id) for task, _, _ in page)
    return f"ie-live:v1:{project.id}:{hashlib.sha1(tasks.encode()).hexdigest()}"


def _cache_read(key: str):
    try:
        return cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a count
        return None


def _cache_write(key: str, value, ttl: int) -> None:
    try:
        cache.set(key, value, ttl)
    except Exception:  # noqa: BLE001 - a cache outage only costs a count
        return


def _billed() -> bool:
    """Credits are shown only where the run is billed."""
    from tracer.views.instant_eval_scale import shown_credits_per_answer

    return shown_credits_per_answer() is not None


def _history_entries(tasks: list) -> list[tuple]:
    """(task, unit, its questions) for each task, in order, that asked a
    question. The tasks come with their evals prefetched."""
    # A run knows its own unit; a question may have been asked of another.
    run_units = dict(
        InstantEvalRun.objects.filter(
            eval_task_id__in=[t.id for t in tasks]
        ).values_list("eval_task_id", "unit")
    )
    entries = []
    for task in tasks:
        # In the order the run asked them (its page opens on the first).
        metas = [
            (str(c.id), (c.config or {}).get("instant_eval") or {})
            for c in asked_order(task, list(task.evals.all()))
        ]
        metas = [
            (cid, m) for cid, m in metas if isinstance(m, dict) and m.get("question")
        ]
        if not metas:
            continue
        unit = (
            run_units.get(task.id)
            or metas[0][1].get("unit")
            or str(task.row_type or "traces")
        )
        entries.append((task, unit, metas))
    return entries


def _history_rows(
    page: list[tuple], billed: bool, tallied: dict[str, list[str]] | None = None
) -> list[dict]:
    """History's line for each (task, unit, its questions) on a page.

    ``tallied`` names, by task id, the questions a run's totals are counted
    over when its line shows only some of them; by default, those it shows.
    """
    tids = [str(t.id) for t, _, _ in page]
    found = InstantEvalRun.objects.filter(eval_task_id__in=tids)
    instant_runs = {str(r.eval_task_id): r for r in found.select_related("created_by")}
    counted = {str(t.id): [cid for cid, _ in m] for t, _, m in page}
    counted.update(tallied or {})
    tally_page = [
        (t, instant_runs.get(str(t.id)), counted[str(t.id)]) for t, _, _ in page
    ]
    unsettled = _unsettled_paused_ids(tally_page)
    tally = _history_tally(tally_page, unsettled=unsettled)
    out = []
    for task, unit, metas in page:
        tid = str(task.id)
        seen, settled, last_update, counts, stored, sessions = tally.get(
            tid, (0, 0, None, {}, 0, None)
        )
        run = instant_runs.get(tid)
        # Rows the task named (or its run picked) but hasn't logged yet are
        # pending too; a task that ran on filters only knows what it logged.
        named = len(_task_ids(task, unit)) or stored or seen
        if run is not None and not stored and task.status in ("pending", "running"):
            named = run.rows_requested
        pending = max(0, max(named, seen) - settled)
        if run is not None and run.cancelled_at:
            pending = 0
        out.append(
            {
                "task_id": tid,
                "name": task.name or "",
                "created_at": _iso(task.created_at),
                "status": _history_status(
                    task, run, pending, in_flight=tid in unsettled
                ),
                "run_type": str(task.run_type),
                "unit": unit,
                "reads": metas[0][1].get("reads"),
                "rows": stored or _task_rows(task),
                "config_ids": [cid for cid, _ in metas],
                "questions": [m["question"] for _, m in metas],
                "counts": counts,
                "answered": settled,
                "pending": pending,
                "finished_at": _iso(last_update) if not pending else None,
                "last_activity_at": _latest(last_update, task.updated_at),
                "created_by": (
                    (run.created_by.name or run.created_by.email)
                    if run is not None and run.created_by
                    else None
                ),
                "credits_estimate": (
                    run.credits_estimate if run is not None and billed else None
                ),
                "population": run.population if run is not None else None,
                "is_sample": bool(
                    run is not None and run.rows_requested < run.population
                ),
                "date_preset": run.date_preset if run is not None else None,
                "label": run.label if run is not None else None,
                "window": (
                    {"from": _iso(run.date_from), "to": _iso(run.date_to)}
                    if run is not None and run.date_from
                    else None
                ),
                "sessions": sessions,
            }
        )
    return out


# ─── Recent questions across projects (the Insights hub) ────────────────────
RECENT_PER_PROJECT_MAX = 5
RECENT_PROJECTS_MAX = 20
# The runs of a project read first for each question listed. While a project
# repeats its questions twice as many are read, up to as many as History reads.
RECENT_SCAN_FACTOR = 4


class InstantEvalRecentQuerySerializer(serializers.Serializer):
    # The latest questions listed for each project, one run each.
    per_project = serializers.IntegerField(
        min_value=1, max_value=RECENT_PER_PROJECT_MAX, required=False, default=2
    )
    # The most projects listed, those with the newest runs first.
    projects = serializers.IntegerField(
        min_value=1,
        max_value=RECENT_PROJECTS_MAX,
        required=False,
        default=RECENT_PROJECTS_MAX,
    )


class InstantEvalRecentRunSerializer(InstantEvalRunSerializer):
    project_id = serializers.CharField()
    project_name = serializers.CharField(allow_blank=True)
    # How the row's question (its run's first) is answered, and every label
    # it was given, whether or not an answer has used it yet.
    answer_type = serializers.ChoiceField(choices=["yes_no", "category"])
    labels = serializers.ListField(child=serializers.CharField())


class InstantEvalRecentResultSerializer(serializers.Serializer):
    runs = InstantEvalRecentRunSerializer(many=True)


class InstantEvalRecentResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalRecentResultSerializer()


class InstantEvalRecentDenialSerializer(ApiErrorResponseSerializer):
    error = ApiErrorObjectSerializer()  # type: ignore[assignment]
    upgrade_required = serializers.BooleanField()
    upgrade_cta = serializers.DictField(child=JsonValueField(), required=False)


def insights_hub_gated(handler):
    """Answers 404 while the Insights hub is off for the caller's organization.

    Wraps ``validated_request`` from outside, so it runs after authentication
    and the licence check and before the query is validated or a project is
    looked up. A caller with no organization is refused at sign-in (403)
    before the switch is asked.
    """

    @wraps(handler)
    def gated(self, request, *args, **kwargs):
        if not insights_hub_gate.insights_hub_enabled(request):
            return self._gm.not_found("Not found")
        return handler(self, request, *args, **kwargs)

    return gated


def _answer_shape(meta: dict) -> tuple[str, list[str]]:
    """How a question is answered and the labels it was given, as its run
    page reads them (``instant_eval_run._question``)."""
    answer_type = meta.get("answer_type") or "yes_no"
    labels = meta.get("labels")
    if not isinstance(labels, list) or not labels:
        labels = ["Yes", "No"] if answer_type == "yes_no" else []
    return (
        "category" if answer_type == "category" else "yes_no",
        [str(label) for label in labels],
    )


def _recent_tasks(project_ids: list):
    """History's runs of these projects: a "Keep answering" task is not a run."""
    return EvalTask.objects.filter(
        project_id__in=project_ids,
        deleted=False,
        name__startswith=INSTANT_TASK_PREFIX,
    ).exclude(run_type=RunType.CONTINUOUS)


def _shown_questions(metas: list) -> list:
    """Those of a run's questions (History's) that Recent shows: the ones
    written as text. A question saved as anything else is passed over."""
    return [
        (cid, m)
        for cid, m in metas
        if isinstance(m["question"], str) and m["question"].strip()
    ]


def _question_key(meta: dict) -> str:
    """What makes two saved questions one, as the Ask page decides when it
    reuses a saved question: the wording, the answers and what they mean,
    what it reads and the unit it asks about."""
    answer_type, labels = _answer_shape(meta)
    definitions = meta.get("definitions")
    if not isinstance(definitions, dict):
        definitions = {}
    return json.dumps(
        [
            meta["question"],
            answer_type,
            labels,
            {str(label): text for label, text in definitions.items() if text},
            meta.get("reads"),
            meta.get("unit") or "traces",
        ],
        sort_keys=True,
        default=str,
    )


def _recent_projects(project_ids: list) -> list:
    """Those of these projects with a run that asked a question Recent shows
    (``_shown_questions``), the one with the newest such run first. Reads ids
    only."""
    question = KeyTransform(
        "question", KeyTransform("instant_eval", "customevalconfig__config")
    )
    # mypy's Django plugin does not see the question_type alias the second
    # filter reads, so it reports that keyword on the first line of the chain.
    asked = (
        EvalTask.evals.through.objects.filter(  # type: ignore[misc]
            evaltask_id=OuterRef("pk"), customevalconfig__deleted=False
        )
        .alias(
            question_type=Func(
                question, function="jsonb_typeof", output_field=CharField()
            )
        )
        # Text with something besides spaces in it.
        .filter(
            question_type="string",
            customevalconfig__config__instant_eval__question__regex=r"\S",
        )
    )
    newest = (
        _recent_tasks(project_ids)
        .filter(Exists(asked))
        .values("project_id")
        .annotate(newest=Max("created_at"))
        .order_by("-newest", "-project_id")
    )
    return [row["project_id"] for row in newest]


def _recent_entries(project_ids: list, per_project: int) -> dict:
    """For each of these projects, the latest run of each of its newest
    ``per_project`` questions, newest first, as History lists the run. A run
    counts under the first question Recent shows of it, the one its line
    shows and opens; saved questions with the same wording but other
    answers, inputs or unit are told apart (``_question_key``).

    Reads a few runs of each project, then twice as many again while a
    project has repeated its questions, up to as many as History reads.
    """
    found: dict = {pid: [] for pid in project_ids}
    asked: dict = {pid: set() for pid in project_ids}
    unfilled = set(project_ids)
    low, high = 0, per_project * RECENT_SCAN_FACTOR
    while unfilled and low < HISTORY_SCAN:
        batch = list(
            _recent_tasks(list(unfilled))
            .annotate(
                position=Window(
                    RowNumber(),
                    partition_by=F("project_id"),
                    order_by=[F("created_at").desc(), F("id").desc()],
                )
            )
            .filter(position__gt=low, position__lte=high)
            .order_by("-created_at", "-id")
            .prefetch_related("evals")
        )
        read = Counter(task.project_id for task in batch)
        for task, unit, metas in _history_entries(batch):
            shown = _shown_questions(metas)
            runs = found[task.project_id]
            if not shown or len(runs) >= per_project:
                continue
            key = _question_key(shown[0][1])
            if key in asked[task.project_id]:
                continue
            asked[task.project_id].add(key)
            runs.append((task, unit, metas))
        for pid in list(unfilled):
            if len(found[pid]) >= per_project or read[pid] < high - low:
                unfilled.discard(pid)
        low, high = high, min(high * 2, HISTORY_SCAN)
    return found


class InstantEvalRecentView(InstantEvalLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @insights_hub_gated
    @validated_request(
        query_serializer=InstantEvalRecentQuerySerializer,
        responses={
            **ERROR_RESPONSES,
            200: InstantEvalRecentResponseSerializer,
            402: InstantEvalRecentDenialSerializer,
        },
    )
    def get(self, request):
        """The latest Instant eval questions of each Observe project the caller
        can open, one run each, as History lists them, with their project."""
        params = request.validated_query_data
        # The workspace the caller is in; without one there is nothing to list.
        if getattr(request, "workspace", None) is None:
            return self._gm.success_response({"runs": []})
        # The projects the project picker lists.
        projects = {
            p.id: p
            for p in request_project_queryset(
                request, organization=getattr(request, "organization", None)
            ).filter(trace_type="observe")
        }
        if not projects:
            return self._gm.success_response({"runs": []})
        # Projects in the order of their newest run with a question to show,
        # each with the latest run of each of its newest questions. Runs are
        # read only for the projects listed; one whose runs turn out to list
        # nothing gives way to the next.
        listed: list = []
        candidates = _recent_projects(list(projects))
        while candidates and len(listed) < params["projects"]:
            wanted = params["projects"] - len(listed)
            chunk, candidates = candidates[:wanted], candidates[wanted:]
            found = _recent_entries(chunk, params["per_project"])
            listed += [found[pid] for pid in chunk if found[pid]]
        page = [entry for entries in listed for entry in entries]
        # A line shows the questions written as text, but its totals are
        # counted over every question History counts the run by, so both
        # show (and keep) the same totals for it.
        shown = [(task, unit, _shown_questions(metas)) for task, unit, metas in page]
        rows = _history_rows(
            shown,
            _billed(),
            tallied={str(task.id): [cid for cid, _ in m] for task, _, m in page},
        )
        for (task, _, metas), row in zip(shown, rows, strict=True):
            row["project_id"] = str(task.project_id)
            row["project_name"] = projects[task.project_id].name or ""
            row["answer_type"], row["labels"] = _answer_shape(metas[0][1])
        return self._gm.success_response({"runs": rows})
