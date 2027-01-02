"""
Run params preparation for non-dataset callers.

Handles: few-shot injection, criteria, eval_name, required_keys, optional_keys,
param_modalities, config_params_desc — the common parts of
EvaluationRunner.map_fields() used by standalone, tracer, simulate, playground.

Does NOT handle dataset cell resolution — that stays in EvaluationRunner.

Extracted from EvaluationRunner.map_fields() (eval_runner.py:981).
"""

import structlog

from evaluations.constants import AGENT_EVALUATOR_TYPE_ID

logger = structlog.get_logger(__name__)

# Added after input mapping by tracing and ground-truth injection, not stored
# with feedback. A template may still explicitly declare one as an input.
_RUNTIME_CONTEXT_KEYS = {
    "trace_context",
    "span_context",
    "session_context",
    "call_context",
    "ground_truth_blocks",
}


def prepare_run_params(
    inputs,
    eval_template,
    is_futureagi=False,
    criteria=None,
    organization_id=None,
    workspace_id=None,
):
    """
    Prepare the final run_params dict for eval_instance.run().

    Takes pre-resolved inputs (key→value mapping) and injects the extra
    params that evaluators expect: few_shots, criteria, eval_name,
    required_keys, optional_keys, param_modalities, config_params_desc.

    Args:
        inputs: dict of pre-resolved key→value pairs (from caller)
        eval_template: EvalTemplate instance
        is_futureagi: whether this is a FutureAGI eval type
        criteria: criteria override (from version resolution or config)
        organization_id: for few-shot RAG retrieval
        workspace_id: for few-shot RAG retrieval

    Returns:
        dict: The complete run_params ready for eval_instance.run()
    """
    # Work on a copy to avoid mutating caller's data
    run_params = dict(inputs)

    eval_type_id = eval_template.config.get("eval_type_id", "")

    if is_futureagi or eval_type_id in ("CustomPromptEvaluator", "AgentEvaluator"):
        # Few-shot retrieval via RAG
        few_shots = _get_few_shot_examples(
            eval_template=eval_template,
            inputs=run_params,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
        run_params["few_shots"] = few_shots

    if is_futureagi:
        # Criteria
        if "criteria" not in run_params:
            run_params["criteria"] = criteria if criteria else eval_template.criteria

        # Eval name
        run_params["eval_name"] = eval_template.name

        # Required keys
        run_params["required_keys"] = eval_template.config.get("required_keys", [])

        # Param modalities for validation
        if "param_modalities" in eval_template.config:
            run_params["param_modalities"] = eval_template.config["param_modalities"]

        # Parameter descriptions for deterministic evaluator
        if "config_params_desc" in eval_template.config:
            run_params["config_params_desc"] = eval_template.config[
                "config_params_desc"
            ]

    # required_keys includes template variables that are optional at run time.
    if eval_type_id in ("CustomPromptEvaluator", "AgentEvaluator"):
        run_params.setdefault(
            "required_keys", eval_template.config.get("required_keys", [])
        )
        optional_keys = eval_template.config.get("optional_keys")
        if optional_keys is not None:
            run_params.setdefault("optional_keys", optional_keys)

    return run_params


def _may_be_a_v2_judge(eval_template, organization_id):
    """The setting is asked first: with it off, nothing here reads the template."""
    from model_hub.services.agent_engine_groups import v2_is_on

    return (
        v2_is_on(organization_id)
        and eval_template.config.get("eval_type_id") == AGENT_EVALUATOR_TYPE_ID
    )


def _feedback_inputs(eval_template, inputs):
    """The inputs that stored feedback is matched on."""
    optional_keys = set(eval_template.config.get("optional_keys") or [])
    declared_keys = set(eval_template.config.get("required_keys") or [])
    declared_keys.update(optional_keys)
    # Inputs are already mapped. Keep keys from older/versioned mappings
    # even when they no longer appear in today's template, and filter
    # names and values together to keep input_types positionally aligned.
    return {
        key: value
        for key, value in inputs.items()
        if key not in _RUNTIME_CONTEXT_KEYS or key in declared_keys
    }


def _get_few_shot_examples(
    eval_template,
    inputs,
    organization_id=None,
    workspace_id=None,
):
    """
    Retrieve few-shot examples via RAG embedding similarity.

    Returns a list of processed few-shot examples for the evaluator.
    Returns empty list if retrieval fails or no org context.
    """
    if not organization_id:
        # print(f"[FEEDBACK RETRIEVAL] Skipped — no organization_id for eval_template={eval_template.id}", flush=True)
        return []

    may_be_v2 = _may_be_a_v2_judge(eval_template, organization_id)
    if may_be_v2:
        from model_hub.services.eval_calibration import frozen_few_shots

        feedback_inputs = _feedback_inputs(eval_template, inputs)
        frozen = frozen_few_shots(
            eval_template_id=eval_template.id,
            organization_id=organization_id,
            # The whole organization, as in the live search below.
            workspace_id=None,
            inputs=list(feedback_inputs.values()),
            input_cols=list(feedback_inputs),
        )
        if frozen is not None:
            return frozen

    try:
        from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager

        embedding_manager = EmbeddingManager()

        try:
            feedback_inputs = _feedback_inputs(eval_template, inputs)
            if not feedback_inputs:
                return []
            input_keys = list(feedback_inputs)
            input_values = list(feedback_inputs.values())

            # print(f"[FEEDBACK RETRIEVAL] Fetching few-shots for eval_template={eval_template.id} org={organization_id} input_keys={input_keys}", flush=True)
            examples = embedding_manager.retrieve_avg_rag_based_examples(
                eval_id=eval_template.id,
                inputs=input_values,
                input_cols=input_keys,
                organization_id=organization_id,
                # Feedback retrieval is org-scoped; writes still tag workspace_id.
                workspace_id=None,
            )
            # print(f"[FEEDBACK RETRIEVAL] RAG returned {len(examples)} examples for eval_template={eval_template.id}", flush=True)

            from agentic_eval.core.embeddings.feedback_image_guard import (
                process_feedback_examples_safely,
            )

            few_shots = process_feedback_examples_safely(
                embedding_manager,
                examples,
                inputs=input_keys,
                feedback_col_name="feedback_comment",
                corrected_label_col_name="feedback_value",
                organization_id=organization_id,
            )

            shot_count = (
                len(few_shots)
                if isinstance(few_shots, list)
                else (1 if few_shots else 0)
            )
            # print(f"[FEEDBACK RETRIEVAL] Processed {shot_count} few-shot content blocks for eval_template={eval_template.id}", flush=True)
            if may_be_v2:
                from model_hub.services.eval_calibration import live_few_shots

                return live_few_shots(few_shots, examples, organization_id)
            return few_shots
        finally:
            embedding_manager.close()

    except Exception:
        logger.warning(
            "few_shot_retrieval_failed",
            eval_template_id=str(getattr(eval_template, "id", "")),
            exc_info=True,
        )
        return []
