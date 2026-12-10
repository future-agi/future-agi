"""
Direct evaluator for single input/output evaluation.
Uses existing eval system via run_eval_func().

This evaluator is designed for dataset optimization where we want:
- prompt_template + input_variables → LLM call → output → eval metrics → score

No multi-turn conversation simulation is performed.
"""

import asyncio
import threading
from typing import Any

import structlog

from ee.agent_opt.types import EvaluationResult
from ee.agent_opt.utils.template_variables import (
    repair_template_variables,
    validate_jinja_template,
    validate_template_variables,
)
from evaluations.run_settings import run_settings
from model_hub.services import credit_ledger_port
from model_hub.utils.scoring import score_eval_output
from tfc.utils.evaluation_denials import EvaluationDenied

logger = structlog.get_logger(__name__)


class DirectInferenceError(RuntimeError):
    """Inference failed; there is no model output to score or persist."""


def _is_denial(exc: BaseException) -> bool:
    """A policy refusal (rate, budget, usage) or a credit refusal: the run stops.

    It is never scored as 0.0 and the next input or evaluator is not run.
    """
    if isinstance(exc, EvaluationDenied):
        return True
    return credit_ledger_port.is_terminal_refusal(exc)


def _run_async(coro):
    """Run a coroutine from sync context, handling the case where an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        running = False
    else:
        running = True
    # Outside the except block, so an error the coroutine raises does not
    # carry the "no running event loop" lookup as its context.
    if not running:
        return asyncio.run(coro)

    # Event loop exists (e.g., inside Temporal async activity) but we're
    # in sync code that's blocking it. Spin up a new loop in a thread.
    result = [None]
    exc = [None]

    def _run():
        try:
            result[0] = asyncio.run(coro)
        except BaseException as e:
            exc[0] = e

    t = threading.Thread(target=_run)
    t.start()
    t.join()

    if exc[0] is not None:
        raise exc[0]
    return result[0]


class DirectEvaluator:
    """
    Evaluator for direct prompt evaluation without multi-turn simulation.
    Uses the existing eval system (run_eval_func) for evaluation.

    Flow:
    1. Take prompt template + input variables from dataset row
    2. Fill template variables with input values
    3. Call LLM to generate output
    4. Evaluate output against configured metrics using run_eval_func()
    5. Return aggregated score
    """

    def __init__(
        self,
        user_eval_configs: list[Any],  # List of SimulateEvalConfig or similar
        execution_model: str = "gpt-4o",
        initial_agent_prompt: str = "",
        organization: Any | None = None,
        workspace: Any | None = None,
        eval_source: str = "dataset_optimization",
        template_variables: set[str] | None = None,
        max_parallel_evals: int = 5,
        template_format: str | None = None,
    ):
        self.user_eval_configs = user_eval_configs or []
        self.execution_model = execution_model
        self.initial_agent_prompt = initial_agent_prompt
        self.organization = organization
        self.workspace = workspace
        self.eval_source = eval_source
        self.template_variables = template_variables
        self.max_parallel_evals = max_parallel_evals
        self.template_format = template_format
        self._billing_scope = credit_ledger_port.current_billing_scope()

        logger.info(
            "DirectEvaluator initialized",
            num_eval_configs=len(self.user_eval_configs),
            execution_model=execution_model,
            eval_config_names=[
                getattr(c, "name", None) or getattr(c, "eval_template", {})
                for c in self.user_eval_configs[:3]  # Log first 3
            ]
            if self.user_eval_configs
            else [],
        )

    def evaluate(self, inputs: list[dict[str, Any]]) -> list[EvaluationResult]:
        """
        Evaluate each input using direct LLM call + existing eval system.
        Inputs are processed concurrently using asyncio (acompletion for LLM calls).

        Args:
            inputs: List of dicts, each containing:
                - agent_prompt: The prompt template being tested
                - input: Dict of input variables from dataset row

        Returns:
            List of EvaluationResult with score, reason, and metadata
        """
        logger.info(
            f"DirectEvaluator.evaluate called with {len(inputs)} inputs",
            num_eval_configs=len(self.user_eval_configs),
            execution_model=self.execution_model,
            max_parallel=self.max_parallel_evals,
        )

        if not inputs:
            return []

        return _run_async(self._evaluate_all_async(inputs))

    async def _evaluate_all_async(
        self, inputs: list[dict[str, Any]]
    ) -> list[EvaluationResult]:
        semaphore = asyncio.Semaphore(self.max_parallel_evals)
        tasks = [
            self._evaluate_single_input_async(idx, input_data, semaphore)
            for idx, input_data in enumerate(inputs)
        ]
        return await asyncio.gather(*tasks)

    async def _evaluate_single_input_async(
        self, idx: int, input_data: dict[str, Any], semaphore: asyncio.Semaphore
    ) -> EvaluationResult:
        async with semaphore:
            try:
                return await self._evaluate_single_input_impl(idx, input_data)
            except DirectInferenceError:
                raise
            except Exception as e:
                if _is_denial(e):
                    credit_ledger_port.record_refusal(self._billing_scope, e)
                    raise
                logger.error(f"Evaluation failed for input {idx}: {e}", exc_info=True)
                return EvaluationResult(score=0.0, reason=f"Evaluation failed: {e}")

    async def _evaluate_single_input_impl(
        self, idx: int, input_data: dict[str, Any]
    ) -> EvaluationResult:
        await credit_ledger_port.aguard_direct_dispatch(
            self._billing_scope,
            purpose=credit_ledger_port.PURPOSE_OPTIMIZER_TRIAL,
            model_name=self.execution_model,
        )
        try:
            prompt_template = input_data.get("agent_prompt", "")
            input_vars = input_data.get("input", {})

            if not prompt_template:
                logger.warning(
                    f"Empty agent_prompt for input {idx} - this will produce poor results",
                    input_keys=list(input_vars.keys()) if input_vars else [],
                    available_keys=list(input_data.keys()),
                )

            if self.template_format in ("jinja", "jinja2"):
                is_valid, error_msg = validate_jinja_template(
                    self.initial_agent_prompt, prompt_template
                )
                if not is_valid:
                    raise ValueError(error_msg)
            elif self.template_variables:
                is_valid, error_msg = validate_template_variables(
                    self.initial_agent_prompt,
                    prompt_template,
                    self.template_variables,
                )
                if not is_valid:
                    logger.warning(
                        f"Template variables missing for input {idx}, attempting LLM repair",
                        error=error_msg,
                        prompt_preview=prompt_template[:200],
                    )
                    prompt_template = repair_template_variables(
                        candidate_prompt=prompt_template,
                        original_prompt=self.initial_agent_prompt,
                        required_variables=self.template_variables,
                    )
                    input_data["agent_prompt"] = prompt_template

            logger.info(
                f"Processing input {idx}",
                prompt_len=len(prompt_template),
                prompt_preview=prompt_template[:100] if prompt_template else "(empty)",
                input_keys=list(input_vars.keys()) if input_vars else [],
            )

            filled_prompt = self._fill_template(prompt_template, input_vars)

            if filled_prompt == prompt_template and "{{" in prompt_template:
                logger.warning(
                    "Template was NOT filled - no substitutions made!",
                    template=prompt_template[:200],
                    input_var_keys=list(input_vars.keys()),
                )

            logger.info(
                "Calling LLM with filled prompt",
                filled_prompt_len=len(filled_prompt),
                filled_prompt_preview=filled_prompt[:300]
                if filled_prompt
                else "(empty)",
            )
            llm_output = await self._call_llm_async(filled_prompt)

            loop = asyncio.get_event_loop()
            # One (score, reason) pair per eval config, in order: the stored
            # evaluations are matched to the configs by position. An eval
            # refused before anything was sent keeps its place with a score of
            # None and is listed in not_measured with that position.
            eval_scores: list[tuple[float | None, str]] = []
            not_measured = []
            for position, eval_config in enumerate(self.user_eval_configs):
                try:
                    score, reason = await loop.run_in_executor(
                        None,
                        self._run_eval_with_config,
                        eval_config,
                        input_vars,
                        llm_output,
                        filled_prompt,
                    )
                    eval_scores.append((score, reason))
                except Exception as e:
                    if _is_denial(e):
                        credit_ledger_port.record_refusal(self._billing_scope, e)
                        raise
                    logger.warning(f"Eval failed: {e}", exc_info=True)
                    eval_scores.append((0.0, str(e)))

            metadata = {
                "input": input_vars,
                "output": llm_output,
                "filled_prompt": filled_prompt,
                "individual_scores": eval_scores,
            }
            if not_measured:
                metadata["not_measured"] = not_measured

            scores_only = [s for s, _ in eval_scores if s is not None]
            if not_measured and not scores_only:
                # Every configured eval was refused: this row says nothing
                # about the prompt. It is not measured, not scored, and the
                # rest of the pass goes on.
                return EvaluationResult(
                    score=0.0,
                    reason="; ".join(r for _, r in eval_scores),
                    metadata=metadata,
                    measured=False,
                )

            if scores_only:
                final_score = sum(scores_only) / len(scores_only)
                reasons = [r for _, r in eval_scores if r]
                reason_text = (
                    "; ".join(reasons) if reasons else "Evaluated successfully"
                )
            else:
                if llm_output and not llm_output.startswith("Error:"):
                    final_score = 0.5
                    reason_text = (
                        "No evals configured - LLM output generated successfully"
                    )
                else:
                    final_score = 0.0
                    reason_text = (
                        f"No evals configured and LLM call failed: {llm_output}"
                    )

            logger.info(
                f"Evaluation complete for input {idx}",
                final_score=final_score,
                num_evals_run=len(eval_scores),
                output_len=len(llm_output) if llm_output else 0,
            )

            return EvaluationResult(
                score=final_score,
                reason=reason_text,
                metadata=metadata,
            )

        except DirectInferenceError:
            raise
        except Exception as e:
            if _is_denial(e):
                credit_ledger_port.record_refusal(self._billing_scope, e)
                raise
            logger.error(f"Evaluation failed for input {idx}: {e}", exc_info=True)
            return EvaluationResult(score=0.0, reason=f"Evaluation failed: {e}")

    def _fill_template(self, template: str, variables: dict[str, Any]) -> str:
        """Render source-format templates, retaining legacy direct-call behavior."""
        if self.template_format is not None:
            from model_hub.utils.prompt_rendering import (
                add_template_context_value,
                render_template,
            )

            context = {}
            for key, value in variables.items():
                add_template_context_value(context, key, value, self.template_format)
            template_format = (
                "jinja2" if self.template_format == "jinja" else self.template_format
            )
            return render_template(template, context, template_format)

        import re

        result = template
        filled_count = 0

        for key, value in variables.items():
            str_value = str(value) if value else ""
            # Handle double braces {{variable}} (RunPrompter format)
            double_brace = f"{{{{{key}}}}}"
            if double_brace in result:
                result = result.replace(double_brace, str_value)
                filled_count += 1
            # Handle single braces {variable} (standard format)
            single_brace = f"{{{key}}}"
            if single_brace in result:
                result = result.replace(single_brace, str_value)
                filled_count += 1

        # Check for unfilled placeholders
        remaining_double = re.findall(r"\{\{(\w+)\}\}", result)
        remaining_single = re.findall(r"\{(\w+)\}", result)

        if remaining_double or remaining_single:
            logger.warning(
                "Template has unfilled placeholders after filling",
                remaining_double_brace=remaining_double,
                remaining_single_brace=remaining_single,
                available_keys=list(variables.keys()),
                template_preview=template[:200],
            )

        logger.info(
            "Template filling complete",
            original_len=len(template),
            filled_len=len(result),
            placeholders_filled=filled_count,
            result_preview=result[:200] if result else "(empty)",
        )

        return result

    async def _call_llm_async(self, prompt: str) -> str:
        await credit_ledger_port.aguard_direct_dispatch(
            self._billing_scope,
            purpose=credit_ledger_port.PURPOSE_OPTIMIZER_TRIAL,
            model_name=self.execution_model,
        )
        logger.info(
            "DirectEvaluator._call_llm_async called",
            model=self.execution_model,
            prompt_len=len(prompt),
        )
        try:
            from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt

            if self.organization is None:
                raise ValueError("An organization is required for prompt inference")

            # Resolve the execution model's workspace credentials and endpoint,
            # independently of the teacher/optimizer model's API key.
            run_prompt = RunPrompt(
                model=self.execution_model,
                messages=[{"role": "user", "content": prompt}],
                organization_id=self.organization.id,
                workspace_id=self.workspace.id if self.workspace else None,
                output_format="string",
                temperature=0.1,
                frequency_penalty=None,
                presence_penalty=None,
                max_tokens=None,
                top_p=None,
                response_format=None,
                tool_choice=None,
                tools=None,
                run_prompt_config={"seed": 47},
            )
            output, _value_info = await run_prompt.litellm_response_async()
            logger.info(
                "LLM call succeeded",
                output_len=len(output) if output else 0,
            )
            return output
        except Exception as e:
            if credit_ledger_port.is_terminal_refusal(e):
                credit_ledger_port.record_refusal(self._billing_scope, e)
                raise
            logger.error(f"LLM call failed: {e}", exc_info=True)
            raise DirectInferenceError(
                f"Dataset optimization inference failed: {e}"
            ) from e

    def _run_eval_with_config(
        self,
        eval_config,
        input_data: dict[str, Any],
        output: str,
        prompt: str,
    ) -> tuple[float, str]:
        """
        Run evaluation using existing eval system (run_eval_func).
        Pattern borrowed from SimulationEvaluator._run_eval_with_config().

        Args:
            eval_config: The evaluation config with template and mapping
            input_data: Dict of input variables from dataset row
            output: The LLM-generated output
            prompt: The filled prompt that was sent to LLM

        Returns:
            Tuple of (score, reason)
        """
        scope = getattr(self, "_billing_scope", None)
        credit_ledger_port.raise_if_refused(scope)

        from model_hub.models.evals_metric import EvalTemplate
        from model_hub.services.optimiser_eval_template import (
            model_for_optimiser_eval,
            template_for_optimiser_eval,
        )
        from model_hub.views.utils.evals import run_eval_func

        # The template every line below reads: the saved row as of its version
        # when building from saved versions, else the one held. A failed lookup
        # is this evaluation's error.
        optimiser_template = template_for_optimiser_eval(eval_config.eval_template)
        eval_template = optimiser_template.template

        # Skip only when the template is a labeled-choices eval AND no
        # choice_scores mapping is configured — score_eval_output has nothing
        # to map the labels through, so hedging at 0.5 stays correct.
        # Templates WITH choice_scores now flow through the scorer.
        output_type = (
            eval_template.config.get("output", "") if eval_template.config else ""
        )
        if output_type.lower() == "choices":
            inner_config = (
                eval_template.config.get("config", {}) if eval_template.config else {}
            )
            choices = (
                inner_config.get("choices", [])
                if isinstance(inner_config, dict)
                else []
            )
            all_numeric = not choices or all(
                isinstance(c, (int, float))
                or (isinstance(c, str) and c.replace(".", "", 1).lstrip("-").isdigit())
                for c in choices
            )
            has_choice_scores = bool(getattr(eval_template, "choice_scores", None))
            if not all_numeric and not has_choice_scores:
                return 0.5, "skipped_choices"

        # Prepare mappings - substitute placeholder values with actual data
        mapping = eval_config.mapping.copy() if eval_config.mapping else {}
        updated_mapping = {}

        for key, value in mapping.items():
            # Dataset bindings are tagged so column names cannot be mistaken
            # for placeholders. Keep the legacy string mappings below for
            # callers that explicitly use output/input/prompt aliases.
            if isinstance(value, dict) and value.get("type") == "generated_output":
                updated_mapping[key] = output
            elif isinstance(value, dict) and value.get("type") == "dataset_column":
                updated_mapping[key] = str(input_data.get(value["name"], ""))
            elif value in ("output", "response"):
                updated_mapping[key] = output
            elif value in ("input", "query"):
                # For "input"/"query", try to get a meaningful text representation
                # First try common query field names, then fall back to JSON
                query_text = (
                    input_data.get("query")
                    or input_data.get("question")
                    or input_data.get("prompt")
                    or input_data.get("input")
                    or input_data.get("text")
                )
                if query_text:
                    updated_mapping[key] = str(query_text)
                else:
                    # Fall back to JSON for structured data (better than Python repr)
                    import json

                    try:
                        updated_mapping[key] = json.dumps(
                            input_data, indent=2, default=str
                        )
                    except Exception:
                        updated_mapping[key] = str(input_data)
            elif value in ("prompt", "agent_prompt"):
                updated_mapping[key] = prompt
            elif value in input_data:
                # Direct column reference
                updated_mapping[key] = str(input_data.get(value, ""))
            else:
                updated_mapping[key] = value

        run_kwargs: dict[str, Any] = {}
        if optimiser_template.built_from_row:
            # Already read from the row; not read again.
            eval_template_for_runner = eval_template
            model = model_for_optimiser_eval(
                binding_model=getattr(eval_config, "model", None),
                template=eval_template,
                fallback_model=self.execution_model,
            )
            run_kwargs["resolved_version"] = optimiser_template.version
        else:
            # Try to get template from DB for full run_eval_func support
            try:
                db_template = EvalTemplate.objects.get(id=eval_template.id)
                eval_template_for_runner = db_template
            except Exception:
                eval_template_for_runner = eval_template
            model = eval_template.model or self.execution_model

        # Prepare config
        config = eval_config.config.copy() if eval_config.config else {}
        # Optimizers do not support Choices score overrides. Keep template-only
        # scoring without mutating the saved binding or other runtime settings.
        config.pop("choice_scores", None)
        if isinstance(config.get("run_config"), dict):
            config["run_config"] = {
                key: value
                for key, value in config["run_config"].items()
                if key != "choice_scores"
            }

        # Run evaluation using existing infrastructure
        try:
            logger.info(
                "Calling run_eval_func",
                config=run_settings(config),
                mappings_keys=list(updated_mapping.keys()),
                mappings_preview={k: str(v)[:100] for k, v in updated_mapping.items()},
                template_id=str(eval_template.id)
                if hasattr(eval_template, "id")
                else None,
                template_name=getattr(eval_template, "name", None),
            )

            eval_result = run_eval_func(
                config=config,
                mappings=updated_mapping,
                template=eval_template_for_runner,
                org=self.organization,
                model=model,
                workspace=self.workspace,
                source=self.eval_source,
                **run_kwargs,
            )

            # DEBUG: Log the full eval result
            logger.info(
                "run_eval_func returned",
                eval_result_type=type(eval_result).__name__,
                eval_result=eval_result,
                eval_result_keys=list(eval_result.keys())
                if isinstance(eval_result, dict)
                else None,
            )

            # Extract score from result
            if isinstance(eval_result, dict):
                raw_output = eval_result.get("output")
                score = score_eval_output(raw_output, eval_template, default_score=0.5)
                reason = eval_result.get("reason") or ""

                if eval_template.config and eval_template.config.get(
                    "reverse_output", False
                ):
                    score = 1.0 - score

                return score, reason
            else:
                logger.warning(
                    "eval_result is not a dict",
                    eval_result_type=type(eval_result).__name__,
                    eval_result=eval_result,
                )
                return 0.0, f"Unexpected result type: {type(eval_result)}"

        except Exception as e:
            if _is_denial(e):
                credit_ledger_port.record_refusal(scope, e)
                raise
            logger.warning(f"run_eval_func failed: {e}", exc_info=True)
            # The evaluation ends with the engine's error (for example no key
            # stored for the judge model); no evaluator is built outside the
            # engine.
            return 0.0, str(e)

    def _run_eval_direct(
        self, eval_template, mapping: dict[str, Any]
    ) -> tuple[float, str]:
        """Score already-resolved mappings with one engine run.

        It runs ``run_eval_func`` as ``_run_eval_with_config`` does: no
        evaluator class is built outside the engine. A denial is recorded on
        the run scope and raised; it is never scored. Nothing calls it after a
        failed ``_run_eval_with_config``: that evaluation ends with the
        engine's error.
        """
        scope = getattr(self, "_billing_scope", None)
        credit_ledger_port.raise_if_refused(scope)

        from model_hub.views.utils.evals import run_eval_func

        try:
            eval_result = run_eval_func(
                config={},
                mappings=dict(mapping),
                template=eval_template,
                org=self.organization,
                model=getattr(eval_template, "model", None) or self.execution_model,
                workspace=self.workspace,
                source=self.eval_source,
            )
        except Exception as e:
            if _is_denial(e):
                credit_ledger_port.record_refusal(scope, e)
                raise
            logger.warning(f"run_eval_func failed: {e}", exc_info=True)
            return 0.0, str(e)

        if not isinstance(eval_result, dict):
            return 0.0, f"Unexpected result type: {type(eval_result)}"
        score = score_eval_output(
            eval_result.get("output"), eval_template, default_score=0.5
        )
        if (eval_template.config or {}).get("reverse_output", False):
            score = 1.0 - score
        return score, eval_result.get("reason") or ""
