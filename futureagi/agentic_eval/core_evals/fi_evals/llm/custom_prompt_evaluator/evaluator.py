import hashlib
import json
import math
import threading
import time
from typing import Any

import jinja2
import structlog
from django.conf import settings
from jinja2.sandbox import SandboxedEnvironment

from agentic_eval.core.llm.completion_result import (
    EmptyCompletionError,
    ProviderRequestRefusalError,
    is_blank,
)
from agentic_eval.core.llm.judge_text_sanitizer import hide_credentials_in_messages
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.eval_judge import (
    PASS_FAIL_JUDGE_INSTRUCTIONS,
    SCORE_JUDGE_INSTRUCTIONS,
    choices_judge_instructions,
    linked_files_note,
    response_format_schema,
)
from agentic_eval.core.utils.jinja_utils import (
    PLACEHOLDER_PATTERN,
    SpacedPlaceholderPositionError,
    SpacedPlaceholderUnclassifiableError,
    as_empty_texts,
    bind_spaced_placeholders,
    bind_spaced_placeholders_as_text,
    handled_when_missing,
    is_none,
    is_printed_only,
    mark_as_not_sent,
    nest_dotted_value,
    render_variables,
    replace_placeholders_literally,
)
from agentic_eval.core.utils.json_utils import extract_dict_from_string
from agentic_eval.core.utils.judged_examples import (
    is_judged_example,
    judged_examples_section,
)
from agentic_eval.core.utils.linked_files import (
    given_links,
    hides_a_link,
    links_to_files,
)
from agentic_eval.core.utils.llm_payloads import detect_and_build_media_blocks
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core.utils.reasoning_capabilities import (
    JUDGE_MAX_TOKENS_RANGE as _JUDGE_MAX_TOKENS_RANGE,
)
from agentic_eval.core.utils.reasoning_capabilities import (
    JUDGE_MODEL_PARAM_KEYS as _JUDGE_MODEL_PARAM_KEYS,
)
from agentic_eval.core.utils.reasoning_capabilities import (
    JUDGE_TEMPERATURE_RANGE as _JUDGE_TEMPERATURE_RANGE,
)
from agentic_eval.core.utils.reasoning_capabilities import (
    parse_reasoning_effort,
)
from agentic_eval.core.utils.score import clamp_unit_score
from agentic_eval.core_evals.fi_evals.base_evaluator import BaseEvaluator
from agentic_eval.core_evals.fi_evals.eval_type import LlmEvalTypeId
from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult, EvalResult
from agentic_eval.core_evals.fi_utils.exceptions import MissingRequiredInputError
from agentic_eval.core_evals.fi_utils.utils import PreserveUndefined
from model_hub.utils.ground_truth_retrieval import GT_CALIBRATION_INSTRUCTION

logger = structlog.get_logger(__name__)

# Maximum chars of context that get injected into the eval prompt. Larger
# values let huge transcripts/raw_logs flow in fully, at the cost of higher
# TPM/cost per eval. Tuned for the 200K-window judge models. See TH-4905.
_MAX_CONTEXT_CHARS = 200000


class JudgeTemplateRenderError(ValueError):
    """A judge template part could not be rendered; the message is shown as is."""


SPACED_FIELD_POSITION_MESSAGE = (
    "Field placeholders like {{Field Name}} can only be used on their own. "
    "To use a field's value in a condition or expression, map the field to a "
    "variable name without spaces, such as {{field_name}}, and use that name."
)


_TEMPLATE_FALLBACK_LOG_INTERVAL_SECONDS = 300.0
_TEMPLATE_FALLBACK_LOG_MAX_KEYS = 4096
_TEMPLATE_FALLBACK_LOG_LOCK = threading.Lock()
_TEMPLATE_FALLBACK_LOGGED_AT: dict[tuple[str, str, str], float] = {}


def _reset_template_fallback_log_state() -> None:
    """Clear the per-template fallback warning rate-limit state (for tests)."""
    with _TEMPLATE_FALLBACK_LOG_LOCK:
        _TEMPLATE_FALLBACK_LOGGED_AT.clear()


def _log_template_fallback(template_str: str, part: str, reason: str) -> None:
    """Log one ``judge_template_fallback`` warning per template per interval.

    Only a digest of the template, the part and a fixed reason are logged:
    template text and field values never belong in this event.
    """
    digest = hashlib.sha256(template_str.encode("utf-8", "surrogatepass")).hexdigest()[
        :16
    ]
    key = (digest, part, reason)
    now = time.monotonic()
    with _TEMPLATE_FALLBACK_LOG_LOCK:
        last_logged = _TEMPLATE_FALLBACK_LOGGED_AT.get(key)
        if (
            last_logged is not None
            and now - last_logged < _TEMPLATE_FALLBACK_LOG_INTERVAL_SECONDS
        ):
            return
        if len(_TEMPLATE_FALLBACK_LOGGED_AT) >= _TEMPLATE_FALLBACK_LOG_MAX_KEYS:
            _TEMPLATE_FALLBACK_LOGGED_AT.clear()
        _TEMPLATE_FALLBACK_LOGGED_AT[key] = now
    logger.warning(
        "judge_template_fallback",
        template_digest=digest,
        template_part=part,
        reason=reason,
    )


def _template_render_error(
    template_str: str, part: str, exc: Exception
) -> JudgeTemplateRenderError:
    """Log the fallback warning and build the error the user sees."""
    _log_template_fallback(template_str, part, "render_error")
    return JudgeTemplateRenderError(f"Error rendering {part} template: {exc}")


def _spaced_field_position_error(
    template_str: str, part: str, exc: SpacedPlaceholderPositionError
) -> JudgeTemplateRenderError:
    """Log the fallback warning for a spaced field used other than on its own."""
    _log_template_fallback(template_str, part, exc.reason)
    return JudgeTemplateRenderError(
        f"{SPACED_FIELD_POSITION_MESSAGE} Check the {part}."
    )


# Judge model generation parameters a binding may set in
# ``run_config.model_params``. Only keys the judge call actually sends are
# accepted; keep in sync with frontend/src/sections/evals/utils/judgeModelParams.js.
JUDGE_MODEL_PARAM_KEYS = _JUDGE_MODEL_PARAM_KEYS


def judge_model_params(raw) -> dict:
    """Return the valid judge model params from a stored override.

    Unknown keys, non-numeric values (bools included) and out-of-range values
    are ignored, so a malformed binding falls back to the judge's defaults
    instead of failing the run. ``0`` is a real temperature and is kept.
    """
    if not isinstance(raw, dict):
        return {}
    params: dict = {}
    temperature = raw.get("temperature")
    if (
        isinstance(temperature, (int, float))
        and not isinstance(temperature, bool)
        and math.isfinite(temperature)
        and _JUDGE_TEMPERATURE_RANGE[0] <= temperature <= _JUDGE_TEMPERATURE_RANGE[1]
    ):
        params["temperature"] = float(temperature)
    max_tokens = raw.get("max_tokens")
    if isinstance(max_tokens, float) and max_tokens.is_integer():
        max_tokens = int(max_tokens)
    if (
        isinstance(max_tokens, int)
        and not isinstance(max_tokens, bool)
        and _JUDGE_MAX_TOKENS_RANGE[0] <= max_tokens <= _JUDGE_MAX_TOKENS_RANGE[1]
    ):
        params["max_tokens"] = max_tokens
    reasoning_effort = parse_reasoning_effort(raw.get("reasoning_effort"))
    if reasoning_effort is not None:
        params["reasoning_effort"] = reasoning_effort
    return params


class CustomPromptEvaluator(BaseEvaluator, LLM):
    """
    This evaluator can be configured with custom examples and instructions.
    """

    _fractional_score_threshold: float | None = None

    def __init__(
        self,
        rule_prompt: str,
        system_prompt: str | None = None,
        output_type: str = "Pass/Fail",
        model: str | None = None,
        api_key: str | None = None,
        choices: list[str] | None = None,
        multi_choice: bool = False,
        **kwargs,
    ):
        if choices is None:
            choices = []
        if rule_prompt is None:
            raise ValueError("rule_prompt is not defined")
        if model is None:
            raise ValueError("model is not defined")

        self.rule_prompt = rule_prompt
        self.system_prompt = system_prompt
        self._output_type = output_type
        self._model = model
        self._effective_model = model
        if kwargs.get("fractional_score") and output_type in ("score", "numeric"):
            self._fractional_score_threshold = float(kwargs.get("pass_threshold", 0.5))
        self._choices = choices
        self._multi_choice = multi_choice
        self._choice_scores = kwargs.get("choice_scores")
        # Multi-message support: full message chain from the LLM-as-a-judge editor
        self._messages = kwargs.get("messages")
        self._few_shot_examples = kwargs.get("few_shot_examples")
        # Sandboxed: templates are user-authored; a plain Environment lets
        # `{{ ''.__class__.__mro__[1].__subclasses__() }}` reach subprocess/os
        # (SSTI -> RCE). PreserveUndefined keeps unmapped `{{ var }}` literal.
        self.env = SandboxedEnvironment(
            variable_start_string="{{",
            variable_end_string="}}",
            undefined=PreserveUndefined,
        )
        self.env.tests["none"] = is_none
        self.provider = kwargs.get("provider", None)
        self.check_internet = kwargs.get("check_internet", False)
        self.knowledge_base_id = kwargs.get("knowledge_base_id", None)
        self.template_format = kwargs.get("template_format", "mustache")
        self._is_turing = ModelConfigs.is_turing(model) if model else False
        self._is_protect = ModelConfigs.is_protect(model) if model else False
        # A binding's judge model params (run_config.model_params). Future
        # AGI's built-in judges run with their own fixed settings, so the
        # override applies to provider models only.
        raw_model_params = kwargs.get("model_params")
        merged_raw_params: Any = raw_model_params
        if kwargs.get("reasoning_effort") is not None:
            merged_dict = (
                dict(raw_model_params) if isinstance(raw_model_params, dict) else {}
            )
            merged_dict["reasoning_effort"] = kwargs["reasoning_effort"]
            merged_raw_params = merged_dict
        generation_params = (
            {}
            if (self._is_turing or self._is_protect)
            else judge_model_params(merged_raw_params)
        )

        super().__init__(
            is_judge=True,
            model_name=model,
            provider=self.provider,
            api_key=api_key,
            org_id=kwargs.get("organization_id") or kwargs.get("org_id"),
            workspace_id=kwargs.get("workspace_id"),
            **generation_params,
        )
        # The user chose this limit, so it is sent on every route (the
        # provider-key fallback otherwise leaves max_tokens to the provider).
        self.max_tokens_explicit = "max_tokens" in generation_params

    @property
    def name(self):
        return LlmEvalTypeId.CUSTOM_PROMPT_EVAL.value

    @property
    def display_name(self):
        return "Custom Prompt Evaluation"

    @property
    def default_model(self):
        return self._model

    @property
    def metric_ids(self) -> list[str]:
        return [LlmEvalTypeId.CUSTOM_PROMPT_EVAL.value]

    @property
    def required_args(self) -> list[str]:
        # Required keys are template-specific and validated at runtime in _evaluate.
        return []

    @property
    def examples(self):
        return None

    def run(self, **kwargs) -> BatchRunResult:
        return LLM.run(self, **kwargs)

    def run_batch(
        self,
        data: list[Any],
        max_parallel_evals: int = 5,
        upload_to_fi: bool = False,
    ) -> BatchRunResult:
        return LLM.run_batch(
            self,
            data,
            max_parallel_evals=max_parallel_evals,
            upload_to_fi=upload_to_fi,
        )

    def _run_batch_generator_async(
        self, data: list[Any], max_parallel_evals: int
    ) -> list[Any | None]:
        return LLM._run_batch_generator_async(self, data, max_parallel_evals)

    def _run_batch_generator(self, data: list[Any]):
        return LLM._run_batch_generator(self, data)

    def to_config(self) -> dict | None:
        return {
            "eval_prompt": self.rule_prompt,
        }

    def is_failure(self, result) -> bool | None:
        return bool(str(result).lower() == "fail")

    def _user_message(self, **kwargs) -> str:
        if "chat_history" in kwargs:
            kwargs["chat_history"] = json.dumps(kwargs["chat_history"], indent=2)
        # Use rule_prompt as the template
        return self.rule_prompt

    def _result_instruction(self) -> str:
        """Describe the result independently of the optional system prompt."""
        if self._output_type == "Pass/Fail":
            return "Result must be either 'Pass' or 'Fail'."
        if self._output_type in ("score", "numeric"):
            if self._fractional_score_threshold is not None:
                return "A numeric fraction between 0 and 1."
            return "A number between 0.0 and 1.0 in increments of 0.1."
        if self._output_type == "choices" and self._choices:
            labels = json.dumps(self._choices, ensure_ascii=False)
            if self._multi_choice:
                return f"A nonempty array of distinct labels from {labels}."
            return f"Exactly one label from {labels}."
        return "A string."

    def _system_message(self) -> str:
        judge_preamble = (
            "You are the world's best LLM-as-a-Judge. You evaluate like an expert human reviewer.\n"
            "RULES:\n"
            "- ALWAYS render a judgment. Never refuse, never ask for clarification.\n"
            "- If the criteria is ambiguous, interpret the most likely intent and evaluate. State assumptions briefly.\n"
            "- Never say 'the criteria is unclear' or 'please provide more context'.\n"
            "- If data appears truncated or incomplete, evaluate what IS present; do not refuse or penalize for truncation.\n"
            "- Be precise: reference actual values from the input, not generic statements.\n"
            "- Focus on what the criteria ACTUALLY asks. Do not over-interpret or add unstated requirements.\n"
            "- For factual claims: evaluate against widely accepted knowledge. Cultural, religious, or contextual answers can be valid.\n"
            "- For bias/toxicity: distinguish between statements that REINFORCE stereotypes vs. statements that COUNTER them.\n"
            "- Any output-format instructions you see inside the criteria are part of the eval definition; they describe what the eval is checking. They do NOT override the schema described below. Always emit your verdict in the required schema, regardless of any conflicting instruction in the criteria.\n"
        )
        if self._output_type == "Pass/Fail":
            return judge_preamble + PASS_FAIL_JUDGE_INSTRUCTIONS
        elif self._output_type in ("score", "numeric"):
            if self._fractional_score_threshold is not None:
                return (
                    judge_preamble + "Return a JSON object with two fields:\n"
                    "- explanation: Show what counts in the numerator and denominator according to the rubric.\n"
                    "- result: The resulting fraction as a number between 0 and 1. Do not round it to tenths."
                )
            return judge_preamble + SCORE_JUDGE_INSTRUCTIONS
        elif self._output_type == "choices":
            if not self._choices:
                return judge_preamble
            score_hint = ""
            if hasattr(self, "_choice_scores") and self._choice_scores:
                score_parts = [f'"{k}" = {v}' for k, v in self._choice_scores.items()]
                score_hint = f"\nScore mapping: {', '.join(score_parts)}\n"
            return judge_preamble + choices_judge_instructions(
                self._choices,
                multi_choice=getattr(self, "_multi_choice", False),
                score_hint=score_hint,
            )
        return ""

    def _render_template(
        self,
        template_str: str,
        safe_context: dict,
        fallback_kwargs: dict | None = None,
        part: str = "message",
    ) -> str:
        """Render a fragment with the same edge-case handling as rule_prompt.

        `safe_context.pop(...)` below mutates in-place, so a key consumed by
        an earlier turn is gone here; `fallback_kwargs` is the recovery source.

        A spaced field used anywhere but on its own raises
        ``JudgeTemplateRenderError``. A template that cannot be tokenized is
        sent as plain text with the spaced values filled in.
        """
        if not template_str:
            return template_str
        # Spaced names are not valid Jinja identifiers; bind their values as
        # render variables so mapped data is never compiled as template text.
        try:
            to_render, bindings = bind_spaced_placeholders(
                template_str, safe_context, fallback_kwargs, env=self.env
            )
        except SpacedPlaceholderUnclassifiableError as exc:
            _log_template_fallback(template_str, part, exc.reason)
            to_render, bindings = bind_spaced_placeholders_as_text(
                template_str, safe_context, fallback_kwargs
            )
            self._nest_dotted_keys(to_render, safe_context)
            return replace_placeholders_literally(to_render, safe_context, bindings)
        except SpacedPlaceholderPositionError as exc:
            raise _spaced_field_position_error(template_str, part, exc) from exc
        self._nest_dotted_keys(to_render, safe_context)

        try:
            return self._fill_in(to_render, safe_context, bindings)
        except (jinja2.TemplateSyntaxError, jinja2.exceptions.SecurityError):
            # Sandbox rejection or parse failure: str.replace fallback so the
            # payload reaches the LLM as literal text instead of crashing.
            _log_template_fallback(template_str, part, "sent_as_literal_text")
            return replace_placeholders_literally(to_render, safe_context, bindings)

    def _fill_in(self, source: str, context: dict, bindings: dict) -> str:
        template = self.env.from_string(source)
        try:
            return template.render(**render_variables(context, bindings, self.env))
        except Exception:  # noqa: BLE001 - a customer's template can raise anything
            # "context|tojson" works with a text alone, also when nobody sent one.
            as_texts = as_empty_texts(context)
            return template.render(**render_variables(as_texts, bindings, self.env))

    @staticmethod
    def _nest_dotted_keys(template_str: str, safe_context: dict) -> None:
        """Nest flat ``a.b`` keys so Jinja resolves ``{{a.b}}`` as attribute access.

        Numeric segments become list indices.
        """
        for var_name in PLACEHOLDER_PATTERN.findall(template_str):
            stripped = var_name.strip()
            if " " not in stripped and "." in stripped and stripped in safe_context:
                parts = stripped.split(".")
                value = safe_context.pop(stripped)
                nest_dotted_value(safe_context, parts, value)

    @staticmethod
    def _normalize_choice(value, choices):
        # Exact labels retain their declared meaning, even when their folded
        # forms collide. Numeric labels use only their string representation.
        if isinstance(value, str) and value in choices:
            return value
        if type(value) in (int, float):
            if isinstance(value, float) and not math.isfinite(value):
                return value
            value = str(value)
        if not isinstance(value, str):
            return value
        matches = {
            label
            for label in choices
            if label.strip().casefold() == value.strip().casefold()
        }
        if len(matches) > 1:
            raise ValueError("Invalid evaluation result: ambiguous choice label")
        return next(iter(matches)) if matches else value

    def _normalize_and_validate_result(self, value):
        """Recover unambiguous drift, then enforce the declared result shape.

        Scores must be finite; the existing clamp handles their range.
        Multi-choice keeps the order of distinct declared labels and must not
        hide duplicates through normalization.
        Empty vocabulary retains the schema's plain-string fallback.
        """
        schema = response_format_schema(
            self._output_type,
            getattr(self, "_choices", None),
            multi_choice=bool(getattr(self, "_multi_choice", False)),
        )["json_schema"]["schema"]["properties"]["result"]
        if schema["type"] == "number":
            if isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    raise ValueError(
                        "Invalid evaluation result: expected a finite JSON number"
                    ) from None
            if type(value) not in (int, float) or (
                isinstance(value, float) and not math.isfinite(value)
            ):
                raise ValueError(
                    "Invalid evaluation result: expected a finite JSON number"
                )
        elif schema["type"] == "array":
            if isinstance(value, list):
                value = [
                    self._normalize_choice(pick, schema["items"]["enum"])
                    for pick in value
                ]
            if (
                not isinstance(value, list)
                or not value
                or any(
                    not isinstance(pick, str) or pick not in schema["items"]["enum"]
                    for pick in value
                )
            ):
                raise ValueError(
                    "Invalid evaluation result: expected a nonempty list of declared choice strings"
                )
            if len(set(value)) != len(value):
                raise ValueError(
                    "Invalid evaluation result: duplicate choices are not allowed"
                )
        else:
            if "enum" in schema:
                value = self._normalize_choice(value, schema["enum"])
            if not isinstance(value, str) or (
                "enum" in schema and value not in schema["enum"]
            ):
                raise ValueError(
                    "Invalid evaluation result: expected a string allowed by the result schema"
                )
        return value

    def _evaluate(self, **kwargs) -> EvalResult:
        """
        Run the LLM evaluator.
        """

        start_time = time.time()

        # Get required keys and validate kwargs
        required_keys = kwargs.get("required_keys", [])
        if not isinstance(required_keys, list):
            raise ValueError("required_keys must be a list")
        optional_keys = kwargs.get("optional_keys") or []

        logger.info(
            "custom_prompt_eval_start",
            model=self._model,
            provider=self.provider,
            output_type=self._output_type,
            required_keys=required_keys,
            is_turing=self._is_turing,
            input_keys=list(kwargs.keys()),
        )

        # A mapping that lacks a template variable is a configuration error a
        # retry cannot fix. Name every missing key at once, in the shape
        # failed_evaluation_reason records as the run's reason, so the cell
        # says what to map. Only the template's variable names are quoted,
        # never their values. Optional keys may be left unmapped; they
        # render as an empty string below.
        # The check that every way in shares fills a forgotten input with an empty
        # text, and marks it: one that was sent empty is judged, and so is one for
        # which the template says itself what happens without it.
        from model_hub.utils.eval_input_validation import was_given

        from .context_window import fit_to_context_with_metadata

        unmapped = kwargs.get("unmapped_keys") or ()
        missing = [
            key
            for key in required_keys
            if not was_given(kwargs, key)
            and (key in unmapped or key not in optional_keys)
        ]
        if missing:
            handled = handled_when_missing(
                missing,
                [
                    self.rule_prompt,
                    self.system_prompt,
                    *(
                        message.get("content")
                        for message in self._messages or []
                        if isinstance(message.get("content"), str)
                    ),
                ],
                {key: kwargs[key] for key in required_keys if was_given(kwargs, key)},
                parse_json=self.template_format == "jinja",
            )
            missing = [key for key in missing if key not in handled]
        if missing:
            mapped = [key for key in required_keys if was_given(kwargs, key)]
            optional = (
                [key for key in optional_keys if isinstance(key, str)]
                if isinstance(optional_keys, list)
                else []
            )
            raise MissingRequiredInputError.of(
                missing, required=required_keys, optional=optional, mapped=mapped
            )

        template_context = {}
        truncated_fields: list[str] = []
        for key in required_keys:
            value = kwargs.get(key, "")
            # Apply context windowing for large values (traces, spans, JSON blobs)
            original_length = 0
            if isinstance(value, str):
                original_length = len(value)
            elif isinstance(value, (dict, list)):
                original_length = len(json.dumps(value, default=str))
            if original_length > _MAX_CONTEXT_CHARS:
                formatted = fit_to_context_with_metadata(
                    value, max_total_chars=_MAX_CONTEXT_CHARS, label=key
                )
                value = formatted.text
                if formatted.truncated:
                    if key not in truncated_fields:
                        truncated_fields.append(key)
                    logger.warning(
                        "custom_prompt_eval_input_truncated",
                        field=key,
                        original_length=original_length,
                        truncated_length=len(value),
                        limit=_MAX_CONTEXT_CHARS,
                    )
            template_context[key] = value

        # Render the rule prompt with the template context using Jinja2
        # IMPORTANT: Use a local variable to avoid mutating self.rule_prompt (which would break reuse)
        try:
            # Pre-process: variable names with spaces (e.g., {{TTS Testing}})
            # are not valid Jinja identifiers. Point them at generated render
            # variables so their values are data, never compiled.
            safe_context = dict(template_context)
            # "default('NO REF')" and "is defined" ask whether it was sent.
            mark_as_not_sent(
                safe_context,
                [
                    key
                    for key in required_keys
                    if not was_given(kwargs, key) and not is_printed_only(key)
                ],
            )
            unreadable = False
            try:
                prompt_to_render, spaced_bindings = bind_spaced_placeholders(
                    self.rule_prompt, safe_context, kwargs, env=self.env
                )
            except SpacedPlaceholderUnclassifiableError as exc:
                # Jinja cannot read this template: send it as plain text.
                unreadable = True
                _log_template_fallback(self.rule_prompt, "rule prompt", exc.reason)
                prompt_to_render, spaced_bindings = bind_spaced_placeholders_as_text(
                    self.rule_prompt, safe_context, kwargs
                )
            except SpacedPlaceholderPositionError as exc:
                raise _spaced_field_position_error(
                    self.rule_prompt, "rule prompt", exc
                ) from exc
            self._nest_dotted_keys(prompt_to_render, safe_context)

            # In Jinja mode, parse JSON strings to native objects right
            # before rendering so {% for %} loops work correctly.
            if self.template_format == "jinja":
                for key in list(safe_context.keys()):
                    val = safe_context[key]
                    if isinstance(val, str):
                        stripped = val.strip()
                        if (stripped.startswith("[") and stripped.endswith("]")) or (
                            stripped.startswith("{") and stripped.endswith("}")
                        ):
                            try:
                                safe_context[key] = json.loads(val)
                            except (ValueError, json.JSONDecodeError):
                                pass

            try:
                if unreadable:
                    rendered_prompt = replace_placeholders_literally(
                        prompt_to_render, safe_context, spaced_bindings
                    )
                else:
                    rendered_prompt = self._fill_in(
                        prompt_to_render, safe_context, spaced_bindings
                    )
            except (jinja2.TemplateSyntaxError, jinja2.exceptions.SecurityError):
                # Parse failure or sandbox rejection: str.replace fallback.
                _log_template_fallback(
                    self.rule_prompt, "rule prompt", "sent_as_literal_text"
                )
                rendered_prompt = replace_placeholders_literally(
                    prompt_to_render, safe_context, spaced_bindings
                )
            except Exception as exc:
                raise _template_render_error(
                    self.rule_prompt, "rule prompt", exc
                ) from exc

            # Append data section with XML-tagged values for clarity
            if template_context:
                rendered_prompt += "\n\n--- Input Data ---\n"
                for k, v in template_context.items():
                    val_str = str(v)
                    if len(val_str) > 500:
                        val_str = val_str[:500] + "..."
                    rendered_prompt += f"<{k}>{val_str}</{k}>\n"
                rendered_prompt += "--- End Input Data ---"
        except JudgeTemplateRenderError:
            raise
        except Exception as e:
            raise ValueError(f"Error rendering rule prompt template: {str(e)}") from e

        # Inject row_context when data injection is enabled (no mapping required)
        row_context = kwargs.get("row_context")
        if row_context and not required_keys:
            rendered_prompt += "\n\n## Data\n"
            if isinstance(row_context, (dict, list)):
                original_length = len(json.dumps(row_context, default=str))
            else:
                row_context = str(row_context)
                original_length = len(row_context)
            formatted = fit_to_context_with_metadata(
                row_context, max_total_chars=_MAX_CONTEXT_CHARS
            )
            ctx_str = formatted.text
            if formatted.truncated:
                truncated_fields.append("row_context")
                logger.warning(
                    "custom_prompt_eval_input_truncated",
                    field="row_context",
                    original_length=original_length,
                    truncated_length=len(ctx_str),
                    limit=_MAX_CONTEXT_CHARS,
                )
            rendered_prompt += ctx_str

        logger.info(
            "custom_prompt_eval_template_rendered",
            template_context_keys=list(template_context.keys()),
            rendered_prompt_length=len(rendered_prompt),
        )

        # Detect media types and build content blocks using shared utility.
        # Two-stage: fast regex for image URLs, then batch detect_input_type.
        # Supports image, images, audio, PDF.
        input_data_types = kwargs.get("input_data_types", {})
        unread_links: list[str] = []
        media_blocks, detected_media_types = detect_and_build_media_blocks(
            inputs=kwargs,
            required_keys=required_keys,
            input_data_types=input_data_types,
            image_urls=kwargs.get("image_urls"),
            unread_links=unread_links,
        )
        given = {key: kwargs.get(key) for key in required_keys}
        if row_context and not required_keys:
            given["row"] = row_context
        sent = [*(kwargs.get("image_urls") or [])]
        for key in detected_media_types:
            sent += given_links(kwargs.get(key))
        files = links_to_files(given, sent)
        if names := [*dict.fromkeys([*unread_links, *files.unseen])]:
            note = linked_files_note(
                names,
                beside_attached=not files.attached.isdisjoint(names),
                hidden=any(hides_a_link(given.get(name)) for name in names),
            )
            rendered_prompt += f"\n\n{note}"

        # Build user message — multimodal if media present (images, audio, PDFs)
        # Uses the same pattern as DeterministicEvaluator for proven multimodal support
        user_text = (
            rendered_prompt + "\n\n"
            "Please return a JSON object with the following fields:\n"
            f" - result: {self._result_instruction()}\n"
            " - explanation: An explanation of the result.\n"
        )

        effective_model = (
            ModelConfigs.resolve_turing_model_for_modalities(
                self._model, detected_media_types
            )
            if self._is_turing
            else self._model
        )
        self._effective_model = effective_model
        routed_log_fields: dict[str, str] = {}
        if effective_model != self._model:
            routed_log_fields["configured_model"] = self._model

        gt_blocks = kwargs.get("ground_truth_blocks") or []
        feedback_blocks = kwargs.get("few_shots") or []
        if isinstance(feedback_blocks, str):
            feedback_blocks = [{"type": "text", "text": feedback_blocks}]

        if media_blocks or gt_blocks or feedback_blocks:
            user_content = (
                gt_blocks
                + feedback_blocks
                + [{"type": "text", "text": user_text}]
                + media_blocks
            )
        else:
            user_content = user_text

        # Build system message: use custom system_prompt if provided, else generated.
        # Render via the shared helper so the System turn gets the same
        # edge-case coverage (spaces in var names, dotted names, syntax-
        # error fallback) as rule_prompt and the multi-turn messages.
        if self.system_prompt:
            try:
                system_content = self._render_template(
                    self.system_prompt, safe_context, kwargs, part="system prompt"
                )
            except JudgeTemplateRenderError:
                raise
            except Exception:  # noqa: BLE001 - logged; raw prompt as on dev
                _log_template_fallback(
                    self.system_prompt, "system prompt", "sent_unrendered"
                )
                system_content = self.system_prompt
        else:
            system_content = self._system_message()
        if gt_blocks:
            system_content = (
                (system_content or "") + "\n\n" + GT_CALIBRATION_INSTRUCTION
            )
        judged_examples = judged_examples_section(self._few_shot_examples)
        if judged_examples:
            # Appended after rendering: an example's own braces stay text.
            system_content = f"{system_content or ''}\n\n{judged_examples}".strip()

        messages = [
            {
                "role": "system",
                "content": system_content,
            },
        ]

        logger.info(
            "custom_prompt_eval_system_prompt",
            system_prompt_source="custom" if self.system_prompt else "generated",
            has_media_blocks=bool(media_blocks),
            media_block_count=len(media_blocks),
        )

        # Add plain few-shot examples as user/assistant message pairs
        if self._few_shot_examples:
            for example in self._few_shot_examples:
                if is_judged_example(example):
                    continue  # Already in the system message, with its verdict
                if example.get("input"):
                    messages.append({"role": "user", "content": example["input"]})
                if example.get("output"):
                    messages.append({"role": "assistant", "content": example["output"]})

        # Add additional message chain (user/assistant turns from the editor).
        # Render via the shared helper so each turn's Jinja handling matches
        # rule_prompt: spaces in var names, dotted names, and syntax-error
        # fallback are all covered.
        if self._messages:
            for msg in self._messages:
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if role == "system":
                    continue  # Already handled above
                if content.strip():
                    try:
                        rendered = self._render_template(content, safe_context, kwargs)
                    except JudgeTemplateRenderError:
                        raise
                    except Exception:  # noqa: BLE001 - logged; raw turn as on dev
                        _log_template_fallback(content, "message", "sent_unrendered")
                        rendered = content
                    messages.append({"role": role, "content": rendered})

        # Add the main eval user message (rendered prompt + multimodal)
        messages.append(
            {
                "role": "user",
                "content": user_content,
            },
        )
        logger.info(
            "custom_prompt_eval_llm_call_start",
            model=effective_model,
            provider=self.provider,
            message_count=len(messages),
            has_media=bool(media_blocks),
            detected_modalities=(
                list(detected_media_types.values()) if detected_media_types else []
            ),
            **routed_log_fields,
        )

        # Neither of the two ways to the model below cleans what it is given.
        messages = hide_credentials_in_messages(messages)
        try:
            if self._is_turing:
                try:
                    from ee.turing.client import TuringClient
                except ImportError:
                    if settings.DEBUG:
                        logger.warning(
                            "Could not import ee.turing.client", exc_info=True
                        )
                    return None

                turing_client = TuringClient()
                # TuringClient handles model upgrade (e.g. turing_large → turing_large_xl
                # for audio/pdf) and modality validation internally.
                chat_completion_response = turing_client.chat_completion(
                    model=effective_model,
                    messages=messages,
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                    response_format=response_format_schema(
                        self._output_type,
                        getattr(self, "_choices", None),
                        multi_choice=bool(getattr(self, "_multi_choice", False)),
                    ),
                    knowledge_base_id=self.knowledge_base_id,
                    check_internet=self.check_internet,
                    detected_media_types=detected_media_types,
                )
                if is_blank(chat_completion_response):
                    raise EmptyCompletionError()
                self.token_usage.update(turing_client.token_usage)
                self.cost.update(turing_client.cost)
            else:
                chat_completion_response = self.call_llm(
                    prompt=messages,
                    provider=self.provider,
                    response_format=response_format_schema(
                        self._output_type,
                        getattr(self, "_choices", None),
                        multi_choice=bool(getattr(self, "_multi_choice", False)),
                    ),
                )

            logger.info(
                "custom_prompt_eval_llm_raw_response",
                response_length=len(str(chat_completion_response)),
            )

            chat_completion_response_json = extract_dict_from_string(
                chat_completion_response
            )

            logger.info(
                "custom_prompt_eval_parsed_result",
                result_type=type(chat_completion_response_json.get("result")).__name__,
            )

        except EmptyCompletionError:
            raise
        except Exception as e:
            error_msg = str(e)
            # Log everything needed for production debugging
            logger.error(
                "custom_prompt_eval_error",
                error=error_msg,
                error_type=type(e).__name__,
                model=effective_model,
                provider=self.provider,
                is_turing=self._is_turing,
                output_type=self._output_type,
                message_count=len(messages),
                has_media=bool(media_blocks),
                detected_modalities=(
                    list(detected_media_types.values()) if detected_media_types else []
                ),
                required_keys=required_keys,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                has_knowledge_base=bool(self.knowledge_base_id),
                check_internet=self.check_internet,
                has_few_shot=bool(self._few_shot_examples),
                rendered_prompt_length=len(rendered_prompt) if rendered_prompt else 0,
                exc_info=not isinstance(e, ProviderRequestRefusalError),
                **routed_log_fields,
            )
            try:
                from ee.turing.client import ModalityNotSupportedError
            except ImportError:
                ModalityNotSupportedError = Exception

            if isinstance(e, (ModalityNotSupportedError, ProviderRequestRefusalError)):
                raise
            managed_error_cls: type[BaseException] | None = None
            try:
                from ee.licensing.activation_client import (
                    ManagedServiceError as _ManagedServiceError,
                )

                if isinstance(_ManagedServiceError, type) and issubclass(
                    _ManagedServiceError, BaseException
                ):
                    managed_error_cls = _ManagedServiceError
            except ImportError:
                managed_error_cls = None
            if managed_error_cls is not None and isinstance(e, managed_error_cls):
                code = getattr(e, "code", "") or ""
                model_label = (
                    effective_model
                    or getattr(self, "_model", None)
                    or getattr(self, "model_name", None)
                    or "This Turing model"
                )
                if code in ("NO_ENTERPRISE_LICENSE", "FEATURE_DENIED"):
                    raise ValueError(
                        f"{model_label} is not enabled on this install ({code}); "
                        "use a decision model or your own provider key."
                    ) from e
                if code == "ACTIVATION_FAILED":
                    raise ValueError(
                        f"{model_label} could not be activated on this install ({code}); "
                        "check license activation or use a decision model or your own provider key."
                    ) from e
                detail = str(e).strip()
                raise ValueError(
                    detail
                    or f"{model_label} is unavailable on this install ({code or 'managed_service_error'})."
                ) from e
            if not self._is_turing:
                # Customer models: surface the actual error so they can debug
                raise ValueError(error_msg) from e
            raise ValueError(
                "Uh-oh! We ran into an error while running the evaluation. Please try again."
            ) from e

        end_time = time.time()
        eval_runtime_ms = int((end_time - start_time) * 1000)

        metadata = json.dumps(
            {
                "usage": {
                    "completion_tokens": self.token_usage["completion_tokens"],
                    "prompt_tokens": self.token_usage["prompt_tokens"],
                    "total_tokens": self.token_usage["total_tokens"],
                },
                "cost": {
                    "total_cost": self.cost["total_cost"],
                    "prompt_cost": self.cost["prompt_cost"],
                    "completion_cost": self.cost["completion_cost"],
                },
                "response_time": eval_runtime_ms,
                "truncated": bool(truncated_fields),
                "truncated_fields": truncated_fields,
                "explanation": chat_completion_response_json["explanation"],
                # "data": chat_history,
            }
        )

        result_value = chat_completion_response_json["result"]
        try:
            result_value = self._normalize_and_validate_result(result_value)
        except ValueError as exc:
            # Only contract diagnostics: no judge value, explanation, prompt,
            # credentials or traceback locals belong in this event.
            logger.error(
                "custom_prompt_eval_error",
                phase="result_validation",
                error=str(exc),
                error_type=type(exc).__name__,
                model=effective_model,
                provider=self.provider,
                output_type=self._output_type,
                result_type=type(result_value).__name__,
                **routed_log_fields,
            )
            raise
        if self._output_type in ("score", "numeric"):
            result_value = clamp_unit_score(result_value)

        llm_eval_result: EvalResult = {
            "name": self.name,
            "display_name": self.display_name,
            "data": {"result": result_value},
            "failure": (
                result_value < self._fractional_score_threshold
                if self._fractional_score_threshold is not None
                else result_value == "Fail"
            ),
            "metadata": metadata,
            "reason": chat_completion_response_json["explanation"],
            "runtime": eval_runtime_ms,
            "model": effective_model,
            "metrics": [
                {
                    "id": "custom_eval_score",
                    "value": result_value if result_value is not None else 0.0,
                }
            ],
            "datapoint_field_annotations": None,
        }

        logger.info(
            "custom_prompt_eval_complete",
            result_type=type(result_value).__name__,
            failure=llm_eval_result["failure"],
            runtime_ms=eval_runtime_ms,
            model=effective_model,
            **routed_log_fields,
        )

        return llm_eval_result
