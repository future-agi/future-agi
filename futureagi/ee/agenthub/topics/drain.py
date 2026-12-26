"""Reading units into Topics: the live drain, the first 30-day sort and a new
grouping's sort all go through ``drain_units`` (CONTRACT §2.2.14).

Per batch of BATCH units: the credit caps are checked first (a project out
of credits is paused, and nothing more is read); the units' text is loaded
and read (``read.read_unit``, in basic mode when the organization may not
use the model or after three failed calls in a row); each lens answer is
embedded; the unit's attributes, evals and numbers are added; the reading is
stored (``store.upsert_fact``) and sorted (``assign.assign_fact``); and the
units read with the model are billed on Topics' own credit line. Basic reads
cost nothing.

With ``lenses`` given (a new grouping on a live project), only those lenses'
answers and vectors are merged into the stored readings; units without a
reading are left to the sweep.

A unit left for a later pass (still going, or not answered) holds the
project's watermark back only to its own last exchange (``waits_from``), and
one that is never answered only for PASSES_TO_BASIC passes.
"""

from __future__ import annotations

import hashlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.core.cache import cache
from django.db import transaction

from ee.agenthub.insights.facets import says_nothing
from ee.agenthub.insights.llm import InsightModelError, Spend
from ee.agenthub.topics import assign, basic, embed, read, summarise
from tracer.utils import pii_scrubber
from tracer.utils.pii_scrubber import PIIScrubError

logger = structlog.get_logger(__name__)

BATCH = 50
WORKERS = 8
FAILURES_TO_BASIC = 3
# A unit that fails on this many passes, within the time below, is read basic.
# Passes come every 90 s and one in FAILED_PASS_GAP_S counts, so a model that
# is down for some minutes costs no unit its reading.
PASSES_TO_BASIC = 3
FAILED_PASSES_S = 24 * 3600
FAILED_PASS_GAP_S = 600
MAP_ONLY_LENS = "did"
BUILTIN_LENS_IDS = ("want", "short", "feel")
LIVE, BACKFILL, RESORT = "live", "backfill", "resort"
REASONS = (LIVE, BACKFILL, RESORT)
SESSIONS, TRACES = "sessions", "traces"
SUMMARY_CHARS = 400
QUOTE_CHARS = 200
MAX_QUOTES = 3
VECTOR_DECIMALS = 4
# The window unit numbers and attributes are read over.
DATA_WINDOW = timedelta(days=31)
_TURN = re.compile(r"\[Turn (\d+)\]")


def _now() -> datetime:
    from django.utils import timezone

    return timezone.now()


def lens_id_of(entry) -> str:
    return str(entry.get("id") if isinstance(entry, dict) else entry or "")


def enabled_lenses(stored) -> list:
    """A config's lenses that are on, as ``summarise`` specs: a bare id or
    an entry whose ``enabled`` is not false; the built-in three when none
    are saved. The map-only lens is never stored."""
    picked, seen = [], set()
    for entry in stored or list(BUILTIN_LENS_IDS):
        lens_id = lens_id_of(entry)
        if not lens_id or lens_id in seen or lens_id == MAP_ONLY_LENS:
            continue
        if isinstance(entry, dict) and entry.get("enabled") is False:
            continue
        seen.add(lens_id)
        picked.append(lens_id if lens_id in BUILTIN_LENS_IDS else dict(entry))
    return picked


def lens_specs(stored, lens_ids) -> list:
    """The stored spec of each named lens (a bare id for a built-in or the
    map-only lens); unknown ids are left out."""
    by_id = {lens_id_of(entry): entry for entry in stored or []}
    specs: list[str | dict] = []
    for lens_id in lens_ids or []:
        lens_id = str(lens_id)
        if lens_id in BUILTIN_LENS_IDS or lens_id == MAP_ONLY_LENS:
            specs.append(lens_id)
        elif isinstance(by_id.get(lens_id), dict):
            specs.append(dict(by_id[lens_id]))
    return specs


def _map_on(organization) -> bool:
    try:
        from tracer.services.topics.map_gate import map_enabled
    except ImportError:
        return False
    try:
        return bool(map_enabled(organization, None))
    except Exception:  # noqa: BLE001 - a flag that can't be read is off
        logger.warning("topics_drain_map_flag_unavailable")
        return False


def _gate_denied(organization_id) -> bool:
    try:
        from tfc.ee_gates import insights_turing_denied

        return bool(insights_turing_denied(organization_id))
    except Exception:  # noqa: BLE001 - stay local if the gate is unavailable
        logger.warning("topics_drain_model_gate_unavailable")
        return True


def _billing():
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return None
    return billing


def _load_units(project_id: str, unit: str, unit_ids: list[str], redact_pii: bool):
    from ee.agenthub.insights import units

    load = units.load_traces if unit == TRACES else units.load_sessions
    return load(str(project_id), list(unit_ids), clear_cuts=bool(redact_pii))


def _parse_time(value) -> datetime | None:
    """The time with its zone; one without a zone is UTC, as ClickHouse
    gives it."""
    from tracer.services.analysis_retention import source_time

    parsed: datetime | None = source_time(value)
    return parsed


def batch_source_id(project_id, reason: str, unit_ids) -> str:
    """A billing id unique to the batch and the same on its retry."""
    digest = hashlib.sha1(
        "\n".join(sorted(str(u) for u in unit_ids)).encode(), usedforsecurity=False
    ).hexdigest()[:20]
    return f"topics:{project_id}:{reason}:{digest}"


class _Reader:
    """Reads a batch's units in a pool; after FAILURES_TO_BASIC failed model
    calls in a row, the rest are read in basic mode."""

    def __init__(self, lenses, config, spend, *, basic_only: bool):
        self.lenses = lenses
        self.config = config
        self.spend = spend
        self.basic_only = basic_only
        self.failures = 0
        self.lock = threading.Lock()

    @property
    def switched(self) -> bool:
        return self.basic_only or self.failures >= FAILURES_TO_BASIC

    def one(self, unit_text):
        if self.switched:
            return basic.basic_reading(unit_text.content, self.lenses), read.BASIC
        try:
            reading, mode = read.read_unit(
                unit_text,
                self.lenses,
                agent_description=str(
                    getattr(self.config, "agent_description", "") or ""
                ),
                redact_pii=bool(self.config.redact_pii),
                reading_model=getattr(self.config, "reading_model", None) or "fast",
                spend=self.spend,
            )
        except InsightModelError:
            with self.lock:
                self.failures += 1
            return None, None
        except Exception:  # noqa: BLE001 - one unit's failure never stops the batch
            logger.exception("topics_drain_read_failed")
            return None, None
        with self.lock:
            self.failures = 0
        return reading, mode


def _answer_text(answer: dict | None) -> str:
    label = str((answer or {}).get("label") or "").strip()
    text = str((answer or {}).get("answer") or "").strip()
    return f"{label}. {text}" if label and text else (label or text)


def _embed_all(
    readings: dict, lenses: list[dict], pinned: str | None, *, local_only=False
):
    """``({unit id: {lens id: vector}}, embed_model)`` in one embedding call
    for every free-answer lens, so a unit's vectors share one model. A
    pinned model that can't embed falls back to the first path that can."""
    from ee.agenthub.topics.discover import EmbeddingsUnavailable

    keys, texts = [], []
    for unit_id, reading in readings.items():
        for lens in lenses:
            if lens.get("mode") == "list":
                continue
            text = _answer_text((reading.get("lenses") or {}).get(lens["id"]))
            if text:
                keys.append((unit_id, lens["id"]))
                texts.append(text)
    if not texts:
        return {}, ""
    options: dict[str, Any] = {"local_only": True} if local_only else {}
    try:
        vectors, embed_model = embed.embed_texts(texts, model=pinned or None, **options)
    except EmbeddingsUnavailable:
        if not pinned:
            raise
        logger.warning("topics_drain_pinned_embedding_unavailable", embed_model=pinned)
        vectors, embed_model = embed.embed_texts(texts, **options)
    found: dict[str, dict] = {}
    for (unit_id, lens_id), vector in zip(keys, vectors, strict=True):
        found.setdefault(unit_id, {})[lens_id] = [
            round(float(v), VECTOR_DECIMALS) for v in vector
        ]
    return found, embed_model


def _turn_of(content: str, item: dict, quote: str) -> int:
    """The [Turn N] a quote sits in: the reading's own turn when it gives
    one, else the last turn marker before the quote in the unit's text (1
    for a unit without markers, 0 when the quote isn't found)."""
    turn = item.get("turn")
    if isinstance(turn, int) and not isinstance(turn, bool):
        return turn
    at = content.find(quote) if quote else -1
    if at < 0:
        return 0
    found = 1
    for marker in _TURN.finditer(content, 0, at):
        found = int(marker.group(1))
    return found


def _quotes(reading: dict, content: str = "") -> list[dict]:
    quotes = []
    for item in reading.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "").strip()
        if not quote:
            continue
        quotes.append(
            {"quote": quote[:QUOTE_CHARS], "turn": _turn_of(content or "", item, quote)}
        )
        if len(quotes) >= MAX_QUOTES:
            break
    return quotes


def _sentiment(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = int(round(value))
    return number if 1 <= number <= 5 else None


def _metrics(numbers: dict | None, unit_text) -> dict:
    """The stored numbers: from the unit's roots, else from its text."""
    if numbers:
        times = ("started_at", "last_started_at", "last_seen_at")
        return {k: v for k, v in numbers.items() if k not in times}
    raw = dict(getattr(unit_text, "metrics", None) or {})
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


def fact_fields(
    reading: dict,
    mode: str,
    unit_text,
    lenses: list[dict],
    *,
    unit: str,
    numbers: dict | None,
    attrs: dict | None,
    evals: dict | None,
    vectors: dict | None,
    embed_model: str,
    now: datetime,
) -> dict:
    """Everything a fact stores for one full reading."""
    started = (
        _parse_time((numbers or {}).get("started_at"))
        or _parse_time(getattr(unit_text, "time", None))
        or now
    )
    last_seen = _parse_time((numbers or {}).get("last_seen_at")) or started
    failure_mode = str(reading.get("failure_mode") or "")
    failed = bool(reading.get("failure_present"))
    broke_turn = (
        reading.get("broke_turn")
        if isinstance(reading.get("broke_turn"), int)
        else None
    )
    if unit == TRACES:
        # A trace is one exchange: when it broke, it broke there.
        broke_turn = 1 if failed else None
    signals = reading.get("signals") or {}
    return {
        "user_id": str(getattr(unit_text, "user_id", "") or "")[:255],
        "started_at": started,
        "last_seen_at": last_seen,
        "summary": str(reading.get("summary") or "")[:SUMMARY_CHARS],
        "lens_readings": {
            lens["id"]: {
                "answer": str(
                    ((reading.get("lenses") or {}).get(lens["id"]) or {}).get("answer")
                    or ""
                ),
                "label": str(
                    ((reading.get("lenses") or {}).get(lens["id"]) or {}).get("label")
                    or ""
                ),
            }
            for lens in lenses
        },
        "outcome": str(reading.get("outcome") or "unclear"),
        "sentiment": _sentiment(reading.get("sentiment")),
        "feeling": str(reading.get("feeling") or ""),
        "failure_present": failed,
        "failure_mode": "" if says_nothing(failure_mode) else failure_mode[:255],
        "signals": {name: 1 if signals.get(name) else 0 for name in summarise.SIGNALS},
        "no_tool": bool(reading.get("no_tool")),
        "silent_failure": bool(reading.get("silent_failure")),
        "language": str(reading.get("language") or "")[:16],
        "quotes": _quotes(reading, str(getattr(unit_text, "content", "") or "")),
        "broke_turn": broke_turn,
        "metrics": _metrics(numbers, unit_text),
        "attrs": dict(attrs or {}),
        "evals": dict(evals or {}),
        "embeddings": dict(vectors or {}),
        "embed_model": embed_model or "",
        "reading_mode": mode,
        "read_at": now,
    }


def _ready(unit_id, numbers, existing, config, now, reason) -> bool:
    """Whether a live unit is read now: quiet for readiness_s, and with new
    activity since its reading, read fewer than max_rereads times."""
    if reason != LIVE:
        return True
    last_seen = _parse_time((numbers or {}).get("last_seen_at"))
    if last_seen and last_seen > now - timedelta(seconds=int(config.readiness_s or 0)):
        return False
    fact = existing.get(unit_id)
    if fact is None:
        return True
    if int(fact.reads or 0) >= int(getattr(config, "max_rereads", 2) or 0):
        return False
    if (
        last_seen
        and fact.last_seen_at
        and fact.last_seen_at >= last_seen
        and fact.reads
    ):
        return False
    return True


def _wait_for(totals, numbers) -> None:
    """Notes a unit left for a later pass by the start of its last exchange:
    a watermark no later than that finds the unit again."""
    since = _parse_time((numbers or {}).get("last_started_at"))
    totals.setdefault("_waiting", []).append(since)


def _still_going(numbers, config, now) -> bool:
    """Whether the unit had activity within readiness_s, so it is read once
    it is quiet. A time still to come is a wrong clock, not worth a wait."""
    last_seen = _parse_time((numbers or {}).get("last_seen_at"))
    quiet_since = now - timedelta(seconds=int(config.readiness_s or 0))
    return last_seen is not None and quiet_since < last_seen <= now


def _out_of_passes(project_id, unit_id) -> bool:
    """Counts a pass on which the unit got no reading, at most one in
    FAILED_PASS_GAP_S; True once it had PASSES_TO_BASIC of them, and from then
    on. Asked for ever, one such unit would hold the project's watermark back
    and cost a model call every pass."""
    key = f"topics-failed-passes:{project_id}:{unit_id}"
    try:
        if not cache.add(f"{key}:counted", 1, timeout=FAILED_PASS_GAP_S):
            return int(cache.get(key) or 0) >= PASSES_TO_BASIC
        cache.add(key, 0, timeout=FAILED_PASSES_S)
        return int(cache.incr(key)) >= PASSES_TO_BASIC
    except Exception:  # noqa: BLE001 - without the count it is asked again
        logger.warning("topics_drain_failed_passes_uncounted")
        return False


def _unit_data(project_id, unit, unit_ids, window):
    try:
        from tracer.services.topics import unit_data
    except ImportError:
        return {}, {}, {}
    from tracer.services.analysis_retention import AnalysisSourceExpired

    found = []
    for name in ("metrics_for_units", "attrs_for_units", "evals_for_units"):
        try:
            found.append(
                getattr(unit_data, name)(str(project_id), unit, unit_ids, window) or {}
            )
        except AnalysisSourceExpired:
            # What was deleted can't be told apart now: the batch is read
            # again, as when its texts can't be loaded for the same reason.
            raise
        except Exception:  # noqa: BLE001 - a fact is still written without them
            logger.warning("topics_drain_unit_data_unread", part=name)
            found.append({})
    return tuple(found)


def _drain_batch(
    project, config, unit, batch, lenses, reason, restricted, gate_denied, totals
):
    from tracer.services.topics import store, sweep

    now = _now()
    window = (now - DATA_WINDOW, now + timedelta(minutes=5))
    existing = {
        fact.unit_id: fact
        for fact in store.facts(project, unit=unit, unit_ids=set(batch))
    }
    if reason == BACKFILL and not restricted:
        batch = [uid for uid in batch if uid not in existing]
        if not batch:
            return
    if restricted:
        # A new grouping merges into stored readings; the sweep reads the rest.
        wanted = {lens["id"] for lens in lenses}
        batch = [
            uid
            for uid in batch
            if uid in existing
            and not wanted.issubset(existing[uid].lens_readings or {})
        ]
        if not batch:
            return
    numbers, attrs, evals = ({}, {}, {})
    if not restricted:
        numbers, attrs, evals = _unit_data(project.pk, unit, batch, window)
    texts = {
        store.canonical_unit_id(unit_id): unit_text
        for unit_id, unit_text in (
            _load_units(project.pk, unit, batch, config.redact_pii) or {}
        ).items()
    }
    from ee.agenthub.topics.discover import _retained, _retention_cutoff

    cutoff = _retention_cutoff(str(project.id))
    ready = []
    for unit_id in batch:
        found = numbers.get(unit_id)
        if unit_id not in texts or not _retained(texts[unit_id], cutoff):
            seen = _parse_time((found or {}).get("last_seen_at"))
            if seen and not _still_going(found, config, now):
                sweep.note_no_text(project.pk, unit_id, seen)
            continue
        if _ready(unit_id, found, existing, config, now, reason):
            ready.append(texts[unit_id])
        elif _still_going(found, config, now):
            # The sweep finds a unit by when an exchange began: one that began
            # before this pass's window closed is in no later window.
            _wait_for(totals, found)
    if not ready:
        return
    spend = Spend()
    reader = _Reader(lenses, config, spend, basic_only=gate_denied)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(reader.one, ready))
    readings: dict[str, tuple[dict, str]] = {}
    given_up: set[str] = set()
    for unit_text, (reading, mode) in zip(ready, results, strict=True):
        unit_id = store.canonical_unit_id(unit_text.unit_id)
        out_of_passes = False
        if reading is None and reader.switched:
            mode = read.BASIC
        elif reading is None and _out_of_passes(project.pk, unit_id):
            mode, out_of_passes = read.BASIC, True
        if mode == read.BASIC:
            try:
                reading = basic.local_reading(
                    unit_text.content, lenses, redact_pii=config.redact_pii
                )
            except PIIScrubError:
                # Never kept unredacted, and never a reason to lose the batch.
                # Without a scanner the unit waits for one; a text the scanner
                # can't read is left out after as many passes.
                logger.warning("topics_drain_redaction_failed")
                if pii_scrubber._ensure_engines() and (
                    out_of_passes or _out_of_passes(project.pk, unit_id)
                ):
                    continue
                mode = None
        if mode is None:
            totals["failed"] += 1
            _wait_for(totals, numbers.get(unit_id))
            continue
        if out_of_passes:
            given_up.add(unit_id)
        readings[unit_id] = (reading, mode)
    if not readings:
        return
    pinned = (getattr(config, "embed_model", "") or "") or None
    vectors, embed_model = _embed_all(
        {unit_id: reading for unit_id, (reading, _) in readings.items()},
        lenses,
        pinned,
        # A unit given up on is one of a project read by the model: embedded
        # as the others are, or it could not be sorted beside them.
        local_only=gate_denied
        or (not given_up and all(mode == read.BASIC for _, mode in readings.values())),
    )
    with transaction.atomic():
        store.lock_for_write(project, config)
        if embed_model and not pinned:
            type(config)._base_manager.filter(pk=config.pk, embed_model="").update(
                embed_model=embed_model
            )
            config.embed_model = embed_model
        lens_ids = {lens["id"] for lens in lenses}
        model_reads = 0
        frozen_centroids: dict[str, tuple[int, list]] = {}
        for unit_id, (reading, mode) in readings.items():
            unit_text = texts.get(unit_id) or next(
                (t for t in ready if store.canonical_unit_id(t.unit_id) == unit_id),
                None,
            )
            if restricted:
                before = existing[unit_id]
                merged_readings = {**(before.lens_readings or {})}
                for lens_id in lens_ids:
                    answer = (reading.get("lenses") or {}).get(lens_id) or {}
                    merged_readings[lens_id] = {
                        "answer": str(answer.get("answer") or ""),
                        "label": str(answer.get("label") or ""),
                    }
                fields = {"lens_readings": merged_readings}
                # A vector of another model is never mixed into a reading.
                if vectors.get(unit_id) and (before.embed_model or "") in (
                    "",
                    embed_model,
                ):
                    fields["embeddings"] = {
                        **(before.embeddings or {}),
                        **vectors[unit_id],
                    }
                    fields["embed_model"] = embed_model
                fact = store.upsert_fact(
                    project, unit, unit_id, replaces=before, **fields
                )
            else:
                fact = store.upsert_fact(
                    project,
                    unit,
                    unit_id,
                    replaces=existing.get(unit_id),
                    **fact_fields(
                        reading,
                        mode,
                        unit_text,
                        lenses,
                        unit=unit,
                        numbers=numbers.get(unit_id),
                        attrs=attrs.get(unit_id),
                        evals=evals.get(unit_id),
                        vectors=vectors.get(unit_id),
                        embed_model=embed_model,
                        now=now,
                    ),
                )
            if fact is None:
                # Removed while it was read: its words are not written back.
                continue
            assign.assign_fact(project, fact, lenses, frozen_centroids=frozen_centroids)
            if mode == read.BASIC:
                totals["basic"] += 1
                if unit_id in given_up:
                    totals["_given_up"] = totals.get("_given_up", 0) + 1
            else:
                totals["summarised"] += 1
                model_reads += 1
            totals["read"] += 1
        billing = totals.get("_billing")
        send_charge = None
        if billing is not None and model_reads > 0:
            send_charge = billing.owe_units(
                project.organization,
                project,
                model_reads,
                spend,
                batch_source_id(project.pk, reason, batch),
            )
    # The usage meter is on the network: never while the project is locked.
    if send_charge is not None:
        totals["billed_credits"] += float(send_charge() or 0.0)


def drain_units(
    project_id,
    unit_ids,
    *,
    reason: str,
    lenses=None,
    heartbeat=None,
) -> dict:
    """Reads, stores and sorts the units, BATCH at a time. Returns ``{read,
    summarised, basic, failed, billed_credits, paused}``, and with units left
    for a later pass ``waits_from``: when the first of their last exchanges
    began (None when that is not known). A project whose
    credits ran out is paused before the next batch (``paused``: True).
    ``billing.CreditCheckUnavailable`` is raised for the caller to retry:
    nothing is read unchecked."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig
    from tracer.services.topics import store

    totals: dict[str, Any] = {
        "read": 0,
        "summarised": 0,
        "basic": 0,
        "failed": 0,
        "billed_credits": 0.0,
        "paused": False,
    }
    project = (
        Project.no_workspace_objects.filter(id=project_id, deleted=False)
        .select_related("organization")
        .first()
    )
    if project is None:
        return totals
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    if (
        config is None
        or not config.enabled
        or config.status not in ("live", "backfilling")
    ):
        return totals
    organization = project.organization
    restricted = bool(lenses)
    if restricted:
        specs = lens_specs(config.lenses, lenses)
    else:
        specs = enabled_lenses(config.lenses)
        if _map_on(organization):
            specs.append(MAP_ONLY_LENS)
    resolved = summarise.resolve_lenses(specs)
    if not resolved:
        return totals
    unit = getattr(config, "unit", None) or SESSIONS
    ids = list(dict.fromkeys(store.canonical_unit_id(u) for u in unit_ids or [] if u))
    gate_denied = config.basic_only or _gate_denied(project.organization_id)
    billing = None if gate_denied else _billing()
    billed = billing is not None and billing.applies(organization)
    totals["_billing"] = billing if billed else None
    for start in range(0, len(ids), BATCH):
        if (
            billed
            and billing is not None
            and billing.cap_reached(
                organization, project, n_units=min(BATCH, len(ids) - start)
            )
        ):
            billing.pause_for_credits(config)
            totals["paused"] = True
            break
        _drain_batch(
            project,
            config,
            unit,
            ids[start : start + BATCH],
            resolved,
            reason,
            restricted,
            gate_denied,
            totals,
        )
        if heartbeat is not None:
            heartbeat()
    totals.pop("_billing", None)
    waiting = totals.pop("_waiting", [])
    if waiting:
        totals["waits_from"] = None if None in waiting else min(waiting).isoformat()
    if totals["read"] > totals.pop("_given_up", 0) and not restricted:
        # A unit the model could not answer on, alone in its pass or not, does
        # not make the project's readings basic: the page would drop its
        # outcomes.
        mode = read.MODEL if totals["summarised"] else read.BASIC
        TopicConfig._base_manager.filter(pk=config.pk).update(reading_mode=mode)
    logger.info(
        "topics_drained",
        project_id=str(project.pk),
        reason=reason,
        units=len(ids),
        read=totals["read"],
        basic=totals["basic"],
        failed=totals["failed"],
        paused=totals["paused"],
    )
    return totals
