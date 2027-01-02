import hashlib
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional  # noqa: UP035

from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    MODEL_CALL_FAILED,
    input_too_large_refusal,
)
from evaluations.usage_step import UsageStep
from simulate.utils.llm import (
    check_optimizer_credentials,
    reflection_model_for,
    teacher_model_for,
)
from tfc.utils.evaluation_denials import (
    EvaluationDenied,
    NothingMeasured,
    raise_if_evaluation_denied,
)
from tfc.utils.optimiser_errors import (
    error_log_fields,
    is_missing_prompt_opt,
    neutral_provider_error_reason,
)

from .direct_evaluator import ExecutionModelCallFailed
from .eval_scoring import ScoringTemplate as _ScoringTemplate
from .eval_scoring import evaluator_reverses as _evaluator_reverses
from .eval_scoring import reverse_score as _reverse_score

# Type for the per-trial callback: (trial_data, trial_number, stepper_state, is_baseline) -> None
OnTrialCallback = Callable[[dict, int, Dict[str, Any], bool], None]

from ee.agent_opt.base.evaluator import Evaluator
from ee.agent_opt.datamappers import BasicDataMapper
from ee.agent_opt.generators import LiteLLMGenerator
from ee.agent_opt.optimizers import (
    RandomSearchOptimizer,
    GEPAOptimizer,
    BayesianSearchOptimizer,
    MetaPromptOptimizer,
    PromptWizardOptimizer,
    ProTeGi,
)
from ee.agent_opt.types import (
    OptimizationResult,
    EvaluationResult,
    IterationHistory,
    average_score,
)

from .transcript_simulator import TranscriptSimulator
import time
from model_hub.utils.evals import evals_template
from simulate.utils.agent_prompt_optimiser import update_agent_optimiser_run_step

import structlog

logger = structlog.get_logger(__name__)
import numpy as np
from model_hub.views.utils.evals import run_eval_func


from agentic_eval.core.llm.llm import LLM
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.scoring import score_eval_output
from simulate.models import SimulateEvalConfig


def _stop_if_nothing_measured(results: list[EvaluationResult]) -> None:
    """Stop when the baseline measured no row of the dataset.

    The baseline runs on every row, so if none was measured, no prompt can be
    scored. A row left out on its own is only left out; a trial pass is never
    stopped this way, as it may hold one row or a sample.

    If every row was refused before anything was sent, the run stops for
    good: a retry would be refused the same way. If any row's model call
    failed instead, the stop is that failure, which the activity retries.
    """
    if not results or any(result.measured for result in results):
        return
    # A row without a code was refused as too large: only the direct
    # evaluator's whole-row results carry one.
    codes = [
        result.metadata.get("not_measured_code") or INPUT_TOO_LARGE_NOT_SENT
        for result in results
    ]
    code = MODEL_CALL_FAILED if MODEL_CALL_FAILED in codes else codes[0]
    stopped = [row for row, own in zip(results, codes, strict=True) if own == code]
    reasons = [
        entry.get("reason")
        for result in stopped
        for entry in result.metadata.get("not_measured") or []
    ]
    message = next((reason for reason in reasons if reason), stopped[0].reason)
    stop = f"No row could be graded, so nothing was optimised: {message}"
    if code == MODEL_CALL_FAILED:
        raise ExecutionModelCallFailed(stop)
    raise NothingMeasured(stop, code=code)


def _not_measured_eval(reason: str) -> dict[str, Any]:
    """A refused eval's own entry: marked, with no score to store."""
    return {"score": None, "reason": reason, "not_measured": True}


class SimulationEvaluator(Evaluator):
    """
    Custom evaluator that runs simulations and evaluates them.

    Evaluation modes (in priority order):
    1. Issue-based: Evaluate against known issues from SimulationAnalysisAgent
    2. Eval-config-based: Run configured evaluations in batch
    """

    actor_user_id: str | None = None
    # The scheduled activity that evaluates one scenario, set by that activity:
    # the evals run in threads, which cannot see it. Never the activity of a
    # whole optimisation, which can grade a prompt on a scenario several times.
    usage_scope: tuple[str, str] | None = None

    def __init__(
        self,
        user_eval_configs: Optional[List[Any]] = None,
        issues: Optional[List[Dict[str, Any]]] = None,
        use_synthetic: bool = True,
        simulator_model: str = "gemini-3.7-flash",
        customer_model: str = "gemini-3.7-flash",
        max_parallel_evals: int = 5,
        use_issues: bool = True,
        use_evals: bool = True,
        use_dual_llm_sim: bool = False,
        is_inbound: bool = True,
        initial_agent_prompt: Optional[str] = None,
        organization: Optional[Any] = None,
        workspace: Optional[Any] = None,
        eval_source: str = "fix_your_agent",
        use_temporal_evaluation: bool = False,
        actor_user_id: str | None = None,
    ):
        self.user_eval_configs = user_eval_configs or []
        self.issues = issues or []
        self.use_synthetic = use_synthetic
        self.simulator_model = simulator_model
        self.customer_model = customer_model
        self.max_parallel_evals = max_parallel_evals
        self.use_issues = use_issues
        self.use_evals = use_evals
        self.organization = organization
        self.workspace = workspace
        self.eval_source = eval_source
        self.actor_user_id = str(actor_user_id) if actor_user_id is not None else None
        self._eval_template_cache: Dict[str, Any] = {}
        # Track initial prompt to decide when to use existing transcripts
        # Existing transcripts are only valid for the initial prompt, not mutated ones
        self.initial_agent_prompt = initial_agent_prompt
        # Use Temporal activities for parallel scenario evaluation
        self.use_temporal_evaluation = use_temporal_evaluation
        self._is_inbound = is_inbound
        self._use_dual_llm_sim = use_dual_llm_sim

        # Build lookup for evals
        self.eval_lookup = {t["name"]: t for t in evals_template}

        # Initialize the transcript simulator
        if self.use_synthetic:
            self.simulator = TranscriptSimulator(
                agent_model=simulator_model,
                customer_model=customer_model,
                single_llm=not use_dual_llm_sim,  # single_llm=True means single LLM mode
                inbound=is_inbound,
            )

        logger.info(
            f"SimulationEvaluator initialized: "
            f"{len(self.issues)} issues, "
            f"{len(self.user_eval_configs)} eval configs, "
            f"issues={use_issues}, "
            f"use evals={use_evals},"
            f"synthetic={use_synthetic},"
            f"temporal={use_temporal_evaluation}"
        )

    def _resolve_eval_template_for_runner(self, eval_template: Any) -> Optional[Any]:
        if not eval_template:
            return None

        if hasattr(eval_template, "owner") or hasattr(eval_template, "organization"):
            return eval_template

        template_id = getattr(eval_template, "id", None)
        if not template_id:
            return None

        template_id_str = str(template_id)
        if template_id_str in self._eval_template_cache:
            return self._eval_template_cache[template_id_str]

        try:
            from model_hub.models.evals_metric import EvalTemplate

            resolved = EvalTemplate.objects.get(id=template_id_str)
            self._eval_template_cache[template_id_str] = resolved
            return resolved
        except Exception as e:  # noqa: BLE001 - best-effort DB cache
            logger.debug("Could not resolve eval template", **error_log_fields(e))
            self._eval_template_cache[template_id_str] = None
            return None

    @staticmethod
    def _optimiser_eval_template(held_template: Any):
        """The template one evaluation grades with; see template_for_optimiser_eval."""
        from evaluations.engine.version_switch import build_from_version_enabled
        from model_hub.services.optimiser_eval_template import (
            template_for_optimiser_eval,
        )

        if build_from_version_enabled():
            # The lookup reads the database from a worker thread.
            from django.db import close_old_connections

            close_old_connections()
        return template_for_optimiser_eval(held_template)

    def _should_use_eval_runner(self, eval_template: Any) -> bool:
        """
        use run_eval_func path
        """
        if not self.organization or not hasattr(self.organization, "id"):
            return False
        if not eval_template:
            return False
        if not (hasattr(eval_template, "config") and hasattr(eval_template, "id")):
            return False
        return self._resolve_eval_template_for_runner(eval_template) is not None

    def _extract_score_from_eval_result(
        self, result: Any, eval_template: Any
    ) -> tuple[float | None, str]:
        """Return ``(score, reason)``.

        ``score`` is ``None`` when the eval returned no result entry, and 0.5
        when the returned output has no score reading.
        """
        reason = "No explanation provided"

        if hasattr(result, "eval_results"):
            first_res = result.eval_results[0] if result.eval_results else None
            if isinstance(first_res, list):
                first_res = first_res[0] if first_res else None
            if not first_res:
                # No result entry is a failed eval call, not a verdict.
                return None, "Eval returned no result"
            if isinstance(first_res, dict):
                data = first_res.get("data")
                if isinstance(data, dict):
                    reason = (
                        data.get("explanation")
                        or data.get("reason")
                        or first_res.get("reason")
                        or first_res.get("explanation")
                        or reason
                    )
                else:
                    reason = (
                        first_res.get("reason")
                        or first_res.get("explanation")
                        or reason
                    )

        return (
            score_eval_output(
                result, _ScoringTemplate(eval_template), default_score=0.5
            ),
            reason,
        )

    def evaluate(self, inputs: List[Dict[str, Any]]) -> List[EvaluationResult]:
        """
        Main evaluation method called by agent-opt.

        When use_temporal_evaluation=True, scenarios are evaluated in parallel
        using Temporal activities for better scalability and control.
        """
        logger.info(f"[EVALUATE] Starting evaluation of {len(inputs)} inputs")

        # Use Temporal activities for parallel evaluation if enabled
        if self.use_temporal_evaluation and len(inputs) > 1:
            return self._evaluate_via_temporal(inputs)

        results = []

        # Determine evaluation mode
        use_issues = bool(self.issues)
        use_evals = bool(self.user_eval_configs) and self.use_evals

        logger.info(f"[EVALUATE] Mode: issues={use_issues}, evals={use_evals}")

        for i, input_data in enumerate(inputs):
            try:
                logger.info(f"[EVALUATE] === Input {i + 1}/{len(inputs)} ===")

                agent_prompt = input_data.get("agent_prompt", "")
                persona = input_data.get("persona", "")
                situation = input_data.get("situation", "")
                expected_outcome = input_data.get("expected_outcome", "")

                # Check if we can use existing transcript
                # IMPORTANT: existing_transcript is only valid for the INITIAL prompt
                # For mutated/optimized prompts, we must re-simulate
                existing_transcript = input_data.get("existing_transcript")
                is_initial_prompt = (
                    self.initial_agent_prompt is not None
                    and agent_prompt == self.initial_agent_prompt
                )

                if existing_transcript and is_initial_prompt:
                    # Use existing transcript - only valid for initial prompt
                    logger.info(
                        f"[EVALUATE] Step 1: Using existing transcript for initial prompt (len={len(existing_transcript)})"
                    )
                    transcript = existing_transcript
                else:
                    # Step 1: Run simulation
                    scenario = input_data.copy()
                    # Ensure essential keys are present (though they should be in input_data)
                    scenario.update(
                        {
                            "persona": persona,
                            "situation": situation,
                            "outcome": expected_outcome,
                        }
                    )

                    logger.info(
                        f"[EVALUATE] Step 1: Running simulation (synthetic={self.use_synthetic})"
                    )
                    sim_start_time = time.time()

                    if self.use_synthetic:
                        sim_result = self._run_synthetic_simulation(
                            agent_prompt, scenario
                        )
                    else:
                        sim_result = self._run_real_simulation(agent_prompt, scenario)

                    sim_duration = time.time() - sim_start_time
                    logger.info(
                        f"[EVALUATE] Simulation completed in {sim_duration:.2f}s"
                    )

                    transcript = sim_result.get("transcript", "")

                # Step 2: Evaluate based on configured modes
                # Build scenario for evals (needed if using existing transcript)
                scenario = input_data.copy()
                scenario.update(
                    {
                        "persona": persona,
                        "situation": situation,
                        "outcome": expected_outcome,
                    }
                )

                all_scores = []
                reason_parts = []
                # Evals refused before anything was sent are not measured:
                # they are named in the reason but never scored.
                not_measured = []
                refusal = None
                had_scoring_failure = False

                # Run issue-based evaluation if enabled AND issues exist
                if use_issues and self.issues:
                    logger.info(
                        f"[EVALUATE] Step 2a: Evaluating against {len(self.issues)} issues"
                    )
                    issue_start = time.time()

                    try:
                        issue_score = self._evaluate_against_issues_batch(
                            agent_prompt=agent_prompt,
                            transcript=transcript,
                        )
                    except EvaluationDenied:
                        raise
                    except Exception as e:  # noqa: BLE001 - leave issue component unscored
                        # Leave the issue component out; the eval configs below
                        # still score this input.
                        had_scoring_failure = True
                        logger.warning(
                            "issue_component_unscored",
                            input_index=i,
                            **error_log_fields(e),
                        )
                        reason_parts.append(
                            "Issues: not measured "
                            f"({neutral_provider_error_reason(e, default='evaluation failed')})"
                        )
                    else:
                        issue_duration = time.time() - issue_start
                        all_scores.append(issue_score)
                        reason_parts.append(
                            f"Issues: {issue_score:.2f} ({len(self.issues)} issues, {issue_duration:.2f}s)"
                        )
                        logger.info(f"[EVALUATE] Issue score: {issue_score:.4f}")

                # Run eval-config-based evaluation if enabled AND configs exist
                if use_evals and self.user_eval_configs:
                    logger.info(
                        f"[EVALUATE] Step 2b: Running {len(self.user_eval_configs)} evaluations in parallel"
                    )
                    eval_batch_start = time.time()

                    eval_scores, eval_reasons, eval_refusals = self._run_evals_batch(
                        transcript=transcript,
                        agent_prompt=agent_prompt,
                        scenario=scenario,
                    )

                    eval_batch_duration = time.time() - eval_batch_start
                    measured = [s for s in eval_scores if s is not None]
                    for cfg, score, refused in zip(
                        self.user_eval_configs,
                        eval_scores,
                        eval_refusals,
                        strict=True,
                    ):
                        if refused is not None:
                            refusal = refusal or refused
                            not_measured.append(
                                {"eval": cfg.name, "reason": str(refused)}
                            )
                        elif score is None:
                            had_scoring_failure = True

                    # Include individual eval details in reason
                    eval_details = []
                    for i, (cfg, score, rsn) in enumerate(
                        zip(self.user_eval_configs, eval_scores, eval_reasons)
                    ):
                        eval_details.append(
                            f"{cfg.name}: not measured"
                            if score is None
                            else f"{cfg.name}: {score:.2f}"
                        )

                    if measured:
                        eval_avg_score = sum(measured) / len(measured)
                        all_scores.append(eval_avg_score)
                        reason_parts.append(
                            f"Evals: {eval_avg_score:.2f} [{', '.join(eval_details)}] ({eval_batch_duration:.2f}s)"
                        )
                        logger.info(f"[EVALUATE] Eval score: {eval_avg_score:.4f}")
                    else:
                        # Every eval was refused or failed: the eval part is
                        # left out of the score rather than counted as 0.0 or 0.5.
                        reason_parts.append(
                            f"Evals: not measured [{', '.join(eval_details)}] ({eval_batch_duration:.2f}s)"
                        )
                        logger.info(
                            "[EVALUATE] Evals not measured: no eval produced a score"
                        )

                # Compute final score
                component_evals = {}
                if use_evals and self.user_eval_configs and refusal is not None:
                    # A refused eval keeps its own entry, marked, with no
                    # score: it is stored as nothing, never as a 0.
                    for cfg, score, reason_txt, refused in zip(
                        self.user_eval_configs,
                        eval_scores,
                        eval_reasons,
                        eval_refusals,
                        strict=True,
                    ):
                        if score is None and refused is not None:
                            component_evals[cfg.id] = _not_measured_eval(reason_txt)
                if all_scores:
                    final_score = sum(all_scores) / len(all_scores)
                    reason = " | ".join(reason_parts)

                    # Populate component_evals for metadata.
                    if self.use_evals and self.user_eval_configs:
                        for cfg, score, reason_txt in zip(
                            self.user_eval_configs, eval_scores, eval_reasons
                        ):
                            if score is None:
                                continue
                            component_evals[cfg.id] = {
                                "score": score,
                                "reason": reason_txt,
                            }

                elif refusal is not None or had_scoring_failure:
                    # Nothing was measured for this scenario: it says nothing
                    # about the prompt, so it is not scored, and the rest of
                    # the pass goes on.
                    unmeasured_metadata: dict[str, Any] = {
                        "component_evals": component_evals,
                        "input": agent_prompt,
                        "output": transcript,
                    }
                    if not_measured:
                        unmeasured_metadata["not_measured"] = not_measured
                    if had_scoring_failure:
                        unmeasured_metadata["not_measured_code"] = MODEL_CALL_FAILED
                    results.append(
                        EvaluationResult(
                            score=0.0,
                            reason=" | ".join(reason_parts),
                            metadata=unmeasured_metadata,
                            measured=False,
                        )
                    )
                    continue
                else:
                    logger.info(
                        f"[EVALUATE] No issues or eval configs enabled, using default scoring"
                    )
                    final_score = 0
                    reason = "No issues or evals"

                metadata = {
                    "component_evals": component_evals,
                    "input": agent_prompt,
                    "output": transcript,
                }
                if not_measured:
                    metadata["not_measured"] = not_measured

                results.append(
                    EvaluationResult(
                        score=final_score,
                        reason=reason,
                        metadata=metadata,
                    )
                )

            except EvaluationDenied:
                raise
            except Exception as e:  # noqa: BLE001 - per-scenario provider boundary
                refused = input_too_large_refusal(e)
                if refused:
                    results.append(
                        self._scenario_not_measured(
                            str(refused), input_data.get("agent_prompt", "")
                        )
                    )
                    continue
                logger.error("Scenario evaluation failed", **error_log_fields(e))
                reason = neutral_provider_error_reason(e, default="evaluation failed")
                results.append(
                    EvaluationResult(
                        score=0.0,
                        reason=reason,
                        metadata={
                            "component_evals": {},
                            "input": input_data.get("agent_prompt", ""),
                            "output": "",
                            "not_measured_code": MODEL_CALL_FAILED,
                        },
                        measured=False,
                    )
                )

        return results

    def _scenario_not_measured(
        self, refusal_message, agent_prompt, transcript="", not_measured=None
    ) -> EvaluationResult:
        """A scenario with every eval refused unsent: kept, but not measured."""
        if not_measured is None:
            not_measured = [
                {"eval": cfg.name, "reason": refusal_message}
                for cfg in self.user_eval_configs
            ]
        return EvaluationResult(
            score=0.0,
            reason=f"Not measured: {refusal_message}",
            metadata={
                "component_evals": {
                    cfg.id: _not_measured_eval(f"Not measured: {refusal_message}")
                    for cfg in self.user_eval_configs
                },
                "input": agent_prompt,
                "output": transcript,
                "not_measured": not_measured,
            },
            measured=False,
        )

    def _evaluate_via_temporal(
        self, inputs: List[Dict[str, Any]]
    ) -> List[EvaluationResult]:
        """
        Evaluate scenarios in parallel using Temporal activities.

        Each scenario is evaluated as a separate Temporal activity, providing:
        - Better visibility into individual scenario progress
        - Independent retries per scenario
        - Parallel execution across Temporal workers
        """
        from tfc.temporal.agent_prompt_optimiser.eval_activities import (
            serialize_evaluator_config,
            serialize_scenario,
            evaluate_scenarios_parallel,
        )

        logger.info(f"[EVALUATE_TEMPORAL] Running {len(inputs)} scenarios via Temporal")

        # Serialize evaluator config once
        evaluator_config = serialize_evaluator_config(
            eval_configs=self.user_eval_configs,
            issues=self.issues,
            use_synthetic=self.use_synthetic,
            simulator_model=self.simulator_model,
            customer_model=self.customer_model,
            max_parallel_evals=self.max_parallel_evals,
            use_issues=self.use_issues,
            use_evals=self.use_evals,
            use_dual_llm_sim=self._use_dual_llm_sim,
            is_inbound=self._is_inbound,
            initial_agent_prompt=self.initial_agent_prompt,
            organization=self.organization,
            workspace=self.workspace,
            eval_source=self.eval_source,
            actor_user_id=getattr(self, "actor_user_id", None),
        )

        # Serialize scenarios
        scenarios = []
        for input_data in inputs:
            agent_prompt = input_data.get("agent_prompt", "")
            scenarios.append(serialize_scenario(input_data, agent_prompt))

        # Run parallel evaluation via Temporal
        temporal_results = evaluate_scenarios_parallel(
            scenarios=scenarios,
            evaluator_config=evaluator_config,
            timeout_per_scenario=600,  # 10 min per scenario
        )

        # Convert to EvaluationResult objects
        results = []
        for tr in temporal_results:
            raise_if_evaluation_denied(tr)
            if tr.get("refused"):
                # Every eval of this scenario was refused unsent: not
                # measured, as on the local route, never scored as a zero.
                results.append(
                    self._scenario_not_measured(
                        tr["refused"].get("message", ""),
                        tr.get("agent_prompt", ""),
                        transcript=tr.get("transcript", ""),
                        not_measured=tr.get("not_measured"),
                    )
                )
                continue
            metadata = {
                "component_evals": tr.get("component_evals", {}),
                "input": tr.get("agent_prompt", ""),
                "output": tr.get("transcript", ""),
            }
            if tr.get("not_measured"):
                metadata["not_measured"] = tr["not_measured"]
            is_measured = tr.get("measured", True) is not False
            if not is_measured:
                metadata["not_measured_code"] = tr.get(
                    "not_measured_code", MODEL_CALL_FAILED
                )
            results.append(
                EvaluationResult(
                    score=tr.get("score", 0.0),
                    reason=tr.get("reason", ""),
                    metadata=metadata,
                    measured=is_measured,
                )
            )

        logger.info(f"[EVALUATE_TEMPORAL] Completed {len(results)} scenarios")
        return results

    def _run_evals_batch(
        self,
        transcript: str,
        agent_prompt: str,
        scenario: Dict[str, Any],
    ) -> tuple[list[float | None], list[str], list[BaseException | None]]:
        """
        Run all evaluations in parallel using ThreadPoolExecutor.

        Returns:
            Tuple of (scores, reasons, refusals) lists, one entry per eval
            config. An eval refused before anything was sent is not
            measured: its score is ``None``, its reason starts with
            "Not measured: ", and its refusal is kept so a caller with
            nothing measured can raise it. Other entries' refusal is ``None``.
        """
        eval_scores: list[float | None] = [None] * len(self.user_eval_configs)
        eval_reasons = ["Not evaluated"] * len(
            self.user_eval_configs
        )  # Default reasons
        eval_refusals: list[BaseException | None] = [None] * len(self.user_eval_configs)

        def run_single_eval(idx_config):
            idx, eval_config = idx_config
            try:
                score, reason = self._run_eval_with_config(
                    eval_config=eval_config,
                    transcript=transcript,
                    agent_prompt=agent_prompt,
                    scenario=scenario,
                )
                if score is not None:
                    logger.debug(
                        f"[BATCH] Eval {idx + 1} ({eval_config.name}): {score:.4f} - {reason[:100]}"
                    )
                else:
                    logger.debug(
                        "batch_eval_not_measured",
                        index=idx + 1,
                        eval_name=eval_config.name,
                        reason=reason[:100],
                    )
                return idx, score, reason, None
            except EvaluationDenied:
                raise
            except Exception as e:
                refused = input_too_large_refusal(e)
                if refused:
                    return idx, None, f"Not measured: {refused}", refused
                logger.error(
                    "Batch evaluation failed", index=idx, **error_log_fields(e)
                )
                reason = neutral_provider_error_reason(e, default="evaluation failed")
                return idx, None, reason, None

        with ThreadPoolExecutor(max_workers=self.max_parallel_evals) as executor:
            futures = {
                executor.submit(run_single_eval, (i, cfg)): i
                for i, cfg in enumerate(self.user_eval_configs)
            }

            for future in as_completed(futures):
                idx, score, reason, refused = future.result()
                eval_scores[idx] = score
                eval_reasons[idx] = reason
                eval_refusals[idx] = refused

        return eval_scores, eval_reasons, eval_refusals

    def _usage_step(
        self, eval_config, agent_prompt: str, scenario: dict[str, Any]
    ) -> UsageStep | None:
        """The step one eval of a scenario evaluates, so a retry of the scenario
        bills it once. None when no scenario activity runs it."""
        if self.usage_scope is None:
            return None
        return {
            "evaluated": (
                "prompt_optimiser_scenario",
                scenario.get("call_execution_id"),
                hashlib.sha256((agent_prompt or "").encode()).hexdigest(),
            ),
            "run": self.usage_scope,
            "evaluator": ("simulate_eval_config", eval_config.id),
        }

    def _run_eval_with_config(
        self, eval_config, transcript: str, agent_prompt: str, scenario: Dict[str, Any]
    ) -> tuple[float | None, str]:
        """
        Run a single evaluation using direct evaluation class instantiation.

        Returns:
            Tuple of (score, reason)
        """
        from model_hub.services.optimiser_eval_template import (
            model_for_optimiser_eval,
        )

        try:
            # The template every line below reads: the saved row as of its
            # version when building from saved versions, else the one held.
            optimiser_template = self._optimiser_eval_template(
                eval_config.eval_template
            )
            eval_template = optimiser_template.template

            logger.debug(f"[RUN_EVAL] Starting eval: {eval_template.name}")
            logger.debug(f"[RUN_EVAL] Eval config model: {eval_config.model}")
            logger.debug(f"[RUN_EVAL] Eval template model: {eval_template.model}")

            # 1. Identify the evaluation class
            # CHECK SKIP CONDITIONS
            # Condition 1: Output type is "choices" — skip only for labeled
            # (non-numeric) choices when NO choice_scores mapping is configured.
            # Numeric choices (e.g. ["0.0", "0.2", ..., "1.0"]) produce valid scores.
            # Labeled choices WITH choice_scores flow through score_eval_output.
            # Empty choices default to scorer mode in the evaluator.
            output_type = eval_template.config.get("output", "")
            if isinstance(output_type, str) and output_type.lower() == "choices":
                inner_config = eval_template.config.get("config", {})
                choices = (
                    inner_config.get("choices", [])
                    if isinstance(inner_config, dict)
                    else []
                )
                all_numeric = not choices or all(
                    isinstance(c, (int, float))
                    or (
                        isinstance(c, str)
                        and c.replace(".", "", 1).lstrip("-").isdigit()
                    )
                    for c in choices
                )
                has_choice_scores = bool(getattr(eval_template, "choice_scores", None))
                if not all_numeric and not has_choice_scores:
                    logger.info(
                        f"[RUN_EVAL] Skipping eval {eval_template.name} because output type is 'choices' with non-numeric values and no choice_scores"
                    )
                    return (0.5, "skipped_choices")

            # Condition 2: Specific audio evals
            if eval_template.name in ["audio_quality", "ASR/STT_accuracy"]:
                logger.info(
                    f"[RUN_EVAL] Skipping eval {eval_template.name} because it requires audio recording"
                )
                return (0.5, "skipped_audio")

            eval_type_id = eval_template.config.get("eval_type_id")

            # If not found, try to look up in evals_template
            if not eval_type_id:
                name_key = eval_template.name
                template_data = self.eval_lookup.get(name_key)
                if template_data:
                    eval_type_id = template_data.get("config", {}).get("eval_type_id")
                    # Also update required_keys if missing
                    if not eval_template.config.get("required_keys"):
                        eval_template.config["required_keys"] = template_data.get(
                            "config", {}
                        ).get("required_keys", [])

            if not eval_type_id:
                # Fallback: try converting snake_case to PascalCase
                name_key = eval_template.name or ""
                if "_" in name_key:
                    eval_type_id = "".join(x.title() for x in name_key.split("_"))
                else:
                    eval_type_id = name_key.title()

            logger.debug(f"[RUN_EVAL] Resolved eval_type_id: {eval_type_id}")

            # 2. Prepare arguments (mapping)
            mapping = eval_config.mapping.copy() if eval_config.mapping else {}
            updated_mapping = {}

            for key, value in mapping.items():
                if value == "transcript":
                    updated_mapping[key] = transcript
                elif value == "agent_prompt":
                    updated_mapping[key] = agent_prompt
                elif value == "persona":
                    updated_mapping[key] = scenario.get("persona", "")
                elif value == "situation":
                    updated_mapping[key] = scenario.get("situation", "")
                elif value == "outcome":
                    updated_mapping[key] = scenario.get("outcome", "")
                elif value in ["voice_recording", "stereo_recording"]:
                    # Voice and stereo recordings are audio recordings of transcripts,
                    # so we can pass the transcript text instead
                    updated_mapping[key] = transcript
                elif value in ["assistant_recording", "customer_recording"]:
                    # Individual channel recordings cannot be derived from transcript
                    updated_mapping[key] = None
                elif value in scenario:
                    updated_mapping[key] = scenario[value]
                else:
                    updated_mapping[key] = value

            # CHECK REQUIRED KEYS
            # If any required key is None, we should skip this evaluation
            required_keys = eval_template.config.get("required_keys", [])
            for req_key in required_keys:
                # Check if this required key is mapped to something that is None
                # We need to find which argument in run_kwargs corresponds to this required key
                # Usually required_keys match the argument names in run()
                if req_key in updated_mapping and updated_mapping[req_key] is None:
                    logger.warning(
                        f"[RUN_EVAL] Skipping eval {eval_template.name} because required key '{req_key}' is None (missing input)"
                    )
                    return (0.5, "skip_eval")  # Neutral score for skipped eval

            runner_error: Exception | None = None
            if self._should_use_eval_runner(eval_template):
                try:
                    from django.db import close_old_connections

                    close_old_connections()

                    eval_template_for_runner = self._resolve_eval_template_for_runner(
                        eval_template
                    )
                    if not eval_template_for_runner:
                        raise ValueError("eval_template_unresolvable_for_runner")

                    config = (
                        eval_config.config.copy()
                        if getattr(eval_config, "config", None)
                        else {}
                    )
                    # `run_eval_func` expects `config` to be a dict and `config["config"]` to be a dict.
                    # Exported execution_data may contain `{"config": None, ...}`.
                    if config.get("config") is None or not isinstance(
                        config.get("config"), dict
                    ):
                        config["config"] = {}
                    run_kwargs: dict[str, Any] = {}
                    if optimiser_template.built_from_row:
                        model = model_for_optimiser_eval(
                            binding_model=getattr(eval_config, "model", None),
                            template=eval_template,
                        )
                        run_kwargs["resolved_version"] = optimiser_template.version
                    else:
                        model = getattr(eval_config, "model", None) or getattr(
                            eval_template_for_runner, "model", None
                        )
                    usage_step = self._usage_step(eval_config, agent_prompt, scenario)
                    if usage_step is not None:
                        run_kwargs["usage_step"] = usage_step
                    from simulate.models.eval_config import resolve_eval_config_kb_id

                    kb_id = resolve_eval_config_kb_id(eval_config)
                    error_localizer = bool(
                        getattr(eval_config, "error_localizer", False)
                    )

                    # The evaluator the runner built, to read what it applied.
                    evaluators_run: list[Any] = []

                    eval_result = run_eval_func(
                        config=config,
                        mappings=updated_mapping,
                        template=eval_template_for_runner,
                        org=self.organization,
                        model=model,
                        kb_id=kb_id,
                        error_localizer=error_localizer,
                        workspace=self.workspace,
                        source=self.eval_source,
                        actor_user_id=getattr(self, "actor_user_id", None),
                        on_evaluator=evaluators_run.append,
                        **run_kwargs,
                    )

                    if isinstance(eval_result, dict):
                        scoring_template = _ScoringTemplate(eval_template)
                        score = score_eval_output(
                            eval_result.get("output"),
                            scoring_template,
                            default_score=0.5,
                        )
                        reason = eval_result.get("reason") or ""

                        score = _reverse_score(
                            score,
                            eval_template,
                            scoring_template,
                            evaluator_reverses=any(
                                _evaluator_reverses(instance)
                                for instance in evaluators_run
                            ),
                        )

                        return score, reason

                    # run_eval_func sometimes returns an error string
                    if isinstance(eval_result, str):
                        return None, "evaluation failed"

                    return None, "Unknown eval result format"
                except EvaluationDenied:
                    raise
                except Exception as e:
                    # The direct eval would only run the refused eval again.
                    if input_too_large_refusal(e):
                        raise
                    runner_error = e
                    logger.warning(
                        "EvalRunner failed, falling back to direct evaluation",
                        **error_log_fields(e),
                    )

            # try creating a manual instance of evaluation if invalid workspace org object
            import agentic_eval.core_evals.fi_evals as fi_evals

            eval_class = getattr(fi_evals, eval_type_id, None)

            if not eval_class:
                logger.warning(
                    f"[RUN_EVAL] Could not find evaluation class for {eval_type_id} (name: {eval_template.name})"
                )
                if runner_error is not None:
                    # The eval call failed and has no direct fallback: unscored.
                    return None, neutral_provider_error_reason(
                        runner_error, default="evaluation failed"
                    )
                return (0.5, "no eval found")

            logger.debug(f"[RUN_EVAL] Using eval class: {eval_class.__name__}")

            # 3. Instantiate and run
            # Most eval classes take config in __init__ and arguments in run()
            # We must pass the FULL template config to the evaluator, especially for LlmEvaluator
            config = eval_template.config.copy() if eval_template.config else {}

            # Merge with user config if any (though usually empty for these)
            if eval_config.config:
                config.update(eval_config.config)

            # Pass the model name as-is; downstream eval classes resolve it
            # via ModelConfigs and route through the Turing API internally.
            if optimiser_template.built_from_row:
                model_name = model_for_optimiser_eval(
                    binding_model=eval_config.model, template=eval_template
                )
            else:
                model_name = eval_config.model or eval_template.model
            if model_name:
                config["model"] = model_name
            logger.debug(
                f"[RUN_EVAL] Using model: {model_name} eval_type={eval_type_id}"
            )

            logger.debug(f"[RUN_EVAL] Config keys: {list(config.keys())}")
            logger.debug(f"[RUN_EVAL] Run kwargs keys: {list(updated_mapping.keys())}")

            # An ordinary evaluator is never given a decision model.
            from evaluations.engine.instance import refuse_decision_model

            refuse_decision_model(config.get("model"))

            # A stored config never sets who an agent evaluator's tools run as.
            for identity_key in ("user_id", "organization_id", "workspace_id"):
                config.pop(identity_key, None)
            if eval_type_id == "AgentEvaluator":
                organization = getattr(self, "organization", None)
                workspace = getattr(self, "workspace", None)
                actor_user_id = getattr(self, "actor_user_id", None)
                if organization is not None:
                    config["organization_id"] = str(organization.id)
                if workspace is not None:
                    config["workspace_id"] = str(workspace.id)
                if actor_user_id is not None:
                    config["user_id"] = actor_user_id

            # Some evals expect specific config keys
            try:
                eval_instance = eval_class(**config)
            except TypeError as te:
                logger.debug(
                    "Eval config initialization failed", **error_log_fields(te)
                )
                # Fallback for classes that don't take **config
                eval_instance = eval_class()

            # Run the evaluation
            logger.debug(f"[RUN_EVAL] Running evaluation...")
            result = eval_instance.run(**updated_mapping)
            score, reason = self._extract_score_from_eval_result(result, eval_template)

            # Apply reverse_output if configured
            # For evals that detect "bad things" (e.g., answer_refusal, prompt_injection),
            # reverse_output=True means: 0.0 = didn't find bad thing = good = should be 1.0
            # An evaluator that applies reverse_output itself has already
            # reversed its Pass/Fail verdict.
            score = _reverse_score(
                score,
                eval_template,
                _ScoringTemplate(eval_template),
                evaluator_reverses=_evaluator_reverses(eval_instance),
            )

            return score, reason

        except EvaluationDenied:
            raise
        except Exception as e:
            if input_too_large_refusal(e):
                raise
            logger.error("Evaluation with config failed", **error_log_fields(e))
            return None, neutral_provider_error_reason(e, default="evaluation failed")

    def _evaluate_against_issues_batch(
        self, agent_prompt: str, transcript: str
    ) -> float:
        """
        Evaluate prompt and transcript against known issues in parallel.

        Issues format from SimulationAnalysisAgent:
        {
            "heading": "...",
            "priority": "high|medium|low",
            "recommendation": "...",
            "breaking_points": ["issue 1", "issue 2"],
            "cluster_ids": [0, 1]
        }
        """

        if not self.issues:
            return 0.5

        llm = LLM(
            model_name="gemini-3.7-flash",
            max_tokens=100,
            provider="vertex_ai",
            temperature=0.4,
        )

        def evaluate_single_issue(issue: dict[str, Any]) -> float | None:
            """Evaluate a single issue; ``None`` when the judge gave no score."""
            # Extract issue details
            heading = issue.get("heading", "")
            recommendation = issue.get("recommendation", "")
            breaking_points = issue.get("breaking_points", [])
            priority = issue.get("priority", "medium")

            # Build issue description
            if breaking_points:
                bp_text = "\n".join(f"- {bp}" for bp in breaking_points)
                issue_desc = f"Issue: {heading}\nBreaking Points:\n{bp_text}\nRecommendation: {recommendation}"
            else:
                issue_desc = (
                    str(issue)
                    if isinstance(issue, str)
                    else f"Issue: {heading or recommendation}"
                )

            prompt_text = f"""Evaluate if this agent prompt and conversation avoids the following issue.

ISSUE TO AVOID:
{issue_desc}

AGENT PROMPT:
{agent_prompt}

CONVERSATION:
{transcript}

Score the conversation:
- 1.0 = Issue is fully addressed/avoided, behavior is correct
- 0.7 = Mostly addressed but minor concerns
- 0.5 = Partially addressed
- 0.3 = Issue is present but not severe
- 0.0 = Issue is clearly present and severe

Return ONLY a number between 0.0 and 1.0."""

            try:
                response = llm._get_completion_content(
                    messages=[{"role": "user", "content": prompt_text}],
                )
                # Extract score from response
                score_str = "".join(
                    c for c in response.strip() if c.isdigit() or c == "."
                )
                score = float(score_str)  # empty/garbled output raises
                return max(0.0, min(1.0, score))
            except Exception as e:
                logger.warning("issue_evaluation_unscored", **error_log_fields(e))
                return None

        # Build weighted issues (high priority = more weight)
        priority_weights = {"high": 1.5, "medium": 1.0, "low": 0.7}

        scores = []
        weights: List[float] = []

        with ThreadPoolExecutor(max_workers=self.max_parallel_evals) as executor:
            future_to_issue = {
                executor.submit(evaluate_single_issue, issue): issue
                for issue in self.issues
            }

            for future in as_completed(future_to_issue):
                issue = future_to_issue[future]
                try:
                    score = future.result()
                    if score is None:  # unscored: left out, not counted as 0.5
                        continue
                    weight = priority_weights.get(issue.get("priority", "medium"), 1.0)
                    scores.append(score)
                    weights.append(weight)
                except Exception as e:
                    logger.error("Issue evaluation failed", **error_log_fields(e))

        # Weighted average
        if not scores:
            raise RuntimeError(
                f"Issue judge failed for all {len(self.issues)} issues; no score"
            )

        total_weight = sum(weights)
        weighted_sum = sum(s * w for s, w in zip(scores, weights))
        return weighted_sum / total_weight if total_weight > 0 else 0.5

    def _evaluate_against_issues(self, agent_prompt: str) -> float:
        """Legacy: Fast evaluation of prompt only (deprecated, use _evaluate_against_issues_batch)."""
        return self._evaluate_against_issues_batch(agent_prompt, "")

    def _run_synthetic_simulation(
        self, agent_prompt: str, scenario: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Run 2-LLM text simulation using TranscriptSimulator.

        If issues are configured, they will be passed to the simulator to create
        challenging scenarios that test whether the agent handles known weaknesses.
        """
        customer_system_prompt = scenario.get("customer_system_prompt")
        transcript = self.simulator.run_simulation(
            agent_system_prompt=agent_prompt,
            scenario=scenario,
            customer_system_prompt=customer_system_prompt,
            max_turns=np.random.choice(np.arange(10, 20, 2)).item(),
            issues=self.issues,  # Pass issues to create challenging scenarios
        )

        return {
            "transcript": transcript,
            "voice_recording": None,
            "assistant_recording": None,
            "customer_recording": None,
            "stereo_recording": None,
        }

    def _run_real_simulation(
        self, agent_prompt: str, scenario: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Run actual voice simulation - integrate with voice infrastructure
        """
        # TODO: Integrate with actual voice simulation system (VAPI/Retell/etc)
        raise NotImplementedError("Real voice simulation integration needed")


class SimulationDataMapper(BasicDataMapper):
    """
    Maps scenario data to the format needed by SimulationEvaluator or DirectEvaluator.
    """

    def __init__(self):
        pass

    def map(
        self,
        generated_output: str,  # The agent_prompt from generator
        ground_truth_example: Dict[str, Any],  # The scenario dict
    ) -> Dict[str, Any]:
        """Transform data for the evaluator."""
        # Start with all data from the ground truth
        result = ground_truth_example.copy()

        # Add specific fields needed for evaluation
        result.update(
            {
                "agent_prompt": generated_output,
                "persona": ground_truth_example.get("persona", ""),
                "situation": ground_truth_example.get("situation", ""),
                "expected_outcome": ground_truth_example.get("outcome", ""),
                "customer_system_prompt": ground_truth_example.get(
                    "customer_system_prompt"
                ),
                "existing_transcript": ground_truth_example.get("existing_transcript"),
                # For direct evaluation (dataset optimization): include input data
                "input": ground_truth_example.get("input", {}),
            }
        )
        return result


class FixYourAgent:
    """
    Main agent for offline prompt optimization.

    Usage:
        agent = FixYourAgent()
        result = agent.optimize(
            initial_agent_prompt="You are a helpful agent...",
            scenarios=[...],
            eval_configs=[...],
            optimizer_type="random_search",
            num_variations=3
        )
    """

    def __init__(self):
        """Initialize the FixYourAgent."""
        pass

    def optimize(
        self,
        initial_agent_prompt: str,
        scenarios: List[Dict[str, Any]],
        eval_configs: Optional[List[Any]] = None,
        issues: Optional[List[Dict[str, Any]]] = None,
        optimizer_type: str = "random_search",
        optimizer_config: Optional[Dict[str, Any]] = None,
        use_synthetic: bool = True,
        optimization_model: str = "vertex_ai/gemini-3.7-flash",
        api_key: str | dict | None = None,
        use_issues: bool = True,
        use_evals: bool = True,
        is_inbound: bool = True,
        use_dual_llm_sim: bool = False,
        agent_optimiser_run_steps: List[Dict] = None,
        organization: Optional[Any] = None,
        workspace: Optional[Any] = None,
        eval_source: str = "fix_your_agent",
        resume_state: Optional[Dict[str, Any]] = None,
        max_new_trials: Optional[int] = None,
        skip_baseline: bool = False,
        on_trial_callback: Optional[OnTrialCallback] = None,
        use_temporal_evaluation: bool = False,
        use_direct_evaluation: bool = False,
        execution_model: str = "gpt-4o",
        api_key_provider: str | None = None,
        execution_api_key: str | dict | None = None,
        execution_api_key_provider: str | None = None,
        actor_user_id: str | None = None,
    ) -> OptimizationResult:
        """
        Optimize an agent definition prompt.

        Args:
            initial_agent_prompt: The starting agent prompt to optimize
            scenarios: List of dicts with keys: persona, situation, outcome
            eval_configs: List of SimulateEvalConfig instances (used if issues not provided or use_issues_only=False)
            issues: List of known issues from SimulationAnalysisAgent (primary evaluation method)
            optimizer_type: One of: random_search, gepa, protegi, bayesian, metaprompt, promptwizard
            optimizer_config: Dict
            use_synthetic: Whether to use synthetic (LLM) simulation
            optimization_model: Model to use for optimization (e.g., "vertex_ai/gemini-3.7-flash")
            use_issues_only: use agent_level issues
            organization: Organization instance for evaluation context
            workspace: Workspace instance for evaluation context
            eval_source: Usage logging source string (used when organization is set)

        Returns:
            OptimizationResult with the best prompt and optimization history
        """
        if not api_key:
            raise ValueError(
                "No API key provided for the optimization model; refusing to run "
                "the optimiser on environment credentials."
            )

        # Refuse credentials the optimizer's model calls can't use before any
        # baseline or optimizer model call is made.
        check_optimizer_credentials(
            optimizer_type,
            optimization_model,
            optimizer_config,
            api_key,
            api_key_provider,
        )

        # A missing optional package fails here, before the baseline spends tokens.
        if optimizer_type == "bayesian":
            BayesianSearchOptimizer.ensure_dependencies()
        elif optimizer_type == "gepa":
            GEPAOptimizer.ensure_dependencies()

        # Copy, so the credential added below never lands in the caller's
        # (possibly persisted) configuration dict.
        optimizer_config = dict(optimizer_config or {})

        # logger.info("=" * 80)
        # logger.info("STARTING AGENT PROMPT OPTIMIZATION")
        logger.info(f"Initial prompt: {initial_agent_prompt[:100]}...")
        logger.info(f"Scenarios: {len(scenarios)}")
        logger.info(f"Issues: {len(issues) if issues else 0}")
        logger.info(f"Eval configs: {len(eval_configs) if eval_configs else 0}")
        logger.info(f"Optimizer: {optimizer_type}")
        logger.info(f"Use issues: {use_issues}, Use evals: {use_evals}")
        logger.info(f"Optimizer config: {optimizer_config}")
        # logger.info("=" * 80)

        # Step 1: Onboard/initializing - Mark as running
        update_agent_optimiser_run_step(agent_optimiser_run_steps, 1, status="running")

        # Sample scenarios: 10% of total, min 5, max 10
        total_scenarios = len(scenarios)
        sample_size = max(5, min(10, int(total_scenarios * 0.1)))
        sample_size = min(
            sample_size, total_scenarios
        )  # Don't exceed available scenarios

        if total_scenarios > sample_size:
            sampled_scenarios = random.sample(scenarios, sample_size)
            logger.info(
                f"Sampled {sample_size} scenarios from {total_scenarios} total "
                f"(10% with min=5, max=10)"
            )
        else:
            sampled_scenarios = scenarios
            logger.info(
                f"Using all {total_scenarios} scenarios (below sampling threshold)"
            )

        # 1. Prepare dataset from sampled scenarios
        dataset = []
        for i, scenario in enumerate(sampled_scenarios):
            # Use _original_row_data as base to include all extra columns
            item = scenario.get("_original_row_data", {}).copy()

            # Update with standard keys ensuring they take precedence
            item.update(
                {
                    "call_execution_id": scenario.get("call_execution_id", ""),
                    "persona": scenario.get("persona", ""),
                    "situation": scenario.get("situation", ""),
                    "outcome": scenario.get("outcome", ""),
                    # Pass these separately for evaluator use, but NOT for prompt optimization
                    "customer_system_prompt": scenario.get("customer_system_prompt"),
                    "existing_transcript": scenario.get("existing_transcript"),
                    # For direct evaluation (dataset optimization): include input data
                    "input": scenario.get("input", {}),
                }
            )

            dataset.append(item)

        # 2. Create the custom evaluator
        if use_direct_evaluation:
            # Use DirectEvaluator for single input/output evaluation (no conversation simulation)
            from .direct_evaluator import DirectEvaluator

            from ee.agent_opt.utils.template_variables import (
                extract_template_variables,
            )

            template_vars = extract_template_variables(initial_agent_prompt)

            resolved_exec_api_key = execution_api_key
            resolved_exec_provider = execution_api_key_provider
            if resolved_exec_api_key is None:
                if organization is not None:
                    from simulate.utils.llm import get_credentials_for_model

                    resolved_exec_api_key, resolved_exec_provider = (
                        get_credentials_for_model(
                            model_name=execution_model,
                            organization_id=organization.id,
                            workspace_id=workspace.id if workspace else None,
                        )
                    )
                elif execution_model == optimization_model:
                    resolved_exec_api_key = api_key
                    resolved_exec_provider = api_key_provider

            evaluator = DirectEvaluator(
                user_eval_configs=eval_configs,
                execution_model=execution_model,
                initial_agent_prompt=initial_agent_prompt,
                organization=organization,
                workspace=workspace,
                eval_source=eval_source,
                template_variables=template_vars if template_vars else None,
                max_parallel_evals=sample_size,
                api_key=resolved_exec_api_key,
                api_key_provider=resolved_exec_provider,
                actor_user_id=actor_user_id,
            )
        else:
            # Use SimulationEvaluator for multi-turn conversation simulation
            evaluator = SimulationEvaluator(
                user_eval_configs=eval_configs,
                issues=issues,
                use_synthetic=use_synthetic,
                use_issues=use_issues,
                use_evals=use_evals,
                use_dual_llm_sim=use_dual_llm_sim,
                initial_agent_prompt=initial_agent_prompt,  # Track for existing_transcript logic
                is_inbound=is_inbound,
                organization=organization,
                workspace=workspace,
                eval_source=eval_source,
                use_temporal_evaluation=use_temporal_evaluation,
                actor_user_id=actor_user_id,
            )

        # 3. Create the data mapper
        data_mapper = SimulationDataMapper()

        # 4. Initialize Generators

        generator = LiteLLMGenerator(
            model=optimization_model,
            prompt_template=initial_agent_prompt,
        )
        teacher_generator = LiteLLMGenerator(
            model=optimization_model,
            prompt_template="{prompt}",
        )

        # 5. Initialize the optimizer based on type
        if optimizer_type == "random_search":
            optimizer = RandomSearchOptimizer(
                generator=generator,
                teacher_model=teacher_model_for(optimizer_config, optimization_model),
                num_variations=optimizer_config.get("num_variations", 3),
            )
        elif optimizer_type == "gepa":
            optimizer = GEPAOptimizer(
                reflection_model=reflection_model_for(
                    optimizer_config, optimization_model
                ),
                generator_model=optimizer_config.get(
                    "generator_model", optimization_model
                ),
            )
        elif optimizer_type == "protegi":
            optimizer = ProTeGi(
                teacher_generator=teacher_generator,
                beam_size=optimizer_config.get("beam_size", 3),
                num_gradients=optimizer_config.get("num_gradients", 4),
                errors_per_gradient=optimizer_config.get("errors_per_gradient", 4),
                prompts_per_gradient=optimizer_config.get("prompts_per_gradient", 1),
            )
        elif optimizer_type == "bayesian":
            optimizer = BayesianSearchOptimizer(
                teacher_model_name=teacher_model_for(
                    optimizer_config, optimization_model
                ),
                min_examples=optimizer_config.get("min_examples", 2),
                max_examples=optimizer_config.get("max_examples", 4),
                n_trials=optimizer_config.get("n_trials", 10),
            )
        elif optimizer_type == "metaprompt":
            optimizer = MetaPromptOptimizer(teacher_generator=teacher_generator)
        elif optimizer_type == "promptwizard":
            optimizer = PromptWizardOptimizer(
                teacher_generator=teacher_generator,
                mutate_rounds=optimizer_config.get("mutate_rounds", 3),
                refine_iterations=optimizer_config.get("refine_iterations", 2),
                beam_size=optimizer_config.get("beam_size", 1),
            )
        else:
            raise ValueError(
                f"Unknown optimizer type: {optimizer_type}. "
                f"Choose from: random_search, gepa, protegi, bayesian, metaprompt, promptwizard"
            )

        # 5.5 Run Baseline Evaluation (skip if resuming)
        # Step 1: Complete
        update_agent_optimiser_run_step(
            agent_optimiser_run_steps, 1, status="completed"
        )

        baseline_history = None
        if not skip_baseline:
            # Step 2: Baseline - Mark as running
            update_agent_optimiser_run_step(
                agent_optimiser_run_steps, 2, status="running"
            )

            logger.info("Running baseline evaluation on initial prompt...")
            baseline_inputs = [
                data_mapper.map(initial_agent_prompt, example) for example in dataset
            ]

            try:
                baseline_results_list = evaluator.evaluate(baseline_inputs)
                _stop_if_nothing_measured(baseline_results_list)

                # Convert list of results to dict keyed by call_execution_id
                baseline_results_dict = {}
                for res, example in zip(baseline_results_list, dataset):
                    call_id = example.get("call_execution_id", "unknown")
                    baseline_results_dict[call_id] = res

                baseline_avg_score = average_score(baseline_results_list)

                baseline_history = IterationHistory(
                    prompt=initial_agent_prompt,
                    average_score=baseline_avg_score,
                    individual_results=baseline_results_dict,
                )

                logger.info(f"Baseline score: {baseline_avg_score:.4f}")

                # Call callback to persist baseline immediately
                if on_trial_callback and baseline_history:
                    on_trial_callback(
                        trial_data=baseline_history.dict(),
                        trial_number=0,
                        stepper_state={},  # No optimizer state yet for baseline
                        is_baseline=True,
                    )

                # Step 2: Complete
                update_agent_optimiser_run_step(
                    agent_optimiser_run_steps, 2, status="completed"
                )

            except EvaluationDenied as denial:
                update_agent_optimiser_run_step(
                    agent_optimiser_run_steps, 2, status="failed", error=str(denial)
                )
                logger.warning("baseline_evaluation_denied", code=denial.code)
                raise
            except ExecutionModelCallFailed as failed:
                # Raised, not replaced by an empty baseline: the activity
                # retries the run.
                update_agent_optimiser_run_step(
                    agent_optimiser_run_steps, 2, status="failed", error=str(failed)
                )
                logger.warning("baseline_model_calls_failed", code=failed.code)
                raise
            except Exception as e:
                reason = neutral_provider_error_reason(
                    e, default="baseline evaluation failed"
                )
                logger.error("Baseline evaluation failed", **error_log_fields(e))
                # Step 2: Failed
                update_agent_optimiser_run_step(
                    agent_optimiser_run_steps, 2, status="failed", error=reason
                )
                # Create a dummy baseline if it fails
                baseline_history = IterationHistory(
                    prompt=initial_agent_prompt,
                    average_score=0.0,
                    individual_results={},
                )
        else:
            logger.info("Skipping baseline evaluation (resume mode)")
            # Mark step 2 as completed since we're skipping
            update_agent_optimiser_run_step(
                agent_optimiser_run_steps,
                2,
                status="completed",
                description="Baseline skipped (resuming)",
            )

        # 6. Run optimization
        logger.info(f"Starting optimization with {optimizer_type}...")

        update_agent_optimiser_run_step(
            agent_optimiser_run_steps,
            3,
            status="running",
            name=f"Running {optimizer_type} Optimizer...",
        )

        if api_key:
            # Every optimizer gets the provider the credentials were saved
            # for, so each of its model calls maps them by that provider.
            optimizer_config["api_key"] = api_key
            optimizer_config["api_key_provider"] = api_key_provider

        try:
            extra_resume_kwargs = {}
            if optimizer_type == "random_search":
                extra_resume_kwargs = {
                    "resume_state": (resume_state or {}).get("optimizer_state"),
                    "max_new_trials": max_new_trials,
                }
            elif optimizer_type == "metaprompt":
                extra_resume_kwargs = {
                    "resume_state": (resume_state or {}).get("optimizer_state"),
                    "max_new_rounds": max_new_trials,
                }
            elif optimizer_type == "bayesian":
                extra_resume_kwargs = {
                    "resume_state": (resume_state or {}).get("optimizer_state"),
                    "max_new_trials": max_new_trials,
                }
            elif optimizer_type == "protegi":
                extra_resume_kwargs = {
                    "resume_state": (resume_state or {}).get("optimizer_state"),
                    "max_new_rounds": max_new_trials,
                }
            elif optimizer_type == "promptwizard":
                extra_resume_kwargs = {
                    "resume_state": (resume_state or {}).get("optimizer_state"),
                    "max_new_iterations": max_new_trials,
                }
            elif optimizer_type == "gepa":
                extra_resume_kwargs = {
                    "resume_state": (resume_state or {}).get("optimizer_state"),
                    "max_new_metric_calls": max_new_trials,
                }

            result = optimizer.optimize(
                evaluator=evaluator,
                data_mapper=data_mapper,
                dataset=dataset,
                initial_prompts=[initial_agent_prompt],
                agent_optimiser_run_steps=agent_optimiser_run_steps,
                on_trial_callback=on_trial_callback,
                **optimizer_config,
                **extra_resume_kwargs,
            )

            # Prepend baseline history only if we ran it
            if baseline_history is not None:
                result.history.insert(0, baseline_history)

            # Step 3: Complete
            update_agent_optimiser_run_step(
                agent_optimiser_run_steps, 3, status="completed"
            )

        except EvaluationDenied as denial:
            update_agent_optimiser_run_step(
                agent_optimiser_run_steps, 3, status="failed", error=str(denial)
            )
            logger.warning("optimization_evaluation_denied", code=denial.code)
            raise
        except Exception as exc:  # noqa: BLE001 - top-level run boundary
            reason = neutral_provider_error_reason(exc, default="optimization failed")
            logger.error(
                "Optimization failed",
                optimizer_type=optimizer_type,
                **error_log_fields(exc),
            )
            # Step 3: Failed
            update_agent_optimiser_run_step(
                agent_optimiser_run_steps, 3, status="failed", error=reason
            )
            if isinstance(exc, ImportError) and is_missing_prompt_opt(exc):
                # Our own text, or Python's; it names the package to install.
                raise
            raise RuntimeError(
                f"[FixYourAgent] Optimization failed for {optimizer_type}: {reason}"
            ) from None

        # logger.info(f"Best score: {result.final_score:.4f}")
        # logger.info(
        #     f"Best prompt: {result.best_generator.get_prompt_template()[:200]}..."
        # )

        # Calculate best_index
        # Step 4: Finalizing - Mark as running
        update_agent_optimiser_run_step(agent_optimiser_run_steps, 4, status="running")

        best_score = -1
        best_idx = 0
        for i, hist in enumerate(result.history):
            if hist.average_score > best_score:
                best_score = hist.average_score
                best_idx = i

        result.best_index = best_idx

        # Final safety net: repair best_prompt if template variables are missing
        # This catches any case where the optimizer stored an un-repaired candidate
        from ee.agent_opt.utils.template_variables import (
            extract_template_variables as _extract_tv,
            validate_template_variables,
            repair_template_variables,
        )

        template_vars_final = (
            _extract_tv(initial_agent_prompt) if initial_agent_prompt else set()
        )
        if template_vars_final and result.best_prompt:
            is_valid, _ = validate_template_variables(
                initial_agent_prompt, result.best_prompt, template_vars_final
            )
            if not is_valid:
                logger.warning(
                    "Final best_prompt missing template vars, repairing",
                    best_prompt_preview=result.best_prompt[:200],
                )
                result.best_prompt = repair_template_variables(
                    candidate_prompt=result.best_prompt,
                    original_prompt=initial_agent_prompt,
                    required_variables=template_vars_final,
                )

        # Step 4: Complete
        update_agent_optimiser_run_step(
            agent_optimiser_run_steps, 4, status="completed"
        )

        return result

    def optimize_from_execution(
        self,
        execution_data: Dict[str, Any],
        optimizer_type: str = "random_search",
        optimization_model: str = "vertex_ai/gemini-3.7-flash",
        use_synthetic: bool = True,
        use_issues: bool = True,
        use_evals: bool = True,
        api_key: str | dict | None = None,
        issues: Optional[List[Dict[str, Any]]] = None,
        optimizer_config: Optional[Dict[str, Any]] = None,
        use_dual_llm_sim: bool = True,
        agent_optimiser_run_steps: List[Dict] = None,
        organization: Optional[Any] = None,
        workspace: Optional[Any] = None,
        eval_source: str = "fix_your_agent",
        resume_state: Optional[Dict[str, Any]] = None,
        max_new_trials: Optional[int] = None,
        scenario_manifest: Optional[list[str]] = None,
        skip_baseline: bool = False,
        on_trial_callback: Optional[OnTrialCallback] = None,
        use_temporal_evaluation: bool = False,
        use_direct_evaluation: bool = False,
        execution_model: str = "gpt-4o",
        api_key_provider: str | None = None,
        execution_api_key: str | dict | None = None,
        execution_api_key_provider: str | None = None,
        actor_user_id: str | None = None,
    ) -> OptimizationResult:
        """
        Optimize an agent based on a previous test execution.

        Args:
            execution_data: The full test execution data dict
            optimizer_type: Which optimizer to use
            use_synthetic: Whether to use synthetic simulation
            organization: Organization instance
            workspace: Workspace instance
            **optimizer_kwargs: Additional optimizer args

        Returns:
            OptimizationResult
        """
        # 1. Extract initial agent prompt
        agent_def = execution_data.get("agent_definition_prompt", {})
        initial_agent_prompt = agent_def.get("description", "")
        is_inbound = agent_def.get("inbound", True)

        # 2. Extract scenarios and customer prompts
        scenarios = []
        call_executions = execution_data.get("call_executions", [])

        # Fallback: if initial_agent_prompt is empty, try to get from first call_execution
        if not initial_agent_prompt and call_executions:
            initial_agent_prompt = call_executions[0].get("initial_agent_prompt", "")
            if initial_agent_prompt:
                logger.info(
                    "Extracted initial_agent_prompt from first call_execution",
                    prompt_len=len(initial_agent_prompt),
                )

        if not initial_agent_prompt:
            logger.warning(
                "No agent description found in execution data, using empty string. "
                "Optimization will not work correctly without an initial prompt."
            )
        if scenario_manifest:
            manifest_set = {str(cid) for cid in scenario_manifest}
            call_map = {str(c.get("call_execution_id")): c for c in call_executions}
            call_executions = [
                call_map[cid] for cid in scenario_manifest if cid in call_map
            ]
            # Append any missing manifest ids? Keep only existing.

        # We also need to extract eval configs from the first call execution
        from model_hub.services.optimiser_eval_template import stored_binding_model

        eval_configs = []
        if call_executions:
            first_call = call_executions[0]
            for eval_data in first_call.get("evaluations", []):
                try:
                    # Handle potential nested config structure
                    raw_config = eval_data.get("config") or {}
                    if (
                        isinstance(raw_config, dict)
                        and "config" in raw_config
                        and isinstance(raw_config["config"], dict)
                    ):
                        flat_config = raw_config["config"]
                    else:
                        flat_config = raw_config

                    # Create EvalTemplate instance (not saved to DB)
                    eval_template = EvalTemplate(
                        id=eval_data.get("eval_template_id"),
                        name=eval_data.get("eval_template_name"),
                        description=eval_data.get("description"),
                        criteria=eval_data.get("criteria"),
                        eval_tags=eval_data.get("eval_tags", []),
                        config=eval_data.get("template_config")
                        or {
                            "output": eval_data.get("output_type"),
                            "required_keys": eval_data.get("required_keys"),
                            "eval_type_id": eval_data.get("eval_type_id"),
                        },
                        model=eval_data.get("model"),
                        output_type_normalized=eval_data.get("output_type_normalized"),
                        choice_scores=eval_data.get("choice_scores"),
                        pass_threshold=eval_data.get("pass_threshold"),
                    )

                    # Create SimulateEvalConfig instance (not saved to DB)
                    config = SimulateEvalConfig(
                        id=eval_data.get("eval_config_id"),
                        name=eval_data.get("eval_name"),
                        mapping=eval_data.get("mapping"),
                        config=flat_config,
                        # The binding's own model when building from saved
                        # versions; else the stored model, as before.
                        model=stored_binding_model(eval_data),
                        eval_template=eval_template,
                    )
                    eval_configs.append(config)
                except Exception as e:
                    logger.warning(
                        "Failed to reconstruct eval config", **error_log_fields(e)
                    )

        for call in call_executions:
            # Extract customer system prompt and build full transcript
            customer_system_prompt = None
            transcript_parts = []

            for transcript in call.get("transcripts", []):
                speaker_role = transcript.get("speaker_role", "")
                content = transcript.get("content", "")

                if speaker_role == "system":
                    customer_system_prompt = content
                elif speaker_role in ["agent", "assistant"]:
                    transcript_parts.append(f"Agent: {content}")
                elif speaker_role in ["customer", "user"]:
                    transcript_parts.append(f"Customer: {content}")

            # Build full transcript from conversation
            existing_transcript = (
                "\n".join(transcript_parts) if transcript_parts else None
            )

            # Extract scenario data
            scenario_data = call.get("scenario_data", {})
            row_data = scenario_data.get("row_data", {})
            call_execution_id = call.get("call_execution_id")

            # For dataset optimization: capture the input dict directly
            # This contains the column values from the dataset row
            input_data = call.get("input", {})

            scenario = {
                "call_execution_id": call_execution_id,
                "persona": row_data.get("persona", ""),
                "situation": row_data.get("situation", ""),
                "outcome": row_data.get("outcome", ""),
                "customer_system_prompt": customer_system_prompt,
                "existing_transcript": existing_transcript,  # Pass existing transcript
                "_original_row_data": row_data,
                "input": input_data,  # For direct evaluation (dataset optimization)
            }
            scenarios.append(scenario)

        # 3. Run optimization
        return self.optimize(
            initial_agent_prompt=initial_agent_prompt,
            scenarios=scenarios,
            eval_configs=eval_configs,
            optimizer_type=optimizer_type,
            optimization_model=optimization_model,
            use_synthetic=use_synthetic,
            issues=issues,
            use_issues=use_issues,
            use_evals=use_evals,
            api_key=api_key,
            optimizer_config=optimizer_config,
            is_inbound=is_inbound,
            use_dual_llm_sim=use_dual_llm_sim,
            agent_optimiser_run_steps=agent_optimiser_run_steps,
            organization=organization,
            workspace=workspace,
            eval_source=eval_source,
            resume_state=resume_state,
            max_new_trials=max_new_trials,
            skip_baseline=skip_baseline,
            on_trial_callback=on_trial_callback,
            use_temporal_evaluation=use_temporal_evaluation,
            use_direct_evaluation=use_direct_evaluation,
            execution_model=execution_model,
            api_key_provider=api_key_provider,
            execution_api_key=execution_api_key,
            execution_api_key_provider=execution_api_key_provider,
            actor_user_id=actor_user_id,
        )
