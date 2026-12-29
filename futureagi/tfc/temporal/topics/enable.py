"""Turning Topics on for a project, sorting a new grouping, and previewing a
grouping's groups (CONTRACT §2.3).

``TopicEnableWorkflow`` (id ``topics-enable-{project_id}``, queue
``tasks_s``), started by POST setup/enable/:

1. ``topics_enable_discover`` finds the first topics of every lens that has
   none yet on a sample of 500 units (the setup preview's units when it is
   given), and writes them: a taxonomy version 1 per lens, the topics and
   their subtopics, a centroid per topic (the mean of its members' vectors),
   and a fact plus assignments for every sampled unit.
2. The last 30 days are sorted: this week first, then days 8-30. Each page of
   up to 1,000 unit ids (``topics_enable_backfill_ids``) is read 50 at a time
   through topics-2's ``topics_drain_batch``, one batch at a time to enforce
   the project credit cap. The progress is recorded after the first topics
   and after each batch (``topics_enable_progress``), so the page follows the
   sort, and a sort turned off meanwhile stops within a batch. The first sort
   reads at most 20,000 units (CONTRACT C1); a project whose AI credits run
   out stops there, paused.
3. ``topics_enable_finish`` turns the project live. A failure turns Topics
   back off (``topics_enable_fail``); the topics already written are kept,
   and a retry skips the lenses that have them.

``TopicLensBackfillWorkflow`` (id ``topics-lens-{project_id}-{lens}``) runs
the same steps for one new lens of a live project; its progress lives under
``backfill_progress["lenses"][lens]``.

``TopicLensGroupsPreviewWorkflow`` (id ``topics-lens-preview-{preview_id}``)
finds the groups a new grouping would make on a sample and keeps them as a
setup preview of kind ``lens`` (``tracer.services.topics.setup_preview``).
Nothing is billed for it, as for the setup preview.

Activities re-check the Topics licence and switch. A model the organization
may not use does not stop turning Topics on: units are then read in basic
mode (CONTRACT C3). The workflows import only Temporal and this module's
plain values, so they stay sandbox-safe; everything else is imported inside
the activity functions.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import ModuleType

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    import structlog

    from tfc.temporal.topics.types import TopicSetupFailInput

logger = structlog.get_logger(__name__)

QUEUE = "tasks_s"
MAP_ONLY_LENS = "did"
PREVIEW_LENS = "preview"
BUILTIN_LENS_IDS = ("want", "short", "feel")
OTHER = "Other"
LICENSE_CODE = "license"
FAILED_CODE = "failed"
MODEL_CODE = "model_unavailable"
# Why a start failed, kept as the config's paused_reason (16 characters at
# most) once Topics is off: the models refused this install, or anything
# else.
NO_MODEL = "no_model"
TURN_ON_FAILED = "start_failed"
ENABLE_ERROR = "TopicsEnableError"
PREVIEW_ERROR = "TopicsPreviewError"
WINDOW_DAYS = 30
# The pages the first sort reads, newest first: this week, then the rest.
WINDOWS = (("recent", 0, 7), ("older", 7, WINDOW_DAYS))
WINDOW_NAMES = tuple(name for name, _, _ in WINDOWS)
PAGE_LIMIT = 1000
BATCH = 50
PARALLEL_BATCHES = 1
# Recording the progress after the first topics and after each batch, not once
# a page, changed the steps a sort schedules. A sort running when this ships
# replays without the marker and keeps its steps to its end (a sort takes hours
# at most); keep the old path until none can be left.
_STEPS_PATCH = "topics-sort-progress-per-batch-v1"
# The most units the first sort reads (CONTRACT C1).
BACKFILL_MAX_UNITS = 20000
SAMPLE_SIZE = 500
DESCRIPTION_CHARS = 2000
QUOTE_CHARS = 200
MAX_QUOTES = 3

DISCOVER_TIMEOUT = timedelta(minutes=60)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
DISCOVER_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=2,
    backoff_coefficient=2.0,
)
# One page of unit ids counts the scope in its window and reads up to
# PAGE_LIMIT ids from ClickHouse. On a big project, or a busy one, that takes
# minutes: a five-minute bound cancelled every attempt and the start failed.
# The bound is sized for the biggest project instead, and the heartbeat (the
# activity beats while it reads) notices a lost worker within two minutes.
# A cancelled page is read again from the same cursor, and the units sorted
# before it are left out (``run_backfill_ids``), so a retry resumes.
PAGE_TIMEOUT = timedelta(minutes=30)
PAGE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=3,
    backoff_coefficient=2.0,
)
DRAIN_TIMEOUT = timedelta(minutes=15)
DRAIN_RETRY = RetryPolicy(maximum_attempts=3)
# Progress and finish are one locked config write each, yet under load they
# wait for a database connection: minutes, not one, with backoff between
# attempts so a busy database gets the time to answer.
STEP_TIMEOUT = timedelta(minutes=5)
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=5,
    backoff_coefficient=2.0,
)
# Recording a failed start is what lets the person try again, so it outlasts
# a busy database (about ten minutes of attempts) rather than giving up after
# three 30-second tries and leaving the project "backfilling" with nothing
# sorting it. Should even that fail, the setup read settles the stalled start
# itself (``tracer.services.topics.enable_state``).
FAIL_TIMEOUT = timedelta(minutes=5)
FAIL_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=12,
    backoff_coefficient=2.0,
)
# The failures whose detail is a code the setup page explains.
SHOWN_ERRORS = {"CapabilityDenied", PREVIEW_ERROR}
PREVIEW_TIMEOUT = timedelta(minutes=60)
PREVIEW_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=2,
    backoff_coefficient=2.0,
)
PREVIEW_RUN_TIMEOUT = timedelta(hours=2, minutes=10)


@dataclass
class TopicLensGroupsPreviewInput:
    preview_id: str
    organization_id: str
    project_id: str
    name: str
    question: str
    mode: str = "auto"
    labels: list = field(default_factory=list)
    sample_size: int = SAMPLE_SIZE
    unit: str = "sessions"


# ─── Gates ───────────────────────────────────────────────────────────────────
def _denied() -> ApplicationError:
    return ApplicationError(
        "Topics isn't available to this organization.",
        LICENSE_CODE,
        type="CapabilityDenied",
        non_retryable=True,
    )


def _failure(code: str, *, retry: bool = False, kind: str = ENABLE_ERROR):
    return ApplicationError(code, code, type=kind, non_retryable=not retry)


def require_topics(organization_id) -> None:
    """Refuse for good when the organization may not use Topics or has it
    switched off; retry an entitlement service that can't answer. A model
    the organization may not use is not a refusal here: units are read in
    basic mode instead (CONTRACT §2.3)."""
    from accounts.models.organization import Organization
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )
    from tracer.services.topics.gate import enabled_for

    try:
        check_ee_feature(EEFeature.TOPICS, org_id=str(organization_id))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE, type="CapabilityUnavailable"
            ) from None
        raise _denied() from None
    organization = Organization.objects.filter(id=organization_id).first()
    if organization is None or not enabled_for(organization):
        raise _denied()


def _map_on(organization) -> bool:
    try:
        from tracer.services.topics.map_gate import map_enabled
    except ImportError:
        return False
    try:
        return bool(map_enabled(organization, None))
    except Exception:  # noqa: BLE001 - a flag that can't be read is off
        logger.exception("topics_enable_map_flag_unavailable")
        return False


# ─── Helpers (plain functions, so tests call them directly) ──────────────────
def _now():
    from django.utils import timezone

    return timezone.now()


def _has_field(model, name: str) -> bool:
    from django.core.exceptions import FieldDoesNotExist

    try:
        model._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def lens_id_of(entry) -> str:
    return str(entry.get("id") if isinstance(entry, dict) else entry or "")


def enabled_lenses(lenses) -> list:
    """A config's lenses that are on, as ``summarise`` lens specs: a bare
    built-in id, or an entry whose ``enabled`` is not false. The built-in
    three when none are saved; the map-only lens is never stored."""
    picked: list = []
    seen: set[str] = set()
    for entry in lenses or list(BUILTIN_LENS_IDS):
        lens_id = lens_id_of(entry)
        if not lens_id or lens_id in seen or lens_id == MAP_ONLY_LENS:
            continue
        if isinstance(entry, dict) and entry.get("enabled") is False:
            continue
        seen.add(lens_id)
        picked.append(lens_id if lens_id in BUILTIN_LENS_IDS else dict(entry))
    return picked


def lens_off(lenses, lens_id) -> bool:
    """Whether the stored lens ``lens_id`` is switched off in Topics
    settings: its sort stops there and reads nothing more."""
    return any(
        isinstance(entry, dict)
        and lens_id_of(entry) == str(lens_id)
        and entry.get("enabled") is False
        for entry in lenses or []
    )


def _project(project_id):
    from tracer.models.project import Project

    project = (
        Project.no_workspace_objects.filter(id=project_id, deleted=False)
        .select_related("organization")
        .first()
    )
    if project is None:
        raise _failure("project_missing")
    return project


def _config(project):
    from tracer.models.topics import TopicConfig

    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    if config is None:
        raise _failure("project_missing")
    return config


def _unit(config, project) -> str:
    from tracer.services.topics import setup_preview

    if str(getattr(project, "source", "") or "") == "simulator":
        return setup_preview.TRACES
    unit: str | None = getattr(config, "unit", None)
    if unit in (setup_preview.SESSIONS, setup_preview.TRACES):
        return unit
    return setup_preview.default_unit(project)


def _discover():
    """``ee.agenthub.topics.discover``, refused on builds without it."""
    from tfc.temporal.topics.activities import _discover as frozen_discover

    return frozen_discover()


def _preview_unit_ids(preview_id, project_id, unit=None) -> list[str] | None:
    """The units the setup preview the user saw read, so the first topics
    are found on the same sample; None without one, or for a preview of
    another unit (its ids would not load as this unit)."""
    if not preview_id:
        return None
    from tracer.services.topics import setup_preview

    entry = setup_preview.get(preview_id)
    if not entry or entry.get("project_id") != str(project_id):
        return None
    if unit and entry.get("unit") and entry["unit"] != unit:
        return None
    ids: dict[str, None] = {}
    for topic in entry.get("topics") or []:
        for unit_id in topic.get("session_ids") or []:
            ids.setdefault(str(unit_id), None)
        for sub in topic.get("subtopics") or []:
            for unit_id in sub.get("session_ids") or []:
                ids.setdefault(str(unit_id), None)
    return list(ids) or None


def _read_unit_ids(project, unit: str, window) -> list[str] | None:
    """A new lens's sample: the newest units Topics already read, so their
    facts only gain the lens; None when none are stored."""
    try:
        from tracer.services.topics import store
    except ImportError:
        return None
    facts = store.facts(project, unit=unit, window=window).order_by("-started_at")
    ids = list(facts.values_list("unit_id", flat=True)[:SAMPLE_SIZE])
    return ids or None


def _held_facts(store, project, unit: str, unit_ids, window) -> dict:
    """{unit id: its live fact's id} of the units discovery may read (the
    window's when it draws its own sample), taken before it reads them: a
    unit that has lost that fact by the time the reading is stored was
    removed meanwhile."""
    scope = {"unit_ids": set(unit_ids)} if unit_ids else {"window": window}
    facts = store.facts(project, unit=unit, **scope)
    return dict(facts.values_list("unit_id", "pk"))


def _window(days_from: int = 0, days_to: int = WINDOW_DAYS, end=None):
    end = end or _now()
    return end - timedelta(days=days_to), end - timedelta(days=days_from)


def unit_norm_mean(vectors: list[list[float]]) -> list[float] | None:
    """The unit-normalised mean of ``vectors``; None for none or a zero
    mean."""
    if not vectors:
        return None
    width = len(vectors[0])
    sums = [0.0] * width
    count = 0
    for vector in vectors:
        if len(vector) != width:
            continue
        count += 1
        for i, x in enumerate(vector):
            sums[i] += float(x)
    if not count:
        return None
    mean = [x / count for x in sums]
    norm = math.sqrt(sum(x * x for x in mean))
    if not norm or not math.isfinite(norm):
        return None
    return [x / norm for x in mean]


def _distance(vector, centroid) -> float | None:
    if not vector or not centroid or len(vector) != len(centroid):
        return None
    norm = math.sqrt(sum(float(x) * float(x) for x in vector))
    if not norm:
        return None
    cosine = sum(float(a) * float(b) for a, b in zip(vector, centroid, strict=True))
    return round(1.0 - cosine / norm, 6)


def _parse_time(value):
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _quotes(reading: dict) -> list[dict]:
    quotes = []
    for item in reading.get("evidence") or []:
        quote = str((item or {}).get("quote") or "").strip()
        if not quote:
            continue
        turn = item.get("turn")
        quotes.append(
            {
                "quote": quote[:QUOTE_CHARS],
                "turn": int(turn) if isinstance(turn, int) else 0,
            }
        )
        if len(quotes) >= MAX_QUOTES:
            break
    return quotes


def _signals(reading: dict) -> dict:
    found = reading.get("signals") or {}
    return {
        key: 1 if found.get(key) else 0
        for key in ("reasked", "corrected", "left_mid", "asked_human")
    }


def _fact_metrics(numbers: dict | None, text_metrics: dict | None) -> dict:
    """A fact's numbers: topics-2's for the unit, else the unit text's mapped
    to the same keys (as the drain does). The unit text's own metrics also
    carry one source trace id per trace of the unit: those are never stored
    (a long session's would outgrow the fact's window index row)."""
    if numbers:
        return dict(numbers)
    raw = dict(text_metrics or {})
    duration_s = raw.get("duration_s")
    return {
        "cost_usd": raw.get("cost"),
        "latency_ms": raw.get("latency_ms"),
        "tokens": raw.get("tokens"),
        "error_count": raw.get("errors"),
        "traces": raw.get("traces"),
        "turns": raw.get("turns"),
        "duration_ms": duration_s * 1000
        if isinstance(duration_s, int | float)
        else None,
    }


def _unit_data(project_id, unit: str, unit_ids: list[str], window) -> tuple:
    """(attrs, metrics, evals) per unit, through topics-2's ``unit_data``;
    empty where it is absent or can't be read."""
    try:
        from tracer.services.topics import unit_data
    except ImportError:
        return {}, {}, {}
    if not unit_ids:
        return {}, {}, {}
    from tracer.services.analysis_retention import AnalysisSourceExpired

    read = []
    for name in ("attrs_for_units", "metrics_for_units", "evals_for_units"):
        try:
            read.append(
                getattr(unit_data, name)(str(project_id), unit, unit_ids, window) or {}
            )
        except AnalysisSourceExpired:
            # What was deleted can't be told apart now: the step is tried
            # again, as when the units can't be loaded for the same reason.
            raise
        except Exception:  # noqa: BLE001 - a fact is still written without them
            logger.exception("topics_enable_unit_data_unread", part=name)
            read.append({})
    return tuple(read)


def _charge(organization, project, readings: dict, spend, lenses, progress):
    """Records what the units read with the model owe (never those read in
    basic mode, CONTRACT Q2) on Topics' own credit line. Returns what sends
    it to the usage meter, to call once the transaction is over, or None."""
    read = sum(1 for r in readings.values() if r.get("reading_mode") != "basic")
    if not read:
        return None
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return None
    from ee.agenthub.topics.drain import batch_source_id

    source = batch_source_id(project.pk, "setup", [*readings, *lenses], progress)
    return billing.owe_units(organization, project, read, spend, source)


# ─── Step 1: the first topics ────────────────────────────────────────────────
def _write_lens(project, lens_id: str, topics: list[dict], vectors: dict, embed_model):
    """Version 1 of one lens: its topics, subtopics and centroids. Returns
    {unit id: (topic id, subtopic id, centroid)} for the units it sorted."""
    from tracer.models.topics import (
        Topic,
        TopicCentroid,
        TopicOrigin,
        TopicStatus,
        TopicTaxonomySource,
        TopicTaxonomyVersion,
    )

    now = _now()
    named = _has_field(Topic, "named_by")
    sorted_into: dict[str, tuple] = {}
    centroids: list[TopicCentroid] = []

    def centroid_of(unit_ids):
        return unit_norm_mean([vectors[u] for u in unit_ids if u in vectors])

    def new_topic(entry, parent=None):
        topic = Topic(
            project=project,
            lens=lens_id,
            parent=parent,
            name=str(entry.get("name") or "")[:255] or OTHER,
            description=str(entry.get("description") or "")[:DESCRIPTION_CHARS],
            status=TopicStatus.ACTIVE,
            origin=TopicOrigin.DISCOVERED,
            created_version=1,
            first_seen_at=now,
        )
        if named:
            topic.named_by = entry.get("named_by") or "model"
        topic.save()
        unit_ids = [str(u) for u in entry.get("session_ids") or []]
        centroid = centroid_of(unit_ids)
        if centroid is not None:
            centroids.append(
                TopicCentroid(
                    project=project,
                    lens=lens_id,
                    taxonomy_version=1,
                    topic=topic,
                    vector=centroid,
                    member_count=len(unit_ids),
                    embed_model=embed_model or "",
                    frozen_at=now,
                )
            )
        return topic, unit_ids, centroid

    count = 0
    for entry in topics:
        if str(entry.get("name") or "") == OTHER:
            # Units a list lens could not label stay in Other (no topic).
            continue
        top, top_ids, top_centroid = new_topic(entry)
        count += 1
        for unit_id in top_ids:
            sorted_into[unit_id] = (str(top.id), None, top_centroid)
        for sub_entry in entry.get("subtopics") or []:
            sub, sub_ids, sub_centroid = new_topic(sub_entry, parent=top)
            count += 1
            for unit_id in sub_ids:
                sorted_into[unit_id] = (str(top.id), str(sub.id), sub_centroid)
    TopicCentroid.objects.bulk_create(centroids)
    TopicTaxonomyVersion.objects.create(
        project=project,
        lens=lens_id,
        version=1,
        source=TopicTaxonomySource.SETUP,
        frozen_at=now,
        centroid_count=len(centroids),
    )
    return sorted_into, count


def _attribute_only(specs) -> bool:
    """Whether every lens spec is a grouping split by an attribute."""
    from ee.agenthub.topics import attribute_lens, summarise

    try:
        return attribute_lens.only(summarise.resolve_lenses(specs))
    except ValueError:
        return False


def _fact_fields(reading: dict, lens_ids: list[str], vectors_by_lens, unit_id):
    lens_readings = {}
    for lens_id in lens_ids:
        answer = (reading.get("lenses") or {}).get(lens_id)
        if answer is not None:
            lens_readings[lens_id] = {
                "answer": str(answer.get("answer") or ""),
                "label": str(answer.get("label") or ""),
            }
    embeddings = {
        lens_id: vectors_by_lens[lens_id][unit_id]
        for lens_id in lens_ids
        if unit_id in (vectors_by_lens.get(lens_id) or {})
    }
    return lens_readings, embeddings


def run_enable_discover(input: dict) -> dict:
    """Step 1, in a database thread. ``lenses`` None: every enabled lens
    (and the map-only lens when the map is on); else just those."""
    from django.db import transaction

    from ee.agenthub.insights.llm import LICENSE, InsightModelError, Spend
    from tracer.models.topics import TopicTaxonomyVersion
    from tracer.services.instant_eval_rows import PopulationUnavailable

    project = _project(input["project_id"])
    from ee.agenthub.topics.drain import _gate_denied
    from tracer.services.topics import store
    from tracer.services.topics.sweep import environment_scope

    organization = project.organization
    if input.get("organization_id") and str(input["organization_id"]) != str(
        project.organization_id
    ):
        raise _denied()
    require_topics(project.organization_id)
    config = _config(project)
    if not config.enabled or config.status not in ("live", "backfilling"):
        return {"topics": 0, "sampled": 0, "stopped": True}
    local = config.basic_only or _gate_denied(project.organization_id)
    requested = input.get("lenses")
    if requested:
        stored = {lens_id_of(entry): entry for entry in config.lenses or []}
        specs = [
            stored.get(lens_id, lens_id) if lens_id not in BUILTIN_LENS_IDS else lens_id
            for lens_id in requested
            if not lens_off(config.lenses, lens_id)
        ]
    else:
        specs = enabled_lenses(config.lenses)
        if _map_on(organization):
            specs.append(MAP_ONLY_LENS)
    pending = [
        spec
        for spec in specs
        if not TopicTaxonomyVersion.all_objects.filter(
            project=project, lens=lens_id_of(spec)
        ).exists()
    ]
    if not pending:
        return {"topics": 0, "sampled": 0}
    # A new grouping split by an attribute sorts by stored values: nothing
    # is read with a model, charged, or held back for credits.
    by_attribute = bool(requested) and _attribute_only(pending)
    local = local or by_attribute
    unit = _unit(config, project)
    window = _window()
    unit_ids = (
        _read_unit_ids(project, unit, window)
        if requested
        else _preview_unit_ids(input.get("preview_id"), project.id, unit)
    )
    if input.get("initial_ids"):
        unit_ids = input["initial_ids"][:SAMPLE_SIZE]
    if not local and _cap_reached(
        organization, project, n_units=len(unit_ids) if unit_ids else SAMPLE_SIZE
    ):
        from ee.agenthub.topics import billing

        billing.pause_for_credits(config)
        return {"topics": 0, "sampled": 0, "paused": True}
    held = _held_facts(store, project, unit, unit_ids, window)
    discover = _discover()
    spend = Spend()
    try:
        found = discover.discover(
            str(project.id),
            lenses=pending,
            scope_filters=[
                *(config.scope_filters or []),
                *environment_scope(config.environment),
            ],
            window=window,
            agent_description=config.agent_description,
            redact_pii=bool(config.redact_pii),
            naming_language=config.naming_language or "",
            sample_size=SAMPLE_SIZE,
            spend=spend,
            keep=True,
            unit=unit,
            unit_ids=unit_ids,
            reading_model=getattr(config, "reading_model", None) or "fast",
            basic_only=local,
            pinned=config.embed_model or None,
        )
    except discover.EmbeddingsUnavailable:
        raise _failure("embeddings_unavailable") from None
    except PopulationUnavailable:
        raise _failure("scope_unavailable") from None
    except InsightModelError as exc:
        if exc.code == LICENSE:
            raise _denied() from None
        raise _failure(MODEL_CODE, retry=True) from None
    readings = found.get("readings") or {}
    if not readings:
        # Opting in before the first conversation is valid. The next
        # non-empty sweep will perform discovery on its bounded sample.
        return {"topics": 0, "sampled": 0, "empty": True}
    vectors = found.get("vectors") or {}
    embed_model = found.get("embed_model") or ""
    lens_ids = [lens_id_of(spec) for spec in pending]
    source_data = (
        ({}, {}, {})
        if requested
        else _unit_data(project.id, unit, list(readings), window)
    )
    send_charge = None
    with transaction.atomic():
        config = store.lock_for_write(project, config)
        sorted_by_lens: dict[str, dict] = {}
        written = 0
        for lens_id in lens_ids:
            if TopicTaxonomyVersion.all_objects.filter(
                project=project, lens=lens_id
            ).exists():
                continue
            lens_topics = [
                t for t in found.get("topics") or [] if t.get("lens") == lens_id
            ]
            sorted_into, count = _write_lens(
                project, lens_id, lens_topics, vectors.get(lens_id) or {}, embed_model
            )
            sorted_by_lens[lens_id] = sorted_into
            written += count
        if embed_model and _has_field(type(config), "embed_model"):
            config.embed_model = embed_model
            config.save(update_fields=["embed_model", "updated_at"])
        if sorted_by_lens:
            _write_facts(
                project,
                unit,
                readings,
                vectors,
                list(sorted_by_lens),
                sorted_by_lens,
                window,
                embed_model,
                merge_only=bool(requested),
                source_data=source_data,
                held=held,
                chosen=found.get("chosen"),
            )
            if not local:
                send_charge = _charge(
                    organization,
                    project,
                    readings,
                    spend,
                    lens_ids,
                    config.backfill_progress,
                )
            # How the project reads is its own: a grouping split by an
            # attribute was read locally only because it needs no model.
            # A few units a failing model left to basic mode don't decide it.
            if readings and not by_attribute:
                basic = sum(r.get("reading_mode") == "basic" for r in readings.values())
                config.reading_mode = "basic" if 2 * basic >= len(readings) else "model"
                config.save(update_fields=["reading_mode", "updated_at"])
    # The usage meter is on the network: never while the project is locked.
    if send_charge is not None:
        send_charge()
    if input.get("initial_ids"):
        from tracer.services.topics import unread

        # The sweep moves past the units it handed over: the ones not read
        # are noted, to be tried again.
        through = {store.canonical_unit_id(unit_id) for unit_id in readings}
        asked = [store.canonical_unit_id(unit_id) for unit_id in unit_ids or []]
        failed = [unit_id for unit_id in asked if unit_id not in through]
        unread.settle(config, failed=failed, through=through, now=_now())
        _launch_layouts(project, config, None)
    logger.info(
        "topics_enable_discovered",
        project_id=str(project.id),
        lenses=lens_ids,
        sampled=found.get("sampled"),
        topics=written,
        cost_usd=round(spend.cost_usd, 6),
    )
    # The sort counts these as done, so only the units that were read: the
    # others come back with its pages. A sweep handed its first units over
    # (``initial_ids``) and goes on after all of them.
    drawn = int(found.get("sampled") or 0)
    return {
        "topics": written,
        "sampled": drawn if input.get("initial_ids") else len(readings),
    }


def _write_facts(
    project,
    unit: str,
    readings: dict,
    vectors: dict,
    lens_ids: list[str],
    sorted_by_lens: dict,
    window,
    embed_model: str,
    *,
    merge_only: bool,
    source_data: tuple,
    held: dict | None = None,
    chosen: dict | None = None,
) -> int:
    """A fact per read unit and its assignment per lens. On a new lens of a
    live project (``merge_only``) only that lens's reading and vector are
    merged into the stored fact. A unit that has lost the fact ``held`` names
    (``_held_facts``) is left out, so what was removed does not come back.
    None, like an empty ``held``, says that no unit had a fact before it was
    read: none can have lost one, and every reading is stored. Where a model
    put an answer (``chosen``: {lens: the unit ids it sorted}), the next unit
    that gives it goes too."""
    try:
        from ee.agenthub.insights.facets import says_nothing
        from ee.agenthub.topics.choose import statement
        from tracer.services.topics import same, store
    except ImportError:
        raise _failure("store_unavailable", retry=True) from None
    if not readings or not lens_ids:
        return 0
    unit_ids = list(readings)
    existing = {
        fact.unit_id: fact
        for fact in store.facts(project, unit=unit, unit_ids=set(unit_ids))
    }
    attrs, metrics, evals = source_data
    held = held or {}
    now = _now()
    written = 0
    for unit_id, reading in readings.items():
        before = existing.get(unit_id)
        if merge_only and before is None:
            # A unit the sweep has not read yet gets its whole fact (every
            # lens) from the sweep, never a fact of one lens from here.
            continue
        lens_readings, embeddings = _fact_fields(reading, lens_ids, vectors, unit_id)
        if before is not None:
            lens_readings = {**(before.lens_readings or {}), **lens_readings}
            embeddings = {**(before.embeddings or {}), **embeddings}
        # The same conversation, met again later, takes this reading.
        mark = "" if merge_only else str(reading.get("mark") or "")
        if merge_only:
            fields = {"lens_readings": lens_readings, "embeddings": embeddings}
        else:
            if mark:
                lens_readings[same.MARK] = mark
            started = _parse_time(reading.get("started_at")) or now
            unit_metrics = _fact_metrics(metrics.get(unit_id), reading.get("metrics"))
            duration = unit_metrics.get("duration_ms")
            last_seen = (
                started + timedelta(milliseconds=float(duration))
                if isinstance(duration, int | float)
                else started
            )
            fields = {
                "user_id": str(reading.get("user_id") or "")[:255],
                "started_at": started,
                "last_seen_at": last_seen,
                "summary": str(reading.get("summary") or "")[:400],
                "lens_readings": lens_readings,
                "outcome": str(reading.get("outcome") or "unclear"),
                "sentiment": reading.get("sentiment"),
                "feeling": str(reading.get("feeling") or ""),
                "failure_present": bool(reading.get("failure_present")),
                "failure_mode": ""
                if says_nothing(reading.get("failure_mode"))
                else str(reading["failure_mode"])[:255],
                "signals": _signals(reading),
                "no_tool": bool(reading.get("no_tool")),
                "silent_failure": bool(reading.get("silent_failure")),
                "language": str(reading.get("language") or "")[:16],
                "quotes": _quotes(reading),
                "broke_turn": reading.get("broke_turn")
                if isinstance(reading.get("broke_turn"), int)
                else None,
                "metrics": unit_metrics,
                "attrs": dict(attrs.get(unit_id) or {}),
                "evals": dict(evals.get(unit_id) or {}),
                "embeddings": embeddings,
                "reading_mode": reading.get("reading_mode") or "model",
                "read_at": now,
            }
        if embed_model:
            fields["embed_model"] = embed_model
        fact = store.upsert_fact(
            project,
            unit,
            unit_id,
            replaces=held.get(unit_id),
            ids=same.reading_ids(project, unit, mark),
            **fields,
        )
        if fact is None:
            continue
        written += 1
        for lens_id in lens_ids:
            topic_id, sub_id, centroid = sorted_by_lens.get(lens_id, {}).get(
                unit_id, (None, None, None)
            )
            store.assign(
                project,
                lens_id,
                fact,
                topic_id,
                sub_topic_id=sub_id,
                distance=_distance(embeddings.get(lens_id), centroid),
                assigned_by="centroid",
                taxonomy_version=1,
                ids=same.answer_ids(
                    project, lens_id, statement(lens_readings.get(lens_id))
                )
                if unit_id in ((chosen or {}).get(lens_id) or ())
                else (),
            )
    return written


# ─── Step 2: the 30-day sort ─────────────────────────────────────────────────
def _hash_kept(hash_value, coverage_rate: float) -> bool:
    """Whether a unit falls in the sorted share, by the list's own hash."""
    if coverage_rate >= 1:
        return True
    try:
        return int(hash_value) / 2**64 < coverage_rate
    except (TypeError, ValueError):
        return True


def run_backfill_ids(input: dict) -> dict:
    """One page of unit ids to sort: ``{unit_ids, next_after, total}``.

    Without a lens: the units of the scope in the window (``recent`` = the
    last 7 days, ``older`` = days 8-30, both ending when Topics was turned
    on), in the list's hash order, within the coverage share, minus the
    units already read (``kept`` counts those), up to ``cap - queued``; the
    first page counts the whole sort too (``whole``). With a lens: the facts
    in the window that lack that lens's reading, newest first."""
    from tracer.services import instant_eval_rows as rows
    from tracer.services.topics import session_source
    from tracer.services.topics.setup_preview import _is_date_item, _window_filter

    project = _project(input["project_id"])
    config = _config(project)
    window_name = input.get("window") or WINDOW_NAMES[0]
    days = {name: (start, end) for name, start, end in WINDOWS}[window_name]
    progress = config.backfill_progress or {}
    lens = input.get("lens")
    anchor_progress = (progress.get("lenses") or {}).get(lens) if lens else progress
    end = _parse_time((anchor_progress or {}).get("started_at")) or _now()
    window = _window(days[0], days[1], end=end)
    limit = max(1, min(int(input.get("limit") or PAGE_LIMIT), PAGE_LIMIT))
    unit = _unit(config, project)
    if lens:
        # The whole 30 days are counted with this week's first page, so the
        # progress never reaches 100% on this week and then falls back once
        # days 8-30 are counted.
        counted = (
            _window(0, WINDOW_DAYS, end=end) if window_name == WINDOW_NAMES[0] else None
        )
        page = _lens_page(
            project, unit, lens, window, input.get("after"), limit, counted
        )
        if lens_off(config.lenses, lens):
            # Switched off meanwhile: no units to sort, and the page keeps
            # its place. The progress step that follows stops the sort; if
            # the grouping is back on by then, this page is read again
            # rather than the rest of the window skipped.
            return {**page, "unit_ids": [], "next_after": int(input.get("after") or 0)}
        return page
    store: ModuleType | None
    try:
        from tracer.services.topics import store as facts_store
    except ImportError:
        store = None
    else:
        store = facts_store
    cap = max(0, int(input.get("cap", BACKFILL_MAX_UNITS)))
    room = max(0, cap - int(input.get("queued") or 0))
    rate = float(config.coverage_rate if config.coverage_rate is not None else 1.0)
    from tracer.services.topics.sweep import environment_scope

    scope = [dict(item) for item in config.scope_filters or [] if item]
    filters = [item for item in scope if not _is_date_item(item)]
    filters.extend(environment_scope(config.environment))
    filters.append(_window_filter(*window))
    population = rows.count_population(str(project.id), unit, filters)
    total = min(round(population.count * rate), cap)
    after = input.get("after")
    whole = None
    if window_name == WINDOW_NAMES[0] and after is None:
        whole = _whole_sort(rows, project, unit, filters[:-1], end, rate)
    if room <= 0 or population.count <= 0:
        return {"unit_ids": [], "next_after": None, "total": total, "whole": whole}
    picked = session_source.pick_rows(
        str(project.id), unit, population.filters, n=limit, after=after
    )
    next_after = picked[-1][1] if len(picked) >= limit else None
    if picked and not _hash_kept(picked[-1][1], rate):
        # Rows come in cityHash64 order, so no later page is in the share.
        next_after = None
    ids = [rid for rid, hashed in picked if _hash_kept(hashed, rate)]
    held = len(ids)
    if store is not None and ids:
        read = set(
            store.facts(project, unit=unit, unit_ids=set(ids)).values_list(
                "unit_id", flat=True
            )
        )
        ids = [rid for rid in ids if rid not in read]
    return {
        "unit_ids": ids[:room],
        "next_after": next_after,
        "total": total,
        "kept": held - len(ids),
        "whole": whole,
    }


def _whole_sort(rows, project, unit: str, scope: list, end, rate: float) -> int | None:
    """How many units the whole first sort holds, both windows together and
    within the coverage share: counted once, with the first page, so the
    progress never reaches 100% on this week and then falls back. None when
    they can't be counted now: the sort goes on and counts each window."""
    from tracer.services.topics.setup_preview import _window_filter

    window = _window_filter(*_window(0, WINDOW_DAYS, end=end))
    try:
        counted = rows.count_population(str(project.id), unit, [*scope, window])
    except rows.PopulationUnavailable:
        return None
    units: int = min(round(counted.count * rate), BACKFILL_MAX_UNITS)
    return units


def _lens_page(
    project, unit: str, lens: str, window, after, limit: int, counted=None
) -> dict:
    """A page of the window's facts that lack the lens's reading. Its
    ``total`` counts those facts over ``counted`` (the whole sort's window)
    on the first page; 0 when ``counted`` is None or on later pages."""
    try:
        from tracer.services.topics import store
    except ImportError:
        return {"unit_ids": [], "next_after": None, "total": 0}
    facts = store.facts(project, unit=unit, window=window)
    offset = max(0, int(after or 0))
    ordered = facts.order_by("-started_at", "unit_id")
    page = list(
        ordered.values_list("unit_id", "lens_readings")[offset : offset + limit]
    )
    ids = [unit_id for unit_id, read in page if lens not in (read or {})]
    total = 0
    if offset == 0 and counted is not None:
        total = (
            store.facts(project, unit=unit, window=counted)
            .exclude(lens_readings__has_key=lens)
            .count()
        )
    next_after = offset + limit if len(page) >= limit else None
    return {"unit_ids": ids, "next_after": next_after, "total": total}


def _cap_reached(organization, project, *, n_units=None) -> bool:
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return False
    if n_units is not None:
        return bool(billing.cap_reached(organization, project, n_units=n_units))
    return bool(billing.cap_reached(organization, project))


def run_progress(input: dict) -> dict:
    """Records how far the sort got; pauses the project when its AI credits
    are used up (CONTRACT Q2). Returns ``{paused, stopped}``; ``stopped``
    when Topics was turned off while the first sort ran."""
    from django.db import transaction

    from tracer.models.topics import TopicConfig, TopicConfigStatus

    project = _project(input["project_id"])
    paused = not _config(project).basic_only and _cap_reached(
        project.organization, project
    )
    lens = input.get("lens")
    done = int(input.get("done") or 0)
    total = input.get("total")
    with transaction.atomic():
        config = (
            TopicConfig.no_workspace_objects.select_for_update()
            .filter(project=project)
            .first()
        )
        if config is None:
            return {"paused": False, "stopped": True}
        if not lens and config.status != TopicConfigStatus.BACKFILLING:
            # Turned off (or paused) meanwhile: the sort stops here.
            return {"paused": False, "stopped": True}
        if lens and lens_off(config.lenses, lens):
            # The grouping was switched off meanwhile: its sort stops here.
            # Switching it back on starts it again where it stopped.
            return {"paused": False, "stopped": True}
        progress = dict(config.backfill_progress or {})
        if lens:
            lenses = dict(progress.get("lenses") or {})
            entry = dict(lenses.get(lens) or {})
            entry["done"] = done
            if total is not None:
                entry["total"] = max(int(total), done)
            lenses[lens] = entry
            progress["lenses"] = lenses
        else:
            from tracer.services.topics import unread

            # A unit whose reading failed is still to be read, not done.
            done = max(0, done - len(unread.noted(progress)))
            progress["done"] = done
            if total is not None:
                # What the setup preview expected stands until the sort has
                # counted all it holds (``whole``).
                known = 0 if input.get("whole") else progress.get("total")
                progress["total"] = max(int(total), done, int(known or 0))
        config.backfill_progress = progress
        fields = ["backfill_progress", "updated_at"]
        if paused:
            config.status = TopicConfigStatus.PAUSED_CREDITS
            fields.append("status")
            if _has_field(TopicConfig, "paused_reason"):
                config.paused_reason = "credits"
                fields.append("paused_reason")
        config.save(update_fields=fields)
    return {"paused": paused}


def run_finish(input: dict) -> dict:
    """Turns the project live (a paused one stays paused), or marks a new
    lens sorted."""
    from django.db import transaction

    from tracer.models.topics import TopicConfig, TopicConfigStatus

    project = _project(input["project_id"])
    lens = input.get("lens")
    now = _now()
    with transaction.atomic():
        config = (
            TopicConfig.no_workspace_objects.select_for_update()
            .filter(project=project)
            .first()
        )
        if config is None:
            return {"status": "off"}
        progress = dict(config.backfill_progress or {})
        fields = ["backfill_progress", "updated_at"]
        if lens:
            lenses = dict(progress.get("lenses") or {})
            entry = dict(lenses.get(lens) or {})
            entry["finished_at"] = now.isoformat()
            lenses[lens] = entry
            progress["lenses"] = lenses
        else:
            progress["finished_at"] = now.isoformat()
            # Only a sort still running goes live: one turned off or paused
            # meanwhile stays as it is.
            if config.status == TopicConfigStatus.BACKFILLING:
                config.status = TopicConfigStatus.LIVE
                config.enabled = True
                fields += ["status", "enabled"]
            if _has_field(TopicConfig, "enabled_at") and not getattr(
                config, "enabled_at", None
            ):
                config.enabled_at = now
                fields.append("enabled_at")
        config.backfill_progress = progress
        config.save(update_fields=fields)
    _launch_layouts(project, config, lens)
    return {"status": config.status}


def _launch_layouts(project, config, lens):
    if config.status == "live" and _map_on(project.organization):
        from tfc.temporal.topics.starters import start_layout

        for name in (
            [lens]
            if lens
            else [lens_id_of(spec) for spec in enabled_lenses(config.lenses)]
            + [MAP_ONLY_LENS]
        ):
            if name not in (*BUILTIN_LENS_IDS, MAP_ONLY_LENS):
                continue
            try:
                start_layout(str(project.id), str(project.organization_id), name)
            except Exception:
                logger.exception(
                    "topics_initial_layout_pending",
                    project_id=str(project.id),
                    lens=name,
                )


def run_fail(input: dict) -> dict:
    """Turns Topics back off after a failed start (the topics already
    written are kept, so a retry skips their lenses), or marks a new lens
    failed; the lens stays."""
    from django.db import transaction

    from tracer.models.topics import TopicConfig, TopicConfigStatus

    project_id = input["project_id"]
    lens = input.get("lens")
    with transaction.atomic():
        config = (
            TopicConfig.no_workspace_objects.select_for_update()
            .filter(project_id=project_id)
            .first()
        )
        if config is None:
            return {"status": "off"}
        if lens:
            progress = dict(config.backfill_progress or {})
            lenses = dict(progress.get("lenses") or {})
            entry = dict(lenses.get(lens) or {})
            entry.update(failed=True, finished_at=_now().isoformat())
            lenses[lens] = entry
            progress["lenses"] = lenses
            config.backfill_progress = progress
            config.save(update_fields=["backfill_progress", "updated_at"])
        else:
            config.status = TopicConfigStatus.OFF
            config.enabled = False
            config.backfill_progress = config.new_progress()
            fields = ["status", "enabled", "backfill_progress", "updated_at"]
            # Why, for the setup page (a new start clears it).
            if hasattr(config, "paused_reason"):
                reason = str(input.get("reason") or "")
                config.paused_reason = reason if reason == NO_MODEL else TURN_ON_FAILED
                fields.append("paused_reason")
            config.save(update_fields=fields)
    return {"status": config.status}


# ─── The grouping preview ────────────────────────────────────────────────────
def run_lens_groups_preview(input: TopicLensGroupsPreviewInput) -> dict:
    """Finds the groups a new grouping makes on a sample and keeps them as a
    setup preview of kind ``lens``. A preview that already ended or expired
    is not read again."""
    from ee.agenthub.insights.llm import (
        InsightModelError,
        InsightModelSetupError,
        Spend,
    )
    from tfc.temporal.topics.activities import require_license
    from tracer.models.topics import TopicConfig
    from tracer.services.instant_eval_rows import PopulationUnavailable
    from tracer.services.topics import setup_preview

    entry = setup_preview.get(input.preview_id)
    if entry is None or entry["status"] != setup_preview.RUNNING:
        return {"topics": 0}
    require_license(input.organization_id)
    from tracer.models.project import Project

    project = Project.no_workspace_objects.filter(
        id=input.project_id, organization_id=input.organization_id
    ).first()
    if project is None:
        raise _failure("project_missing", kind=PREVIEW_ERROR)
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    discover = _discover()
    lens = {
        "id": PREVIEW_LENS,
        "name": input.name,
        "question": input.question,
        "mode": input.mode,
        "labels": list(input.labels or []),
    }
    spend = Spend()
    try:
        found = discover.discover(
            str(project.id),
            lenses=[lens],
            scope_filters=list(config.scope_filters or []) if config else [],
            window=_window(),
            agent_description=config.agent_description if config else "",
            redact_pii=bool(config and config.redact_pii),
            naming_language=config.naming_language if config else "",
            sample_size=input.sample_size,
            spend=spend,
            unit=input.unit,
            basic_only=config is None or config.basic_only,
        )
    except discover.EmbeddingsUnavailable:
        raise _failure("embeddings_unavailable", kind=PREVIEW_ERROR) from None
    except PopulationUnavailable:
        raise _failure("scope_unavailable", kind=PREVIEW_ERROR) from None
    except InsightModelError as exc:
        # The models refuse this install (a license, a rejected key): only
        # an administrator can change that, so no retry.
        if isinstance(exc, InsightModelSetupError) or exc.code:
            raise _failure(NO_MODEL, kind=PREVIEW_ERROR) from None
        raise _failure("model_unavailable", kind=PREVIEW_ERROR) from None
    setup_preview.finish(
        input.preview_id, found, sessions_per_month=found.get("population")
    )
    if (
        not (config and config.basic_only)
        and found.get("sampled")
        and spend.cost_usd > 0
    ):
        from ee.agenthub.topics import billing

        billing.charge_units(
            project.organization,
            project,
            int(found["sampled"]),
            spend,
            f"lens-preview:{input.preview_id}",
        )
    logger.info(
        "topics_lens_groups_previewed",
        preview_id=input.preview_id,
        project_id=str(project.id),
        sampled=found.get("sampled"),
        topics=len(found.get("topics") or []),
        cost_usd=round(spend.cost_usd, 6),
    )
    return {"topics": len(found.get("topics") or [])}


def start_lens_groups_preview(input: TopicLensGroupsPreviewInput) -> str:
    """Starts the grouping preview; returns its workflow id."""
    from tfc.temporal.common.client import start_workflow_sync

    workflow_id = f"topics-lens-preview-{input.preview_id}"
    start_workflow_sync(
        TopicLensGroupsPreviewWorkflow,
        input,
        workflow_id=workflow_id,
        task_queue=QUEUE,
        cancel_existing=False,
        execution_timeout=PREVIEW_RUN_TIMEOUT,
    )
    return workflow_id


# ─── Activities ──────────────────────────────────────────────────────────────
async def _in_thread(fn, *args) -> dict:
    from tfc.temporal.topics.activities import _in_thread as frozen_in_thread

    # Every run_* function this module hands over returns a dict.
    result: dict = await frozen_in_thread(fn, *args)
    return result


def _model_setup_failed(exc: BaseException) -> bool:
    """Whether ``exc`` (or what it was raised from) is the models refusing
    this install outright (Future AGI's managed service with no Enterprise
    license, a gateway that rejects the key): no retry can help, and the
    person is told to turn Topics on with Basic reading."""
    try:
        from ee.agenthub.insights import llm
    except ImportError:
        return False
    seen = 0
    current: BaseException | None = exc
    while current is not None and seen < 5:
        if isinstance(current, llm.InsightModelSetupError):
            return True
        if llm.setup_error(current, llm.model_for(llm.FAST)) is not None:
            return True
        current = current.__cause__ or current.__context__
        seen += 1
    return False


def fail_reason(exc: BaseException) -> str:
    """Why a start failed, kept on the config when Topics is turned back off
    (``paused_reason``) so the setup page can say so: the models refused
    this install, or anything else."""
    cause = getattr(exc, "cause", None)
    details = getattr(cause, "details", None) or ()
    if details and str(details[0]) == MODEL_CODE:
        return NO_MODEL
    return TURN_ON_FAILED


async def _guarded(name: str, fn, *args, kind: str = ENABLE_ERROR) -> dict:
    try:
        return await _in_thread(fn, *args)
    except ApplicationError:
        raise
    except Exception as exc:
        logger.exception("topics_enable_activity_failed", activity=name)
        if _model_setup_failed(exc):
            # A preview says so in its own words ("no_model"); a start keeps
            # it as the config's paused reason (``fail_reason``).
            code = NO_MODEL if kind == PREVIEW_ERROR else MODEL_CODE
            raise _failure(code, kind=kind) from exc
        raise _failure(FAILED_CODE, retry=True, kind=kind) from exc


@activity.defn
async def topics_enable_discover(input: dict) -> dict:
    return await _guarded("topics_enable_discover", run_enable_discover, input)


@activity.defn
async def topics_enable_backfill_ids(input: dict) -> dict:
    return await _guarded("topics_enable_backfill_ids", run_backfill_ids, input)


@activity.defn
async def topics_enable_progress(input: dict) -> dict:
    return await _guarded("topics_enable_progress", run_progress, input)


@activity.defn
async def topics_enable_finish(input: dict) -> dict:
    return await _guarded("topics_enable_finish", run_finish, input)


@activity.defn
async def topics_enable_fail(input: dict) -> dict:
    # Recording the failure needs no licence: it is how a refused start ends.
    return await _in_thread(run_fail, input)


@activity.defn
async def topics_lens_groups_preview(input: TopicLensGroupsPreviewInput) -> dict:
    return await _guarded(
        "topics_lens_groups_preview",
        run_lens_groups_preview,
        input,
        kind=PREVIEW_ERROR,
    )


# ─── Workflows ───────────────────────────────────────────────────────────────
def _steps_recorded() -> bool:
    """Whether this run records its progress after the first topics and after
    each batch (``_STEPS_PATCH``). A run outside Temporal (a test) does."""
    return not workflow.in_workflow() or workflow.patched(_STEPS_PATCH)


def _ended(progress: dict | None, done: int) -> dict | None:
    """How a sort ends when a progress step says it stops there, else None."""
    if (progress or {}).get("paused"):
        return {"status": "paused_credits", "done": done}
    if (progress or {}).get("stopped"):
        return {"status": "stopped", "done": done}
    return None


async def _drain(
    project_id: str, unit_ids: list[str], lens: str | None, recorded=None
) -> dict | None:
    """Sorts a page's units, BATCH at a time, PARALLEL_BATCHES at once. With
    ``recorded``, each group's progress is recorded by awaiting it with how
    many of the page's units are through; when it says how the sort ends, the
    rest of the page is left and that is returned."""
    chunks = [unit_ids[i : i + BATCH] for i in range(0, len(unit_ids), BATCH)]
    for start in range(0, len(chunks), PARALLEL_BATCHES):
        group = chunks[start : start + PARALLEL_BATCHES]
        await asyncio.gather(
            *[
                workflow.execute_activity(
                    "topics_drain_batch",
                    {
                        "project_id": project_id,
                        "unit_ids": chunk,
                        "reason": "backfill",
                        "lenses": [lens] if lens else None,
                    },
                    start_to_close_timeout=DRAIN_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=DRAIN_RETRY,
                )
                for chunk in group
            ]
        )
        if recorded is not None:
            through = sum(len(chunk) for chunk in chunks[: start + len(group)])
            ended: dict | None = await recorded(through)
            if ended is not None:
                return ended
    return None


async def _sort(input: dict, lens: str | None) -> dict:
    """Steps 1-3 of either workflow."""
    project_id = input["project_id"]
    step = {"project_id": project_id, "lens": lens}
    try:
        found = await workflow.execute_activity(
            "topics_enable_discover",
            {
                "project_id": project_id,
                "organization_id": input.get("organization_id"),
                "preview_id": input.get("preview_id"),
                "lenses": [lens] if lens else None,
            },
            start_to_close_timeout=DISCOVER_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=DISCOVER_RETRY,
        )
        if (found or {}).get("paused"):
            return {"status": "paused_credits", "done": 0}
        if (found or {}).get("stopped"):
            return {"status": "stopped", "done": 0}
        sampled = int((found or {}).get("sampled") or 0) if lens is None else 0
        cap = 0 if (found or {}).get("empty") else max(0, BACKFILL_MAX_UNITS - sampled)
        queued = through = 0
        # The units the pages leave out as read before, the sample's among
        # them: a project turned on again starts from what it kept.
        kept = 0
        totals: dict[str, int] = {}
        # What the whole sort holds, once the first page has counted it.
        whole: int | None = None

        def done_at(units: int) -> int:
            return sampled + through + units + max(0, kept - sampled)

        async def record(units: int = 0) -> dict | None:
            """Records the progress with ``units`` more of the page through;
            how the sort ends when the step says it does."""
            done = done_at(units)
            total = whole
            if total is None and totals:
                total = sampled + min(cap, sum(totals.values()))
            progress = await workflow.execute_activity(
                "topics_enable_progress",
                {**step, "done": done, "total": total, "whole": whole is not None},
                start_to_close_timeout=STEP_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=STEP_RETRY,
            )
            return _ended(progress, done)

        steps = _steps_recorded()
        if steps and sampled:
            # The first topics are stored with the sample's units: the page
            # shows them from here, and what they hold grows by the batch.
            ended = await record()
            if ended is not None:
                return ended
        for window in WINDOW_NAMES:
            after = None
            while queued < cap:
                page = await workflow.execute_activity(
                    "topics_enable_backfill_ids",
                    {
                        "project_id": project_id,
                        "window": window,
                        "after": after,
                        "limit": PAGE_LIMIT,
                        "lens": lens,
                        "queued": queued,
                        "cap": cap,
                    },
                    start_to_close_timeout=PAGE_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=PAGE_RETRY,
                )
                ids = list((page or {}).get("unit_ids") or [])
                totals.setdefault(window, int((page or {}).get("total") or 0))
                if whole is None and (page or {}).get("whole") is not None:
                    whole = int(page["whole"])
                kept += int((page or {}).get("kept") or 0)
                queued += len(ids)
                # Each batch records its own progress; a page with nothing to
                # sort, or a run from before that, records it once.
                ended = await _drain(project_id, ids, lens, record if steps else None)
                through += len(ids)
                if ended is None and not (steps and ids):
                    ended = await record()
                if ended is not None:
                    return ended
                after = (page or {}).get("next_after")
                if after is None:
                    break
        await workflow.execute_activity(
            "topics_enable_finish",
            step,
            start_to_close_timeout=STEP_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        return {"status": "live", "done": done_at(0)}
    except ActivityError as exc:
        await workflow.execute_activity(
            "topics_enable_fail",
            {**step, "reason": fail_reason(exc)},
            start_to_close_timeout=FAIL_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=FAIL_RETRY,
        )
        raise


@workflow.defn(name="TopicEnableWorkflow")
class TopicEnableWorkflow:
    @workflow.run
    async def run(self, input: dict) -> dict:
        return await _sort(input, None)


@workflow.defn(name="TopicLensBackfillWorkflow")
class TopicLensBackfillWorkflow:
    @workflow.run
    async def run(self, input: dict) -> dict:
        return await _sort(input, str(input["lens"]))


@workflow.defn(name="TopicLensGroupsPreviewWorkflow")
class TopicLensGroupsPreviewWorkflow:
    @workflow.run
    async def run(self, input: TopicLensGroupsPreviewInput) -> dict:
        try:
            result: dict = await workflow.execute_activity(
                "topics_lens_groups_preview",
                input,
                start_to_close_timeout=PREVIEW_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=PREVIEW_RETRY,
            )
            return result
        except ActivityError as exc:
            cause = getattr(exc, "cause", None)
            shown = isinstance(cause, ApplicationError) and cause.type in SHOWN_ERRORS
            details = cause.details if shown and cause is not None else ()
            await workflow.execute_activity(
                "topics_setup_preview_fail",
                TopicSetupFailInput(
                    preview_id=input.preview_id,
                    code=str(details[0]) if details else "",
                ),
                start_to_close_timeout=FAIL_TIMEOUT,
            )
            raise
