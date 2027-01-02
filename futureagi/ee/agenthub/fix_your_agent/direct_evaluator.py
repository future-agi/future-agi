"""
Direct evaluator for single input/output evaluation.
Uses existing eval system via run_eval_func().

This evaluator is designed for dataset optimization where we want:
- prompt_template + input_variables → LLM call → output → eval metrics → score

No multi-turn conversation simulation is performed.
"""

import asyncio
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    MODEL_CALL_FAILED,
    input_too_large_refusal,
)
from tfc.utils.evaluation_denials import EvaluationDenied
from tfc.utils.optimiser_errors import error_log_fields, neutral_provider_error_reason

import structlog
import litellm

from ee.agent_opt.types import EvaluationResult
from ee.agent_opt.utils.template_variables import (
    validate_template_variables,
    repair_template_variables,
)
from model_hub.utils.scoring import score_eval_output

from .eval_scoring import ScoringTemplate, evaluator_reverses, reverse_score

logger = structlog.get_logger(__name__)


class ExecutionModelCallFailed(Exception):
    """The execution model call failed, so there is no output to grade.

    Not an ``EvaluationDenied``: a provider outage, rate limit or missing key
    may pass on a retry, so the run activity is left to retry it.
    """

    code = MODEL_CALL_FAILED


JUDGE_UNAVAILABLE = "judge_unavailable"


class JudgeUnavailableError(Exception):
    """The organization's judge could not run, so no verdict was produced.

    Raised instead of falling back to unbilled platform environment
    credentials when the organization's judge credential is missing or the
    runner call fails.
    """

    code = JUDGE_UNAVAILABLE


def _is_missing_credential_error(exc: BaseException) -> bool:
    """Whether *exc* indicates missing or unusable organization credentials."""
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )
    from model_hub.utils.custom_model_credentials import CustomModelCredentialError

    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending and len(seen) < 20:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (MissingProviderKeyError, CustomModelCredentialError)):
            return True
        if getattr(current, "code", None) in {
            "JEV_KEY_MISSING",
            "DECISION_KEY_MISSING",
        }:
            return True
        if isinstance(current, ValueError) and "no api key" in str(current).lower():
            return True
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


def _is_rejected_credential_error(exc: BaseException) -> bool:
    """Whether *exc* indicates the provider rejected the organization's key."""
    from model_hub.services.provider_key_auth import ProviderKeyRejectedError

    auth_errors = (
        ProviderKeyRejectedError,
        litellm.AuthenticationError,
        litellm.PermissionDeniedError,
    )
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending and len(seen) < 20:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, auth_errors):
            return True
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


def _managed_jev_failure_code(exc: BaseException) -> str | None:
    """Return ``JEV_CREDITS_EXHAUSTED`` or ``JEV_MANAGED_DENIED`` if in *exc*'s chain."""
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending and len(seen) < 20:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        code = getattr(current, "code", None)
        if code in {"JEV_CREDITS_EXHAUSTED", "JEV_MANAGED_DENIED"}:
            return str(code)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return None


def _judge_unavailable_reason(exc: BaseException, organization: object) -> str:
    """Fixed, neutral reason when the organization's judge cannot run."""
    if organization is None:
        return "Judge unavailable: organization judge credential is missing"
    managed_code = _managed_jev_failure_code(exc)
    if managed_code == "JEV_CREDITS_EXHAUSTED":
        return "Judge unavailable: organization Future AGI credits are exhausted"
    if managed_code == "JEV_MANAGED_DENIED":
        return "Judge unavailable: Future AGI credits cannot run this judge model"
    if _is_missing_credential_error(exc):
        return "Judge unavailable: organization judge credential is missing"
    if _is_rejected_credential_error(exc):
        return "Judge unavailable: organization judge credential failed"
    return "Judge unavailable: organization judge call failed"


def _not_measured_reason(entry: dict[str, Any]) -> str:
    return f"Not measured: {entry['eval']} ({entry['reason']})"


def _run_async(coro):
    """Run a coroutine from sync context, handling the case where an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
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

    actor_user_id: str | None = None

    def __init__(
        self,
        user_eval_configs: List[Any],  # List of SimulateEvalConfig or similar
        execution_model: str = "gpt-4o",
        initial_agent_prompt: str = "",
        organization: Optional[Any] = None,
        workspace: Optional[Any] = None,
        eval_source: str = "dataset_optimization",
        template_variables: Optional[Set[str]] = None,
        max_parallel_evals: int = 5,
        api_key: str | dict | None = None,
        api_key_provider: str | None = None,
        actor_user_id: str | None = None,
    ):
        self.user_eval_configs = user_eval_configs or []
        self.execution_model = execution_model
        self.initial_agent_prompt = initial_agent_prompt
        self.organization = organization
        self.workspace = workspace
        self.eval_source = eval_source
        self.template_variables = template_variables
        self.max_parallel_evals = max_parallel_evals
        self.api_key = api_key
        self.api_key_provider = api_key_provider
        self.actor_user_id = str(actor_user_id) if actor_user_id is not None else None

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

    def evaluate(self, inputs: List[Dict[str, Any]]) -> List[EvaluationResult]:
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
        self, inputs: List[Dict[str, Any]]
    ) -> List[EvaluationResult]:
        semaphore = asyncio.Semaphore(self.max_parallel_evals)
        tasks = [
            self._evaluate_single_input_async(idx, input_data, semaphore)
            for idx, input_data in enumerate(inputs)
        ]
        return await asyncio.gather(*tasks)

    async def _evaluate_single_input_async(
        self, idx: int, input_data: Dict[str, Any], semaphore: asyncio.Semaphore
    ) -> EvaluationResult:
        async with semaphore:
            try:
                return await self._evaluate_single_input_impl(idx, input_data)
            except EvaluationDenied:
                raise
            except Exception as e:  # noqa: BLE001 - external eval boundary
                # A refused input is not measured; scoring it 0.0 would steer
                # the optimiser with a grade nobody gave, and raising it would
                # fail the whole pass into a retry that grades every row again.
                refused = input_too_large_refusal(e)
                if refused:
                    return self._row_not_measured(input_data, refused)
                reason = neutral_provider_error_reason(e, default="evaluation failed")
                logger.error(
                    "Evaluation failed for input",
                    input_idx=idx,
                    **error_log_fields(e),
                )
                return EvaluationResult(
                    score=0.0,
                    reason=f"Evaluation failed: {reason}",
                )

    async def _evaluate_single_input_impl(
        self, idx: int, input_data: Dict[str, Any]
    ) -> EvaluationResult:
        try:
            prompt_template = input_data.get("agent_prompt", "")
            input_vars = input_data.get("input", {})

            if not prompt_template:
                logger.warning(
                    f"Empty agent_prompt for input {idx} - this will produce poor results",
                    input_keys=list(input_vars.keys()) if input_vars else [],
                    available_keys=list(input_data.keys()),
                )

            if self.template_variables:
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
            try:
                llm_output = await self._call_llm_async(filled_prompt)
            except ExecutionModelCallFailed as failed:
                return self._row_not_measured(input_data, failed)

            loop = asyncio.get_event_loop()
            # One (score, reason) pair per eval config, in order: the stored
            # evaluations are matched to the configs by position. An eval
            # refused before anything was sent keeps its place with a score of
            # None and is listed in not_measured with that position.
            eval_scores: list[tuple[float | None, str]] = []
            not_measured = []
            not_measured_codes: list[str] = []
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
                except EvaluationDenied:
                    raise
                except JudgeUnavailableError as unavailable:
                    entry = {
                        "eval": self._eval_name(eval_config),
                        "reason": str(unavailable),
                        "position": position,
                    }
                    not_measured.append(entry)
                    not_measured_codes.append(unavailable.code)
                    eval_scores.append((None, _not_measured_reason(entry)))
                except Exception as e:  # noqa: BLE001 - eval boundary
                    refused = input_too_large_refusal(e)
                    if refused:
                        entry = {
                            "eval": self._eval_name(eval_config),
                            "reason": str(refused),
                            "position": position,
                        }
                        not_measured.append(entry)
                        not_measured_codes.append(INPUT_TOO_LARGE_NOT_SENT)
                        eval_scores.append((None, _not_measured_reason(entry)))
                        continue
                    reason = neutral_provider_error_reason(
                        e, default="evaluation failed"
                    )
                    logger.warning("Eval failed", **error_log_fields(e))
                    eval_scores.append((0.0, reason))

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
                # Every configured eval was refused or had no judge available:
                # this row says nothing about the prompt. It is not measured,
                # not scored, and the rest of the pass goes on.
                if (
                    len(set(not_measured_codes)) == 1
                    and not_measured_codes[0] != INPUT_TOO_LARGE_NOT_SENT
                ):
                    metadata["not_measured_code"] = not_measured_codes[0]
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
                # A failed model call is not measured and never gets here.
                if llm_output:
                    final_score = 0.5
                    reason_text = (
                        "No evals configured - LLM output generated successfully"
                    )
                else:
                    final_score = 0.0
                    reason_text = "No evals configured and the model returned nothing"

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

        except EvaluationDenied:
            raise
        except Exception as e:  # noqa: BLE001 - external eval boundary
            refused = input_too_large_refusal(e)
            if refused:
                return self._row_not_measured(input_data, refused)
            reason = neutral_provider_error_reason(e, default="evaluation failed")
            logger.error(
                "Evaluation failed for input",
                input_idx=idx,
                **error_log_fields(e),
            )
            return EvaluationResult(score=0.0, reason=f"Evaluation failed: {reason}")

    def _row_not_measured(self, input_data, refused) -> EvaluationResult:
        """A row not measured as a whole: every eval keeps its place, unmeasured.

        ``refused`` is a refusal before anything was sent, or the failed model
        call. Its code is kept, so a baseline that measured nothing stops for
        the right reason.
        """
        not_measured = [
            {
                "eval": self._eval_name(eval_config),
                "reason": str(refused),
                "position": position,
            }
            for position, eval_config in enumerate(self.user_eval_configs)
        ]
        reasons = [_not_measured_reason(entry) for entry in not_measured]
        return EvaluationResult(
            score=0.0,
            reason="; ".join(reasons) or f"Not measured: {refused}",
            metadata={
                "input": input_data.get("input", {}),
                "individual_scores": [(None, reason) for reason in reasons],
                "not_measured": not_measured,
                # On the row, not the entries: with no evals there are none.
                "not_measured_code": refused.code,
            },
            measured=False,
        )

    @staticmethod
    def _eval_name(eval_config) -> str:
        template = getattr(eval_config, "eval_template", None)
        return (
            getattr(eval_config, "name", None)
            or getattr(template, "name", None)
            or "unnamed eval"
        )

    def _fill_template(self, template: str, variables: Dict[str, Any]) -> str:
        """Replace {variable} and {{variable}} placeholders with actual values."""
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

    def _build_execution_call_kwargs(self) -> dict[str, Any]:
        """Build model and workspace credential kwargs for execution calls."""
        api_key = self.api_key
        provider = self.api_key_provider
        if api_key is None and self.organization is not None:
            from simulate.utils.llm import get_credentials_for_model

            api_key, provider = get_credentials_for_model(
                model_name=self.execution_model,
                organization_id=self.organization.id,
                workspace_id=self.workspace.id if self.workspace else None,
            )
        if api_key is None:
            return {"model": self.execution_model}
        if provider:
            from simulate.utils.llm import litellm_credential_kwargs

            return litellm_credential_kwargs(self.execution_model, api_key, provider)
        if isinstance(api_key, str):
            return {"model": self.execution_model, "api_key": api_key}
        raise ValueError("Execution model credentials require a known provider")

    async def _call_llm_async(self, prompt: str) -> str:
        logger.info(
            f"DirectEvaluator._call_llm_async called",
            model=self.execution_model,
            prompt_len=len(prompt),
        )
        try:
            call_kwargs = self._build_execution_call_kwargs()
            response = await litellm.acompletion(
                temperature=0.1,
                seed=47,
                messages=[{"role": "user", "content": prompt}],
                # Reasoning models reject a fixed temperature or seed.
                drop_params=True,
                **call_kwargs,
            )
            output = response.choices[0].message.content
            logger.info(
                f"LLM call succeeded",
                output_len=len(output) if output else 0,
            )
            return output
        except EvaluationDenied:
            raise
        except Exception as e:
            reason = neutral_provider_error_reason(e)
            logger.error(
                "LLM call failed",
                model=self.execution_model,
                **error_log_fields(e),
            )
            # Error text must never be graded as if the model had said it,
            # and provider exception text must not reach row reasons or steps.
            raise ExecutionModelCallFailed(f"model call failed: {reason}") from e

    def _run_eval_with_config(
        self,
        eval_config,
        input_data: Dict[str, Any],
        output: str,
        prompt: str,
    ) -> Tuple[float, str]:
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
        from model_hub.views.utils.evals import run_eval_func
        from model_hub.models.evals_metric import EvalTemplate
        from model_hub.services.optimiser_eval_template import (
            model_for_optimiser_eval,
            template_for_optimiser_eval,
        )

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
            if value in ("output", "response"):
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

        # Run evaluation using existing infrastructure
        try:
            logger.info(
                "Calling run_eval_func",
                mapping_count=len(updated_mapping),
                template_id=str(eval_template.id)
                if hasattr(eval_template, "id")
                else None,
                template_name=getattr(eval_template, "name", None),
            )

            # The evaluator the runner built, to read what it applied.
            evaluators_run: list[Any] = []

            eval_result = run_eval_func(
                config=config,
                mappings=updated_mapping,
                template=eval_template_for_runner,
                org=self.organization,
                model=model,
                workspace=self.workspace,
                source=self.eval_source,
                actor_user_id=getattr(self, "actor_user_id", None),
                on_evaluator=evaluators_run.append,
                **run_kwargs,
            )

            logger.info(
                "run_eval_func returned",
                eval_result_type=type(eval_result).__name__,
            )

            # Extract score from result
            if isinstance(eval_result, dict):
                raw_output = eval_result.get("output")
                scoring_template = ScoringTemplate(eval_template)
                score = score_eval_output(
                    raw_output, scoring_template, default_score=0.5
                )
                reason = eval_result.get("reason") or ""

                # An evaluator that applies reverse_output itself has already
                # reversed its Pass/Fail verdict.
                score = reverse_score(
                    score,
                    eval_template,
                    scoring_template,
                    evaluator_reverses=any(
                        evaluator_reverses(instance) for instance in evaluators_run
                    ),
                )

                return score, reason
            else:
                logger.warning(
                    "eval_result is not a dict",
                    eval_result_type=type(eval_result).__name__,
                )
                return 0.0, f"Unexpected result type: {type(eval_result)}"

        except EvaluationDenied:
            raise
        except Exception as e:
            if input_too_large_refusal(e):
                raise
            logger.warning(
                "judge_unavailable",
                error_type=type(e).__name__,
                template_name=getattr(eval_template, "name", None),
            )
            raise JudgeUnavailableError(
                _judge_unavailable_reason(e, self.organization)
            ) from None

    def _run_eval_direct(
        self, eval_template, mapping: Dict[str, Any]
    ) -> Tuple[float, str]:
        """Fallback: run eval by directly instantiating the eval class."""
        from agentic_eval.core_evals import fi_evals

        template_config = eval_template.config or {}
        eval_type_id = template_config.get("eval_type_id")
        if not eval_type_id:
            return 0.0, "No eval_type_id configured"

        eval_class = getattr(fi_evals, eval_type_id, None)
        if not eval_class:
            return 0.0, f"Eval class {eval_type_id} not found"

        try:
            from evaluations.engine.instance import refuse_decision_model

            config = template_config.copy()
            # An ordinary evaluator is never given a decision model.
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
            eval_instance = eval_class(**config)
            result = eval_instance.run(**mapping)

            if hasattr(result, "eval_results") and result.eval_results:
                score = score_eval_output(result, eval_template, default_score=0.5)
                first_res = result.eval_results[0]
                if isinstance(first_res, list) and first_res:
                    first_res = first_res[0]
                reason = (
                    first_res.get("reason", "") if isinstance(first_res, dict) else ""
                )
                return score, reason
            return 0.0, "No eval results"
        except Exception as e:
            if input_too_large_refusal(e):
                raise
            logger.error("Direct eval failed", **error_log_fields(e))
            return 0.0, neutral_provider_error_reason(e, default="evaluation failed")
