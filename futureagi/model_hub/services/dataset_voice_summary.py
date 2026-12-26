"""Read stored call observations, never hydrate prototype or provider data."""

import re
import unicodedata
from collections import Counter
from math import ceil, floor, isfinite

from django.db.models import Q

from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.experiment_run_writes import RunWriteError, _planned
from model_hub.services.results_catalog import (
    ResultsReadError,
    bounded_list,
    checked_runs,
    live_runs,
    scoped_dataset,
)
from model_hub.services.results_grid import bound_response, mean
from model_hub.services.results_matrix import trial_value
from model_hub.services.results_root_causes import pass_rule_keys
from model_hub.services.results_selection import select_results

THRESHOLDS = {
    "latency_p90_ms": 2000,
    "kept_talking_ms": 1000,
    "wer": 0.1,
    "talk_ratio": [0.35, 0.65],
}
DIGITS = "zero one two three four five six seven eight nine".split()


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value if isinstance(value, str) and value else None


def _number(value):
    if type(value) not in (int, float):
        return None
    try:
        return value if value >= 0 and isfinite(value) else None
    except OverflowError:
        return None


def _percentile(values, quantile):
    values = sorted(v for v in values if _number(v) is not None)
    return values[max(0, ceil(len(values) * quantile) - 1)] if values else None


def _words(value):
    text = unicodedata.normalize("NFD", value if isinstance(value, str) else "")
    text = re.sub(r"[̀-ͯ]", "", text).lower()
    text = re.sub(r"([0-9])", r" \1 ", text)
    text = re.sub(r"['’]", "", text)
    words = re.sub(r"[^a-z0-9ñ ]+", " ", text).split()
    return [DIGITS[int(w)] if len(w) == 1 and w.isdigit() else w for w in words]


def _word_edits(reference, hypothesis, budget):
    a, b = _words(reference), _words(hypothesis)
    budget[0] -= max(1, len(a)) * max(1, len(b))
    if budget[0] < 0:
        raise ResultsReadError("Voice transcript exceeds the read work limit.", 503)
    previous = list(range(len(b) + 1))
    for i, left in enumerate(a, 1):
        current = [i]
        for j, right in enumerate(b, 1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (left != right),
                )
            )
        previous = current
    return len(a), previous[-1]


def _call_facts(row, trial, outcome, budget, default_depth):
    call = _object(trial["output"])
    missing = call.get("kind") != "call"
    if missing:
        call = {}
    depth = _text(call.get("depth")) or default_depth
    text_only = depth == "text_only" or missing
    turns = call.get("turns")
    turns = [t for t in turns if isinstance(t, dict)] if isinstance(turns, list) else []
    acoustic = [] if text_only else turns
    gaps, stops, words, edits = [], [], 0, 0
    for turn in acoustic:
        gap = _number(turn.get("gap_ms"))
        if turn.get("role") == "agent" and gap is not None:
            stage = _object(turn.get("stage_ms"))
            index = turn.get("i")
            gaps.append(
                {
                    "ms": gap,
                    **{k: _number(stage.get(k)) for k in ("stt", "llm", "tts")},
                    "tool": bool(turn.get("tool")),
                    "turn": index if type(index) is int else None,
                }
            )
        if turn.get("interrupted_by") == "caller":
            stops.append(_number(turn.get("agent_stop_ms")))
        if turn.get("role") == "caller" and turn.get("scripted_text") is not None:
            w, e = _word_edits(turn["scripted_text"], turn.get("text"), budget)
            words, edits = words + w, edits + e
    metrics = _object(call.get("metrics"))
    cost = _object(metrics.get("cost_usd"))
    total = _number(cost.get("total"))
    if total is None:
        total = _number(trial.get("cost_usd"))
    metadata = _object(row.get("metadata"))
    inputs = _object(row.get("inputs"))
    persona = _text(call.get("persona")) or _text(metadata.get("persona"))
    persona = persona or _text(inputs.get("persona"))
    scenario = call.get("scenario", metadata.get("scenario", inputs.get("scenario")))
    scenario = scenario if type(scenario) in (str, int) else None
    talk = _number(_object(metrics.get("talk_ratio")).get("agent"))
    return {
        "row_id": row["example_id"],
        "row_no": row["row_order"] + 1,
        "trial": trial["trial_number"],
        "scenario": scenario,
        "persona": persona,
        "call_id": _text(call.get("call_id")),
        "depth": depth,
        "acoustic_available": not text_only,
        "trials": [int(outcome) if type(outcome) is bool else outcome],
        "gaps": gaps,
        "barge_in_stops_ms": stops,
        "wer_words": None if text_only else words,
        "wer_edits": None if text_only else edits,
        "cost_usd": {
            "total": total if total is not None else 0,
            **{k: _number(cost.get(k)) for k in ("stt", "llm", "tts", "telephony")},
        },
        "duration_ms": None if text_only else _number(call.get("duration_ms")),
        "talk_agent": None if text_only or talk is None or talk > 1 else talk,
        "ended_reason": _text(call.get("ended_reason")),
        "recording_status": None if text_only else _text(call.get("recording_status")),
        "latency_source": None if text_only else _text(call.get("latency_source")),
        "failed_tool": any(
            _object(t.get("tool")).get("status") == "error" for t in turns
        ),
    }


def _run_metrics(calls):
    voice = [c for c in calls if c["acoustic_available"]]
    gaps = [gap for call in voice for gap in call["gaps"]]
    stops = [stop for call in voice for stop in call["barge_in_stops_ms"]]
    known_stops = [stop for stop in stops if stop is not None]
    words = sum(c["wer_words"] or 0 for c in voice)
    edits = sum(c["wer_edits"] or 0 for c in voice)
    sources = {
        k: sum(c["latency_source"] == k for c in voice)
        for k in ("recording", "provider")
    }
    average = mean([c["cost_usd"]["total"] for c in calls])
    rounded = average
    if average is not None and average < 1e300:
        rounded = floor(average * 1e6 + 0.5) / 1e6
    return {
        "task_completion": {
            "k": sum(c["trials"][0] == 1 for c in calls),
            "n": sum(c["trials"][0] in (0, 1, "error") for c in calls),
        },
        "latency_ms": {
            **{
                f"p{p}": _percentile([g["ms"] for g in gaps], p / 100)
                for p in (50, 90, 99)
            },
            "n": len(gaps),
        }
        if voice
        else None,
        "latency_source": (
            "recording"
            if sources["recording"]
            else "provider"
            if sources["provider"]
            else None
        ),
        "latency_sources": sources,
        "stage_p50_ms": {
            k: _percentile([g[k] for g in gaps], 0.5) for k in ("stt", "llm", "tts")
        }
        if voice
        else None,
        "interruptions": {
            "caller_barge_ins": len(stops),
            "agent_kept_talking": sum(
                s >= THRESHOLDS["kept_talking_ms"] for s in known_stops
            ),
            "avg_stop_ms": floor(mean(known_stops) + 0.5) if known_stops else None,
        }
        if voice
        else None,
        "wer": edits / words if words else None,
        "cost_per_call": rounded,
        "duration_p50_ms": _percentile([c["duration_ms"] for c in voice], 0.5),
    }


def _run_summary(run, selection, budget):
    rid = str(run.id)
    metadata = _object(run.metadata)
    rules = pass_rule_keys(selection.bindings[rid])
    config = _object(_object(run.model_config).get("voice"))
    configured_depth = config.get("depth")
    if configured_depth not in ("full", "text_only"):
        configured_depth = None
    terminal = [
        (row, trial)
        for row in selection.rows
        for trial in row["results"][rid]["trials_detail"]
        if trial["status"] in ("completed", "error", "infra")
    ]
    outputs = [_object(trial.get("output")) for _, trial in terminal]
    observed = [output for output in outputs if output.get("kind") == "call"]
    voice = bool(observed or configured_depth or _text(config.get("provider")))
    # Failed executions often have no output. Identify the whole population
    # before interpreting any outcome, so a later call also identifies earlier
    # failures. A mixed completed non-call population cannot be summarized safely.
    ambiguous = any(
        output.get("kind") != "call"
        and (
            (voice and trial["status"] == "completed")
            or (not voice and trial["status"] in ("error", "infra"))
        )
        for (_, trial), output in zip(terminal, outputs, strict=True)
    )
    if ambiguous:
        raise ResultsReadError(
            "Voice evidence incomplete; cannot establish the terminal call population."
        )
    observed_depths = {_text(output.get("depth")) for output in observed}
    default_depth = configured_depth
    if default_depth is None and len(observed_depths) == 1:
        default_depth = next(iter(observed_depths))
    calls, shas, providers = [], Counter(), []  # type: ignore[var-annotated]
    for row, trial in terminal:
        item = selection.items[(rid, row["example_id"], trial["trial_number"])]
        sha = _text(_object(item.metadata).get("code_sha"))
        if sha:
            shas[sha] += 1
        if not voice:
            continue
        outcome = trial_value(trial, rules=rules)
        calls.append(_call_facts(row, trial, outcome, budget, default_depth))
        output = _object(trial.get("output"))
        if output.get("kind") == "call":
            provider = _text(output.get("provider"))
            if provider:
                providers.append(provider)
    base = {
        "run_id": rid,
        "label": f"#{run.ordinal}" if run.ordinal else None,
        "name": metadata.get("name") if isinstance(metadata.get("name"), str) else None,
        "tries": {
            "total": len(terminal),
            "by_sha": [{"sha": k, "n": v} for k, v in shas.items()],
        },
        "voice": voice,
    }
    if not voice:
        return base
    provider = _text(config.get("provider"))
    if provider is None and len(set(providers)) == 1:
        provider = providers[0]
    depths = {c["depth"] for c in calls}
    depth = next(iter(depths)) if len(depths) == 1 else None
    if not calls:
        depth = configured_depth
    return {
        **base,
        "depth": depth,
        "provider": provider,
        "provider_source": {"text": "From LiveKit metrics", "preview": False}
        if provider == "livekit"
        else None,
        **_run_metrics(calls),
        "calls": calls,
    }


def dataset_voice_summary(request, dataset_id, query):
    dataset = scoped_dataset(request, dataset_id)
    if query["baseline"]:
        checked_runs(dataset, [query["baseline"]])
    if query["runs"]:
        runs = checked_runs(dataset, query["runs"])
    else:
        runs = bounded_list(
            live_runs(dataset)
            .filter(Q(metadata__kind__isnull=True) | ~Q(metadata__kind="quick_test"))
            .order_by("ordinal", "created_at", "id"),
            ("metadata", "model_config", "evaluator_versions"),
            limit=500,
        )
    try:
        if sum(len(_planned(run)) for run in runs) > 20000:
            raise ResultsReadError(
                "Voice summary exceeds 20000 planned trials; select fewer runs.", 503
            )
    except RunWriteError as exc:
        raise ResultsReadError(
            "Immutable provenance unavailable; use classic results."
        ) from exc
    bounded_list(
        ExperimentRunItem.no_workspace_objects.filter(
            run_id__in=[run.id for run in runs], deleted=False
        ).only("id"),
        ("input", "expected", "output", "error", "score_refs", "metadata"),
    )
    # Read each immutable version independently; this is not a paired comparison.
    # Each population retains the same scope, verdicts and bounds as Results.
    wire, personas = [], {}  # type: ignore[var-annotated]
    sources = {"recording": 0, "provider": 0}
    budget = [2_000_000]
    for run in runs:
        selection = select_results(
            request, dataset_id, {"runs": [str(run.id)], "baseline": "none"}
        )
        entry = _run_summary(run, selection, budget)
        wire.append(entry)
        for key, count in entry.get("latency_sources", {}).items():
            sources[key] += count
        for call in entry.get("calls", []):
            key = call["persona"]
            if key and key not in personas:
                personas[key] = {
                    "key": key,
                    "p": len(personas) + 1,
                    "label": key,
                    "short": key.split(",")[0],
                }
    return bound_response(
        {
            "dataset_id": str(dataset.id),
            "voice": any(r["voice"] for r in wire),
            "thresholds": THRESHOLDS,
            "personas": list(personas.values()),
            "runs": wire,
            "sources": sources,
        }
    )
