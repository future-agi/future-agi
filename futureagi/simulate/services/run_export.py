"""RLDS and SFT JSONL trajectory export helpers for v3 simulation runs."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db.models import QuerySet

from simulate.models import CallExecution, TestExecution
from simulate.services.harness_storage import TRIAL_MEDIA_PREFIX
from simulate.services.hosted_harness_ingestion import (
    extract_live_web_health,
    extract_surface_measurement_status,
    sanitize_remote_browser_metadata,
)
from simulate.services.run_results_v3_scoring import (
    HARNESS_ERROR,
    HARNESS_FAILED,
    HARNESS_PASSED,
)
from simulate.utils.processing_outcomes import is_harness_verdict_withheld
from simulate.utils.recording_visibility import run_test_recordings_kept, without_urls
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.private_storage import (
    PrivateStorageConfigurationError,
    configured_private_bucket,
    get_private_object,
    resolve_private_bucket,
)
from tfc.utils.storage import is_own_storage_url
from tfc.utils.storage_client import PRIVATE_PREFIXES, get_storage_client

logger = structlog.get_logger(__name__)

_UNMEASURED_SURFACE_STATUSES = (
    CallExecution.SurfaceMeasurementStatus.BOT_CHALLENGE,
    CallExecution.SurfaceMeasurementStatus.PROVIDER_ERROR,
)

_PRIVATE_URL_QUERY_SIGNATURES = (
    "x-amz-signature=",
    "x-goog-signature=",
    "signature=",
    "awsaccesskeyid=",
    "googleaccessid=",
)

_INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)

# Where hosted artifacts are stored; trajectories kept before they had a private root
# are under the second one.
_ARTIFACT_KEY_ROOTS = (TRIAL_MEDIA_PREFIX, "alk-harness/")


def _private_object_path(lowered_url: str) -> bool:
    """True when the URL addresses an object under a private prefix.

    The object key follows the upload bucket (``/<bucket>/<prefix>...``), or
    starts the path (``/<prefix>...``) on our own bucket's host. App routes and
    other sites whose path contains a prefix (``/model-hub/knowledge-base/...``
    or a help page at ``/knowledge-base/...``) are not storage objects and do
    not match.
    """
    try:
        path = urlsplit(lowered_url).path
    except ValueError:
        # A URL that cannot be parsed is matched on its text, as before.
        return any(prefix.lower() in lowered_url for prefix in PRIVATE_PREFIXES)
    buckets: list[str] = []
    for bucket in (UPLOAD_BUCKET_NAME, configured_private_bucket()):
        if bucket and bucket not in buckets:
            buckets.append(bucket)
    try:
        resolved_bucket = resolve_private_bucket(log_deprecation=False)
    except PrivateStorageConfigurationError:
        resolved_bucket = ""
    if resolved_bucket and resolved_bucket not in buckets:
        buckets.append(resolved_bucket)
    bucket_paths = [f"/{b.lower()}/" for b in buckets]
    # The key starts the path only on our bucket's own host (S3 virtual-hosted).
    own_bucket_host = any(is_own_storage_url(lowered_url, b) for b in buckets)
    for private_prefix in PRIVATE_PREFIXES:
        lowered_prefix = private_prefix.lower()
        if own_bucket_host and path.startswith(f"/{lowered_prefix}"):
            return True
        if any(path.startswith(f"{bp}{lowered_prefix}") for bp in bucket_paths):
            return True
    return False


def _is_private_storage_url(value: str) -> bool:
    lowered = value.lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    if _private_object_path(lowered):
        return True
    return any(sig in lowered for sig in _PRIVATE_URL_QUERY_SIGNATURES)


def _scrub_inline_private_storage_urls(value: str) -> str:
    if "http://" not in value.lower() and "https://" not in value.lower():
        return value
    return _INLINE_URL_RE.sub(
        lambda m: "" if _is_private_storage_url(m.group(0)) else m.group(0),
        value,
    )


def _strip_private_storage_urls(value: Any) -> Any:
    """Walk a JSON-like payload iteratively and drop raw private/presigned storage URLs."""
    if isinstance(value, str):
        return (
            None
            if _is_private_storage_url(value)
            else _scrub_inline_private_storage_urls(value)
        )
    if not isinstance(value, (dict, list)):
        return value

    root: Any = {} if isinstance(value, dict) else []
    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for key, item in src.items():
                if isinstance(item, str):
                    if _is_private_storage_url(item):
                        continue
                    dst[key] = _scrub_inline_private_storage_urls(item)
                elif isinstance(item, dict):
                    child_dict: dict[str, Any] = {}
                    dst[key] = child_dict
                    stack.append((item, child_dict))
                elif isinstance(item, list):
                    child_list: list[Any] = []
                    dst[key] = child_list
                    stack.append((item, child_list))
                else:
                    dst[key] = item
        else:
            for item in src:
                if isinstance(item, str):
                    if _is_private_storage_url(item):
                        continue
                    dst.append(_scrub_inline_private_storage_urls(item))
                elif isinstance(item, dict):
                    child_dict = {}
                    dst.append(child_dict)
                    stack.append((item, child_dict))
                elif isinstance(item, list):
                    child_list = []
                    dst.append(child_list)
                    stack.append((item, child_list))
                else:
                    dst.append(item)
    return root


def _execution_recordings_kept(execution: TestExecution) -> bool:
    """Fail-closed check whether the run's environment keeps recordings."""
    try:
        return run_test_recordings_kept(execution.run_test_id, {})
    except Exception as error:  # noqa: BLE001 - fail closed when unresolved
        logger.warning(
            "run_export_recordings_unresolved",
            test_execution_id=str(execution.id),
            error_type=type(error).__name__,
        )
        return False


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _scrub_export_record(
    record: dict[str, Any], *, recordings_kept: bool
) -> dict[str, Any]:
    cleaned: dict[str, Any] = _as_dict(_strip_private_storage_urls(record))
    if not recordings_kept:
        return _as_dict(without_urls(cleaned))
    return cleaned


def _call_export_outcome(call: CallExecution, measurement_status: str | None) -> str:
    if measurement_status == CallExecution.SurfaceMeasurementStatus.AGENT_INDUCED_BLOCK:
        return "failed"
    annotated = getattr(call, "result_outcome", None)
    if isinstance(annotated, str) and annotated:
        return annotated
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    harness_outcome = str(meta.get("harness_outcome_status") or "").strip().lower()
    if harness_outcome in HARNESS_FAILED:
        return "failed"
    if harness_outcome in HARNESS_ERROR:
        receipt = meta.get("hosted_harness_receipt")
        failure = receipt.get("failure") if isinstance(receipt, dict) else None
        if isinstance(failure, dict) and failure.get("domain") == "agent":
            return "failed"
        return "error"
    if (
        is_harness_verdict_withheld(meta)
        and call.status == CallExecution.CallStatus.COMPLETED
    ):
        return "inconclusive"
    if harness_outcome in HARNESS_PASSED:
        return "passed"
    if harness_outcome:
        return harness_outcome
    if call.status == CallExecution.CallStatus.FAILED:
        return "failed"
    if call.status == CallExecution.CallStatus.CANCELLED:
        return "cancelled"
    return str(call.status or "unknown")


def _call_export_scenario_name(call: CallExecution) -> str:
    annotated = getattr(call, "result_scenario", None)
    if isinstance(annotated, str) and annotated.strip():
        return annotated.strip()
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    scenario_key = meta.get("harness_scenario_key")
    if isinstance(scenario_key, str) and scenario_key.strip():
        return scenario_key.strip()
    scenario = getattr(call, "scenario", None)
    name = getattr(scenario, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return str(getattr(call, "scenario_id", "") or call.id)


def _call_export_task_prompt(call: CallExecution, scenario_name: str) -> str:
    meta = _as_dict(call.call_metadata)
    visual = _as_dict(meta.get("alk_visual_artifacts"))
    timeline = _as_dict(visual.get("timeline"))
    row_data = _as_dict(meta.get("row_data"))
    scenario = getattr(call, "scenario", None)
    for candidate in (
        visual.get("task"),
        timeline.get("task"),
        meta.get("goal"),
        row_data.get("task"),
        row_data.get("goal"),
        getattr(scenario, "prompt", None),
        getattr(scenario, "description", None),
        scenario_name,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return scenario_name


def _synthesize_steps_from_timeline(visual: dict[str, Any]) -> list[dict[str, Any]]:
    timeline = visual.get("timeline")
    raw_steps = (
        timeline.get("steps")
        if isinstance(timeline, dict)
        else (timeline if isinstance(timeline, list) else [])
    )
    if not isinstance(raw_steps, list):
        return []
    steps: list[dict[str, Any]] = []
    for idx, step_obj in enumerate(raw_steps):
        if not isinstance(step_obj, dict):
            continue
        raw_step_num = step_obj.get("step")
        step_num = (
            raw_step_num
            if isinstance(raw_step_num, int) and not isinstance(raw_step_num, bool)
            else idx + 1
        )
        entry: dict[str, Any] = {
            "step": step_num,
            "action": step_obj.get("action"),
        }
        for key in (
            "url",
            "at",
            "t_s",
            "before_frame",
            "after_frame",
            "changed",
            "observation",
            "dom_text",
            "thought",
            "reasoning",
            "reward",
            "is_terminal",
        ):
            if key in step_obj and step_obj[key] is not None:
                entry[key] = step_obj[key]
        steps.append(entry)
    return steps


_RLDS_STREAM_CHUNK_BYTES = 64 * 1024


def _iter_byte_chunks(response: Any, chunk_size: int) -> Iterator[bytes]:
    stream_fn = getattr(response, "stream", None)
    if callable(stream_fn):
        for chunk in stream_fn(chunk_size):
            if chunk:
                yield bytes(chunk)
        return
    read_fn = getattr(response, "read", None)
    if callable(read_fn):
        while True:
            try:
                chunk = read_fn(chunk_size)
            except TypeError:
                raw = read_fn()
                if raw:
                    yield bytes(raw)
                return
            if not chunk:
                return
            yield bytes(chunk)


def _iter_response_lines(
    response: Any, *, chunk_size: int = _RLDS_STREAM_CHUNK_BYTES
) -> Iterator[str]:
    """Yield UTF-8 text lines incrementally from a storage response stream."""
    iter_lines_fn = getattr(response, "iter_lines", None)
    if callable(iter_lines_fn):
        for raw_line in iter_lines_fn():
            if isinstance(raw_line, bytes):
                yield raw_line.decode("utf-8")
            elif isinstance(raw_line, str):
                yield raw_line
        return

    decoder = codecs.getincrementaldecoder("utf-8")()
    pending = ""
    for chunk in _iter_byte_chunks(response, chunk_size):
        pending += decoder.decode(chunk, final=False)
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            yield line.rstrip("\r")
    pending += decoder.decode(b"", final=True)
    if pending:
        yield from pending.splitlines()


def _own_artifact_key(object_key: Any, organization_id: Any) -> str:
    """``object_key`` when it names an artifact stored for ``organization_id``
    (``<root><organization>/<job>/<digest>``), else ""."""
    key = object_key.strip() if isinstance(object_key, str) else ""
    own = (
        bool(organization_id)
        and key.startswith(
            tuple(f"{root}{organization_id}/" for root in _ARTIFACT_KEY_ROOTS)
        )
        and all(part not in ("", ".", "..") for part in key.split("/"))
    )
    return key if own else ""


def _read_call_rlds_steps(
    call: CallExecution, *, organization_id: Any
) -> tuple[list[dict[str, Any]], str]:
    meta = _as_dict(call.call_metadata)
    visual = _as_dict(meta.get("alk_visual_artifacts"))
    rlds_meta = _as_dict(visual.get("rlds_trajectory"))
    schema_version = str(rlds_meta.get("schema_version") or "alk.rlds-verl.v1")
    cleaned_key = _own_artifact_key(rlds_meta.get("object_key"), organization_id)
    rlds_format = str(rlds_meta.get("format") or "jsonl").lower()

    if cleaned_key and rlds_format == "jsonl":
        response = None
        try:
            if cleaned_key.startswith(PRIVATE_PREFIXES):
                response = get_private_object(cleaned_key, client=get_storage_client())
            else:
                response = get_storage_client().get_object(
                    UPLOAD_BUCKET_NAME, cleaned_key
                )
            parsed_steps: list[dict[str, Any]] = []
            for line in _iter_response_lines(response):
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    parsed_steps.append(row)
            if parsed_steps:
                return parsed_steps, schema_version
        except Exception as error:  # noqa: BLE001 - fall back to timeline synthesis
            logger.warning(
                "rlds_artifact_read_failed_falling_back",
                call_execution_id=str(call.id),
                error_type=type(error).__name__,
            )
        finally:
            if response is not None:
                try:
                    response.close()
                    response.release_conn()
                except (OSError, AttributeError) as cleanup_error:
                    logger.debug(
                        "rlds_artifact_stream_cleanup_failed",
                        call_execution_id=str(call.id),
                        error_type=type(cleanup_error).__name__,
                    )

    return _synthesize_steps_from_timeline(visual), schema_version


def _call_export_reward(steps: list[dict[str, Any]], outcome: str) -> float | None:
    for step in reversed(steps):
        val = step.get("reward")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    if outcome == "passed":
        return 1.0
    if outcome == "failed":
        return 0.0
    return None


def _build_rlds_record(
    execution: TestExecution,
    call: CallExecution,
    *,
    measurement_status: str | None,
    recordings_kept: bool,
) -> dict[str, Any]:
    meta = _as_dict(call.call_metadata)
    visual = _as_dict(meta.get("alk_visual_artifacts"))
    steps, schema_version = _read_call_rlds_steps(
        call, organization_id=execution.run_test.organization_id
    )
    outcome = _call_export_outcome(call, measurement_status)
    reward = _call_export_reward(steps, outcome)
    scenario_name = _call_export_scenario_name(call)
    live_web_health = extract_live_web_health(meta)
    raw_remote = visual.get("remote_browser")
    timeline_dict = _as_dict(visual.get("timeline"))
    if raw_remote is None and timeline_dict:
        raw_remote = timeline_dict.get("remote_browser")
    remote_browser = sanitize_remote_browser_metadata(raw_remote)
    if remote_browser is not None and not recordings_kept:
        remote_browser = {k: v for k, v in remote_browser.items() if k != "viewer_url"}

    record: dict[str, Any] = {
        "schema_version": schema_version,
        "call_id": str(call.id),
        "test_execution_id": str(execution.id),
        "scenario": scenario_name,
        "surface_measurement_status": measurement_status,
        "live_web_health": live_web_health,
        "outcome": outcome,
        "reward": reward,
        "remote_browser": remote_browser,
        "steps": steps,
    }
    return _scrub_export_record(record, recordings_kept=recordings_kept)


def _format_step_observation(step: dict[str, Any], index: int) -> str:
    parts: list[str] = []
    step_num = step.get("step")
    label = (
        step_num
        if isinstance(step_num, int) and not isinstance(step_num, bool)
        else index + 1
    )
    parts.append(f"Step {label}")
    url = step.get("url")
    if isinstance(url, str) and url.strip():
        parts.append(f"URL: {url.strip()}")
    obs = step.get("observation")
    if isinstance(obs, str) and obs.strip():
        parts.append(obs.strip())
    elif isinstance(obs, dict) and obs:
        obs_url = obs.get("url")
        if isinstance(obs_url, str) and obs_url.strip() and not url:
            parts.append(f"URL: {obs_url.strip()}")
        obs_text = obs.get("dom_text") or obs.get("text") or obs.get("summary")
        if isinstance(obs_text, str) and obs_text.strip():
            parts.append(obs_text.strip()[:2000])
    dom_text = step.get("dom_text")
    if isinstance(dom_text, str) and dom_text.strip():
        parts.append(dom_text.strip()[:2000])
    before_frame = step.get("before_frame")
    if isinstance(before_frame, str) and before_frame.strip():
        parts.append(f"Frame: {before_frame.strip()}")
    return "\n".join(parts)


def _format_step_action(step: dict[str, Any]) -> str:
    thought = step.get("thought") or step.get("reasoning")
    action = step.get("action")
    if isinstance(action, (dict, list)):
        action_text = json.dumps(action, sort_keys=True, default=str)
    elif action is not None:
        action_text = str(action)
    else:
        action_text = json.dumps({"action": "noop"}, sort_keys=True)
    if isinstance(thought, str) and thought.strip():
        return f"Thought: {thought.strip()}\nAction: {action_text}"
    return action_text


def _build_sft_record(
    execution: TestExecution,
    call: CallExecution,
    *,
    measurement_status: str | None,
    recordings_kept: bool,
) -> dict[str, Any]:
    rlds = _build_rlds_record(
        execution,
        call,
        measurement_status=measurement_status,
        recordings_kept=recordings_kept,
    )
    meta = _as_dict(call.call_metadata)
    visual = _as_dict(meta.get("alk_visual_artifacts"))
    allowed_sites = visual.get("allowed_sites")
    system_content = (
        "You are an autonomous browser agent executing a live-web task. "
        "Respond with the next structured browser action based on the current observation."
    )
    if isinstance(allowed_sites, list) and allowed_sites:
        sites_csv = ", ".join(str(s) for s in allowed_sites if str(s).strip())
        if sites_csv:
            system_content = f"{system_content} Allowed sites: {sites_csv}."

    task_prompt = _call_export_task_prompt(call, rlds["scenario"])
    messages: list[dict[str, str]] = [{"role": "system", "content": system_content}]
    steps = rlds.get("steps") or []
    if steps:
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            obs_text = _format_step_observation(step, idx)
            if idx == 0:
                user_content = (
                    f"Task: {task_prompt}\n\n{obs_text}"
                    if obs_text
                    else f"Task: {task_prompt}"
                )
            else:
                user_content = obs_text or f"Step {idx + 1} observation."
            messages.append({"role": "user", "content": user_content})
            messages.append({"role": "assistant", "content": _format_step_action(step)})
    if len(messages) == 1:
        messages.append({"role": "user", "content": f"Task: {task_prompt}"})
        messages.append(
            {
                "role": "assistant",
                "content": json.dumps(
                    {"action": "finish", "outcome": rlds["outcome"]}, sort_keys=True
                ),
            }
        )

    sft_metadata: dict[str, Any] = {
        "call_id": rlds["call_id"],
        "test_execution_id": rlds["test_execution_id"],
        "scenario": rlds["scenario"],
        "surface_measurement_status": measurement_status,
        "outcome": rlds["outcome"],
        "reward": rlds["reward"],
        "step_count": len(steps),
    }
    if rlds.get("live_web_health") is not None:
        sft_metadata["live_web_health"] = rlds["live_web_health"]
    if rlds.get("remote_browser") is not None:
        sft_metadata["remote_browser"] = rlds["remote_browser"]

    return _scrub_export_record(
        {"messages": messages, "metadata": sft_metadata},
        recordings_kept=recordings_kept,
    )


def _iter_export_calls(
    queryset: QuerySet[CallExecution], *, include_unmeasured: bool
) -> Iterator[tuple[CallExecution, str | None]]:
    scoped = queryset.select_related("scenario")
    if not include_unmeasured:
        scoped = scoped.exclude(
            surface_measurement_status__in=_UNMEASURED_SURFACE_STATUSES
        )
    for call in scoped.iterator(chunk_size=200):
        measurement_status = call.surface_measurement_status or (
            extract_surface_measurement_status(call.call_metadata)
        )
        if (
            not include_unmeasured
            and measurement_status in _UNMEASURED_SURFACE_STATUSES
        ):
            continue
        yield call, measurement_status


# The only places a call's steps come from: the stored RLDS object
# (``_read_call_rlds_steps``) and the browser timeline
# (``_synthesize_steps_from_timeline``).
_STEP_TRAJECTORY_KEYS = ["rlds_trajectory", "timeline"]


def has_step_trajectories(queryset: QuerySet[CallExecution]) -> bool:
    """Whether any call carries steps that an RLDS or SFT export can represent."""
    return queryset.filter(
        call_metadata__alk_visual_artifacts__has_any_keys=_STEP_TRAJECTORY_KEYS
    ).exists()


def rlds_jsonl_from_queryset(
    execution: TestExecution,
    queryset: QuerySet[CallExecution],
    *,
    include_unmeasured: bool = False,
) -> Iterator[str]:
    """Stream scrubbed RLDS JSONL lines for the calls in ``queryset``."""
    recordings_kept = _execution_recordings_kept(execution)
    for call, measurement_status in _iter_export_calls(
        queryset, include_unmeasured=include_unmeasured
    ):
        record = _build_rlds_record(
            execution,
            call,
            measurement_status=measurement_status,
            recordings_kept=recordings_kept,
        )
        yield json.dumps(record, separators=(",", ":"), default=str) + "\n"


def sft_jsonl_from_queryset(
    execution: TestExecution,
    queryset: QuerySet[CallExecution],
    *,
    include_unmeasured: bool = False,
) -> Iterator[str]:
    """Stream scrubbed SFT JSONL lines for passed completed calls in ``queryset``."""
    recordings_kept = _execution_recordings_kept(execution)
    for call, measurement_status in _iter_export_calls(
        queryset, include_unmeasured=include_unmeasured
    ):
        outcome = _call_export_outcome(call, measurement_status)
        if (
            measurement_status
            == CallExecution.SurfaceMeasurementStatus.AGENT_INDUCED_BLOCK
            or outcome != "passed"
            or call.status != CallExecution.CallStatus.COMPLETED
        ):
            continue
        record = _build_sft_record(
            execution,
            call,
            measurement_status=measurement_status,
            recordings_kept=recordings_kept,
        )
        yield json.dumps(record, separators=(",", ":"), default=str) + "\n"
