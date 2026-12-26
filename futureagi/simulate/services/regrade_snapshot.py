"""Content-hash snapshots and credit estimates for simulation run re-grading.

Kept free of ``test_executor`` imports so creation sites, re-grade dispatch,
diagnosis warnings and read models can all share one hashing and pricing rule
without import cycles.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

from simulate.models import RunTest, SimulateEvalConfig
from simulate.services.harness_evals import EVAL_RUN_CREDITS, regrade_mapping

GRADING_SNAPSHOT_KEY = "grading_snapshot"

# Estimated credits ($1 each, as the run's own cost is shown) per completed call
# for one LLM/agent-judged evaluation or tool-call evaluation run. Code
# evaluations charge only the flat EVAL_RUN_CREDITS (0.0005) per call; LLM/agent
# evaluations add judge token cost.
LLM_EVAL_ESTIMATED_CREDITS_PER_CALL = 0.02
TOOL_EVAL_ESTIMATED_CREDITS_PER_CALL = 0.02


def eval_config_grading_hash(eval_config: SimulateEvalConfig) -> str:
    """Deterministic SHA-256 hash of fields that affect how ``eval_config``
    grades a call.

    Renames (``name``), ``updated_at`` touches, and the live ``required`` gate
    flag do not change this hash.
    """
    template = eval_config.eval_template
    raw_config = eval_config.config if isinstance(eval_config.config, dict) else {}
    grading_config = {k: v for k, v in raw_config.items() if k != "required"}
    payload = {
        "eval_template_id": str(eval_config.eval_template_id),
        "template_eval_type": getattr(template, "eval_type", None) or "",
        "template_model": getattr(template, "model", None) or "",
        "template_criteria": getattr(template, "criteria", None) or "",
        "template_choices": getattr(template, "choices", None) or [],
        "template_multi_choice": bool(getattr(template, "multi_choice", False)),
        "template_config": (
            template.config
            if isinstance(getattr(template, "config", None), dict)
            else {}
        ),
        "config": grading_config,
        "mapping": eval_config.mapping if isinstance(eval_config.mapping, dict) else {},
        "filters": eval_config.filters if eval_config.filters else [],
        "model": eval_config.model or "",
        "kb_id": str(eval_config.kb_id_id) if eval_config.kb_id_id else None,
        "error_localizer": bool(eval_config.error_localizer),
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_grading_snapshot(run_test: RunTest) -> dict[str, Any]:
    """Current grading hashes of every live re-gradable eval on ``run_test``
    plus its tool-call evaluation switch.

    Harness-only evaluations (``regrade_mapping(c) is None``) are excluded so
    they never enter the snapshot or trigger a dead re-grade banner.
    """
    eval_hashes: dict[str, str] = {}
    for cfg in SimulateEvalConfig.objects.filter(
        run_test=run_test, deleted=False
    ).select_related("eval_template"):
        if regrade_mapping(cfg) is None:
            continue
        eval_hashes[str(cfg.id)] = eval_config_grading_hash(cfg)
    return {
        "eval_hashes": eval_hashes,
        "enable_tool_evaluation": bool(run_test.enable_tool_evaluation),
    }


def merge_grading_snapshot(
    existing_snapshot: Any,
    eval_configs: Iterable[SimulateEvalConfig],
    *,
    enable_tool_evaluation: bool | None = None,
) -> dict[str, Any]:
    """Return an updated copy of ``existing_snapshot`` after grading ``eval_configs``.

    Other evals in ``existing_snapshot`` keep their prior hashes so re-grading
    one changed eval never hides drift on another unchanged-in-this-request eval.
    """
    existing = existing_snapshot if isinstance(existing_snapshot, dict) else {}
    existing_hashes = existing.get("eval_hashes")
    eval_hashes = dict(existing_hashes) if isinstance(existing_hashes, dict) else {}
    for cfg in eval_configs:
        if regrade_mapping(cfg) is None:
            continue
        eval_hashes[str(cfg.id)] = eval_config_grading_hash(cfg)
    existing_tool = bool(existing.get("enable_tool_evaluation", False))
    if enable_tool_evaluation is not None:
        # Monotonic once tool-call evaluation has run on this execution:
        # toggling tool-eval off and re-grading another eval must not clear
        # the fact that this run already holds tool-evaluation results.
        tool_flag = existing_tool or bool(enable_tool_evaluation)
    else:
        tool_flag = existing_tool
    return {
        "eval_hashes": eval_hashes,
        "enable_tool_evaluation": tool_flag,
    }


def estimate_regrade_credits(
    eval_configs: Iterable[SimulateEvalConfig],
    completed_call_count: int,
    *,
    include_tool_evaluation: bool = False,
) -> float | None:
    """Rough credit preview ($1 credits) for re-grading ``completed_call_count`` calls.

    Returns ``None`` on OSS or non-cloud deployments where credits are not billed.
    """
    from simulate.services.harness_usage import is_cloud_billing_active

    if not is_cloud_billing_active():
        return None
    calls = max(0, int(completed_call_count))
    if calls == 0:
        return 0.0
    per_call = 0.0
    for config in eval_configs:
        template = getattr(config, "eval_template", None)
        eval_type = str(getattr(template, "eval_type", "") or "").lower()
        if eval_type in ("llm", "agent", ""):
            per_call += LLM_EVAL_ESTIMATED_CREDITS_PER_CALL
        else:
            per_call += EVAL_RUN_CREDITS
    if include_tool_evaluation:
        per_call += TOOL_EVAL_ESTIMATED_CREDITS_PER_CALL
    return round(per_call * calls, 4)
