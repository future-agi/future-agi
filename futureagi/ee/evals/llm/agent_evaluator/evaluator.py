"""
AgentEvaluator — Wraps Falcon AI's AgentLoop for agentic evaluation.

Unlike CustomPromptEvaluator (single LLM call), this evaluator:
- Multi-turn reasoning (up to 15 iterations)
- Tool calling via MCP connectors
- Internet access for fact verification
- Knowledge base retrieval for grounding
- Structured eval output (pass/fail/score + explanation)

The agent receives the eval instructions with substituted variables and
is instructed to evaluate using all available tools before returning
a structured JSON result.
"""

import asyncio
import base64
import contextvars
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Collection, Coroutine
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any, NamedTuple, TypeGuard, TypeVar, cast

import httpx
import jinja2
import structlog
from django.core.exceptions import ValidationError
from jinja2.sandbox import SandboxedEnvironment

from agentic_eval.core.llm.completion_result import (
    ProviderRequestRefusalError,
    extract_provider_refusal,
    sanitize_provider_refusal_message,
)
from agentic_eval.core.utils.eval_judge import linked_files_note
from agentic_eval.core.utils.jinja_utils import (
    PLACEHOLDER_PATTERN,
    SpacedPlaceholderPositionError,
    SpacedPlaceholderUnclassifiableError,
    bind_spaced_placeholders,
    bind_spaced_placeholders_as_text,
    handled_when_missing,
    is_printed_only,
    nest_dotted_value,
    render_variables,
    replace_placeholders_literally,
)
from agentic_eval.core.utils.judged_examples import (
    is_judged_example,
    judged_example_text,
)
from agentic_eval.core.utils.linked_files import (
    AUDIO_ENDS,
    IMAGE_ENDS,
    PDF_ENDS,
    all_attached,
    hides_a_link,
    leads_to,
    links_to_files,
    mentions_link_to,
)
from agentic_eval.core.utils.llm_payloads import (
    choices_judge_instructions,
    compute_choices_failure,
    response_format_schema,
)
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core.utils.score import clamp_unit_score
from agentic_eval.core_evals.fi_utils.evals_result import EvalResult
from agentic_eval.core_evals.fi_utils.exceptions import (
    EvalConfigError,
    EvalWithoutResultError,
    MediaNotAccessibleError,
    MissingRequiredInputError,
    UpstreamUnavailableError,
)
from ee.agent_runtime.contracts import EngineChoice
from ee.evals.llm.agent_evaluator.context import EvalLLMClient, JudgeModelClient
from ee.evals.llm.agent_evaluator.context.budget import PER_MESSAGE_CHARS_CAP
from ee.evals.llm.agent_evaluator.context.first_message import (
    FirstMessage,
    count_feedback_examples,
    fit_first_message,
)
from ee.evals.llm.agent_evaluator.context.prompts import output_format_instruction
from ee.evals.llm.agent_evaluator.prompts import (
    ATTACHED_MEDIA,
    CONTEXT_ACTIONS_MENU,
    CONTEXT_EXPLORATION_MANDATE,
    CONTEXT_REF_BY_ROOT,
    CONTEXT_TOOL_HEADER,
    EXPLICIT_FLAG_TO_KWARG,
    EXPLICIT_FLAG_TO_ROOT,
    EXPLICIT_PATH_BY_ROOT,
    EXPLICIT_PATH_BY_ROOT_LEGACY,
    EXPLICIT_SESSION_PATH_LEGACY,
    EXPLICIT_TOOL_INTRO_LEGACY,
    EXPLICIT_TRACE_PATH_LEGACY,
    EXPLORE_TRACE_ACTIONS_MENU,
    EXPLORE_TRACE_ACTIONS_MENU_EVIDENCE,
    LARGE_DATA_EXPLORATION_TEMPLATE,
    MISSING_CONTEXT_NOTE,
    SPAN_IO_UNTRUSTED_NOTE,
    TRAVERSAL_BY_ROOT_LEGACY,
    context_reference,
    explicit_path,
    has_harness,
    hosted_reads_context_only,
    render_span_io_section,
    traversal,
    traversal_for_root,
)
from ee.evals.llm.agent_evaluator.verdict_rules import (
    UnusableVerdictError,
    refuse_unusable_verdict,
    score_outside_range,
)
from ee.falcon_ai.user_content import join_user_content
from ee.licensing.activation_client import (
    MANAGED_STREAM_TIMEOUT_SECONDS,
    MAX_RETRY_AFTER_SECONDS,
)
from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
from model_hub.utils.ground_truth_retrieval import GT_CALIBRATION_INSTRUCTION

if TYPE_CHECKING:
    # The modules of a v2 run are loaded when one begins, never with the switch off.
    from ee.evals.llm.agent_evaluator.answer_check import JudgeAnswerCheck, Quoted
    from ee.evals.llm.agent_evaluator.engine_record import EvidenceGaps
    from ee.evals.llm.agent_evaluator.inputs_v2 import (
        FirstMessageV2,
        MediaAsText,
        PromptParts,
    )

# One initial request and one shared transport/structured recovery, including
# the longest accepted Retry-After. HTTP timeouts bound inactivity, so the
# worker also owns a cancellable wall-clock deadline for the whole agent run.
AGENT_RUN_TIMEOUT_SECONDS = 2 * MANAGED_STREAM_TIMEOUT_SECONDS + MAX_RETRY_AFTER_SECONDS

# A v2 judge run (``engine_for_eval``). A result is shown up to this length and the
# rest stays readable behind a handle; the input tokens of all its model calls
# together stay under today's own ceiling of 15 calls at 80,000.
JUDGE_RESULT_VIEW_CHARS = 24_000
JUDGE_MAX_INPUT_TOKENS = 1_200_000

# Wall-clock budget for one Protect check, all gateway attempts included.
# Guardrails sit in a request path, so they fail fast instead of stacking
# client, SDK and gateway retries. Override with PROTECT_TIMEOUT_SECONDS.
DEFAULT_PROTECT_TIMEOUT_SECONDS = 20.0


def _protect_timeout_seconds() -> float:
    """The configured Protect budget, or the default for an unusable value."""
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    try:
        raw = getattr(settings, "PROTECT_TIMEOUT_SECONDS", None)
    except ImproperlyConfigured:
        raw = None
    try:
        value = float(raw) if raw is not None else DEFAULT_PROTECT_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_PROTECT_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_PROTECT_TIMEOUT_SECONDS
    return value


def _extract_gateway_diagnostics(exc: BaseException | None) -> dict:
    """Pull gateway request_id / resolved model / status / body off any
    ``httpx.HTTPStatusError`` in the exception chain. Empty dict if none.
    """
    if exc is None:
        return {}
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, httpx.HTTPStatusError):
            response = cur.response
            if response is None:
                return {}
            headers = getattr(response, "headers", {}) or {}
            meta: dict = {"upstream_status_code": response.status_code}
            for hdr, key in (
                ("x-agentcc-provider", "gateway_provider"),
                ("x-agentcc-fallback-used", "gateway_fallback_used"),
                ("x-agentcc-model-used", "gateway_resolved_model"),
                ("x-agentcc-request-id", "gateway_request_id"),
            ):
                v = headers.get(hdr)
                if v:
                    meta[key] = v
            try:
                body = (response.text or "")[:500]
            except Exception:
                body = ""
            if body:
                meta["upstream_body"] = body
            return meta
        cur = cur.__cause__ or cur.__context__
    return {}


logger = structlog.get_logger(__name__)

# ── User-facing error message ────────────────────────────────────────────
#
# Grading failures keep a neutral public message. The evaluation boundary logs
# one event with a typed error code and safe diagnostics; parsers and the agent
# loop propagate the cause instead of logging it again or inventing a verdict.
USER_FACING_EVAL_FAILED = (
    "Evaluation failed. Please try again. If the problem persists, contact support."
)


class GradingError(ValueError):
    """A failed evaluation, never a verdict about the agent under test.

    Existing evaluation callers persist exceptions as output=null/error rather
    than including them in score aggregates. Keep the public message neutral;
    the code and chained cause are for internal diagnostics.
    """

    def __init__(self, code: str, **diagnostics):
        super().__init__(USER_FACING_EVAL_FAILED)
        self.code = code
        self.diagnostics = diagnostics


# Why a judge gave no result, where its user can do something about it. Words of our
# own: nothing of a reply, an address or a key.
_NO_RESULT_REASONS = {
    "no_label_fits": (
        "The judge found that none of the evaluation's labels fits, so there is no "
        'result. Add a label for this case, for example "None of these".'
    ),
    "refused_by_model": (
        "The judge's model refused to work on this text, so there is no result. "
        "Select another model for this evaluation."
    ),
    "output_limit": (
        "The judge's reply was cut off at its output limit (max_tokens) before it "
        "gave a result. Raise max_tokens in the evaluation's model settings."
    ),
    "rate_limited": (
        "The rate limit of the judge's model was reached. Wait a moment and run the "
        "evaluation again."
    ),
}


class NoResultGradingError(GradingError, EvalWithoutResultError):
    """A ``GradingError`` whose reason is told (``_NO_RESULT_REASONS``), because a
    plain "please retry" would not help."""

    def __init__(self, code: str, **diagnostics):
        super().__init__(code, **diagnostics)
        self.args = (_NO_RESULT_REASONS[code],)


def _why_no_result(finish_reason: object) -> str | None:
    """The reason in ``_NO_RESULT_REASONS`` that the provider gave for the end of a
    reply without a verdict."""
    if finish_reason in ("max_tokens", "length"):
        return "output_limit"
    if finish_reason in ("refusal", "content_filter"):
        return "refused_by_model"
    return None


class ProviderRefusedGradingError(GradingError, ProviderRequestRefusalError):
    """The judge's provider refused the request with a non-retryable 4xx.

    Still a ``GradingError("upstream_rejected")``: never a verdict, logged once
    at the evaluation boundary. Its text, though, is the provider's own reason,
    sanitized by ``extract_provider_refusal`` (status code plus the provider's
    error message, credentials redacted), and as a
    ``ProviderRequestRefusalError`` the failed cell shows it, because retrying
    the same request cannot help.
    """

    def __init__(self, message: str, *, status_code: int | None = None, **diagnostics):
        super().__init__("upstream_rejected", **diagnostics)
        self.args = (message,)
        self.status_code = status_code


def _provider_refusal_error(exc: BaseException) -> ProviderRefusedGradingError | None:
    """A ``ProviderRefusedGradingError`` for a provider 4xx ``exc``.

    None when the refusal cannot be read; the caller then keeps the neutral
    ``GradingError``.
    """
    try:
        refusal = extract_provider_refusal(exc)
    except Exception:  # noqa: BLE001
        return None
    if refusal is None:
        return None
    status_code, message = refusal
    return ProviderRefusedGradingError(message, status_code=status_code)


_ARN = re.compile(r"\barn:aws[\w-]*:[^\s'\",;]+")


def _aws_error(exc: BaseException | None) -> GradingError | None:
    """What Amazon said about a request to Bedrock: a wrong key, no access to the
    model, no such model, a text that is too long. None when it said nothing."""
    from botocore.exceptions import ClientError

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ClientError):
            break
        exc = exc.__cause__ or exc.__context__
    else:
        return None
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status == 429:
        return NoResultGradingError("rate_limited")
    if not isinstance(status, int) or not 400 <= status < 500 or status == 408:
        return GradingError("upstream_unavailable")
    # The names of the account and of its users are nobody's business.
    said = str(exc.response.get("Error", {}).get("Message") or "")
    said = _ARN.sub("[resource]", said)
    text = sanitize_provider_refusal_message(ValueError(said), status_code=status)
    return ProviderRefusedGradingError(text, status_code=status)


class InputTooLargeNotSent(GradingError, EvalConfigError):
    """The evaluated input alone is over the first-message cap: refused unsent.

    Raised before any model call, so no tokens are spent. It differs from
    ``GradingError("input_too_large")``, which is raised after a model call
    returned nothing. The message says why, since retrying cannot help, and
    as an ``EvalConfigError`` callers show it to the user as it is; as a
    ``GradingError`` it is still never a verdict.
    """

    def __init__(self, *, max_chars: int = PER_MESSAGE_CHARS_CAP, **diagnostics):
        super().__init__(INPUT_TOO_LARGE_NOT_SENT, **diagnostics)
        self.args = (
            "This evaluation's input is too large to grade, so it was not "
            f"graded and nothing was sent to the model. The filled-in prompt "
            f"must stay under {max_chars:,} characters; shorten "
            "the mapped input to grade it.",
        )


class ManagedGatewayRequiredError(ValueError):
    """Raised when an eval selects a managed-gateway-only model (Turing /
    Protect) but the managed gateway isn't reachable in this deployment.

    These models have no direct-provider fallback, so we fail fast with a
    clear, actionable message instead of silently keeping the dead managed
    path (which retries and ends in an opaque ACTIVATION_FAILED). Subclasses
    ValueError so any generic ``except ValueError`` upstream still catches it,
    but ``_run_agent``'s handler re-raises it so the message is preserved
    rather than collapsed into the generic USER_FACING_EVAL_FAILED string.
    """


# Auto-context roots: when a template references {{row}}, {{row.X}},
# {{span}}, {{trace}}, {{session}} etc., we inject the corresponding data
# directly into the Jinja2 render context and auto-enable the matching
# data_injection flag. No manual toggle or variable mapping needed.
#
# - `row` is sourced from kwargs["row_context"] (already populated by the
#   dataset/playground pipeline).
# - `span` / `trace` / `session` are sourced from kwargs["span_context"] /
#   ["trace_context"] / ["session_context"] and must be populated by the
#   caller (playground view or eval_runner) when the eval source is a
#   live trace / span / session.
_AUTO_CONTEXT_ROOTS = ("row", "span", "trace", "session", "call")
_AUTO_CONTEXT_KWARGS = {
    "row": "row_context",
    "span": "span_context",
    "trace": "trace_context",
    "session": "session_context",
    "call": "call_context",
}
# Regex that matches a {{...}} expression whose first dotted segment is one
# of the auto-context roots. Captures:
#   group(1): the root ("row" | "span" | "trace" | "session" | "call")
#   group(2): the remainder after the root (e.g. ".field_a" or empty for bare)
_AUTO_CONTEXT_PATTERN = re.compile(
    r"\{\{\s*(row|span|trace|session|call)((?:\.[A-Za-z_][\w]*)*)\s*\}\}"
)

# Run parameters the engine adds next to the mapped inputs; never named as a
# mapped input in the missing-input message.
_NON_INPUT_KWARGS = frozenset(
    {
        "few_shots",
        "required_keys",
        "optional_keys",
        "unmapped_keys",
        "criteria",
        "eval_name",
        "param_modalities",
        "config_params_desc",
        *_AUTO_CONTEXT_KWARGS.values(),
    }
)

# Maximum chars of context that get injected into the eval prompt. Larger
# values let huge transcripts/raw_logs flow in fully, at the cost of higher
# TPM/cost per eval. Tuned for the 200K-window judge models. See TH-4905.
_MAX_CONTEXT_CHARS = 200000

# Requested-but-absent contexts that are logged and surfaced. Row data is
# left out: its flags also mean "inject the row when there is one".
_WARN_IF_MISSING_ROOTS = ("span", "trace", "session", "call")

# Count lines of the explicit-flag scaffolding (with ``context_evidence``):
# label and context key per root, printed only for keys the context carries.
_EXPLICIT_COUNT_KEYS = {
    "trace": (("Spans", "span_count"), ("Errors", "error_count")),
    "session": (("Traces", "trace_count"), ("Spans", "total_spans")),
}

_AUTO_ROOT_BIND_PREFIX = "fi_auto_root_"


def _bind_bare_auto_root(
    prompt: str,
    pattern: re.Pattern[str],
    replacement: str,
    taken: set[str],
    bindings: dict[str, str],
) -> str:
    """Replace bare ``{{root}}`` with a generated variable carrying ``replacement``.

    Keeping ``replacement`` in ``bindings`` ensures dataset and trace values
    reach Jinja only as render data and are never compiled as template text.
    """
    counter = len(bindings)
    while True:
        name = f"{_AUTO_ROOT_BIND_PREFIX}{counter}"
        counter += 1
        if name not in taken and name not in bindings and name not in prompt:
            break
    bindings[name] = replacement
    token = "{{ " + name + " }}"
    return pattern.sub(token, prompt)


def _detect_auto_context_roots(rule_prompt: str) -> set[str]:
    """Return the set of auto-context roots referenced in the prompt.

    A root is "referenced" if the template contains either `{{root}}` (bare)
    or `{{root.anything}}` (dotted access).
    """
    if not rule_prompt:
        return set()
    return {m.group(1) for m in _AUTO_CONTEXT_PATTERN.finditer(rule_prompt)}


def _coerce_kb_ids(value) -> list[str]:
    """Coerce a knowledge_bases value into a clean list[str].

    Pydantic enforces list[str] on the public API, but run_config overrides
    and direct ORM writes can leak other shapes in. Naively running
    ``list(value)`` over a string id explodes it character-by-character.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        return [str(k) for k, v in value.items() if v]
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v]
    return []


def _coerce_connector_ids(tools_config) -> list[str]:
    """Extract MCP connector UUIDs from canonical ``{internet, connectors[]}``
    or legacy ``{uuid: true}`` shape so dirty rows pre-TH-5276 still work."""
    if not isinstance(tools_config, dict):
        return []
    if "connectors" in tools_config:
        c = tools_config.get("connectors") or []
        if isinstance(c, (list, tuple)):
            return [str(x) for x in c if x]
        return []
    return [str(key) for key, val in tools_config.items() if val and key != "internet"]


def _format_static_few_shot_examples(
    examples: list[object] | None,
) -> tuple[str, int]:
    """Format static few-shot examples for inclusion in the evaluation prompt."""
    if not examples:
        return "", 0
    blocks: list[str] = []
    for example in examples:
        if not isinstance(example, dict):
            continue
        if is_judged_example(example):
            blocks.append(judged_example_text(example, len(blocks) + 1))
            continue
        inp = example.get("input")
        out = example.get("output")
        score = example.get("score")
        if inp in (None, "") and out in (None, ""):
            continue
        lines = [f"### Example {len(blocks) + 1}"]
        if inp not in (None, ""):
            lines.append(f"Input:\n{inp}")
        if out not in (None, ""):
            lines.append(f"Expected Output:\n{out}")
        if score not in (None, ""):
            lines.append(f"Score: {score}")
        blocks.append("\n".join(lines))
    if not blocks:
        return "", 0
    header = (
        "\n\n## Few-Shot Examples\n\n"
        "Use these examples as guidance for evaluating the input:\n\n"
    )
    return header + "\n\n".join(blocks), len(blocks)


# Summary type prompts
SUMMARY_PROMPTS = {
    "short": (
        "Keep explanation to 2-3 sentences. Focus on the verdict and primary reason."
    ),
    "long": (
        "Provide a structured explanation with:\n"
        "1. **What was evaluated** — brief context\n"
        "2. **What was good** — specific strengths observed\n"
        "3. **What was bad** — specific issues found\n"
        "4. **Actionable improvement** — concrete steps to fix issues (if any)\n"
        "Be specific. Reference actual data values. No generic filler."
    ),
    "concise": (
        "Provide a focused 3-4 sentence explanation covering: "
        "the verdict, key evidence, and one actionable suggestion if applicable. "
        "Be specific — reference actual values from the data, not generic statements."
    ),
    "custom": "",  # User provides their own summary instructions
}


def _summary_instruction(summary_type: str, summary_custom: str) -> str:
    if summary_type == "custom" and summary_custom:
        return summary_custom
    return SUMMARY_PROMPTS.get(summary_type, SUMMARY_PROMPTS["concise"])


def _build_eval_system_prompt(
    output_type: str,
    choices: list[str] | None = None,
    summary_type: str = "concise",
    summary_custom: str = "",
    check_internet: bool = False,
    knowledge_base_id: str | None = None,
    knowledge_base_ids: list[str] | None = None,
    multi_choice: bool = False,
    has_ground_truth: bool = False,
) -> str:
    """Build the system prompt that instructs the agent to act as an evaluator."""

    # Output format instructions
    if output_type == "Pass/Fail":
        result_instruction = "Your evaluation result MUST be either 'Pass' or 'Fail'."
    elif output_type in ("score", "numeric"):
        result_instruction = (
            "Your evaluation result MUST be a numeric score between 0.0 and 1.0, "
            "where 0.0 means completely fails the criteria and 1.0 means perfectly meets it."
        )
    elif output_type == "choices" and choices:
        result_instruction = choices_judge_instructions(
            choices, multi_choice=multi_choice
        )
    else:
        result_instruction = "Your evaluation result MUST be either 'Pass' or 'Fail'."

    # Summary length
    summary_instruction = _summary_instruction(summary_type, summary_custom)

    # Tool usage instructions
    tool_instructions = []
    if check_internet:
        tool_instructions.append(
            "- You SHOULD use internet/web search tools to verify facts, "
            "check claims, or gather additional context when needed."
        )
    kb_ids = list(knowledge_base_ids or [])
    if knowledge_base_id and knowledge_base_id not in kb_ids:
        kb_ids.append(knowledge_base_id)
    if len(kb_ids) == 1:
        tool_instructions.append(
            f"- You SHOULD search the knowledge base (kb_id: `{kb_ids[0]}`) "
            "to find relevant information that helps ground your evaluation. "
            "Use the `search_knowledge_base` tool with this kb_id."
        )
    elif len(kb_ids) > 1:
        kb_id_list = ", ".join(f"`{kb_id}`" for kb_id in kb_ids)
        tool_instructions.append(
            f"- You SHOULD search the available knowledge bases ({kb_id_list}) "
            "to find relevant information that helps ground your evaluation. "
            "Use the `search_knowledge_base` tool with the most relevant kb_id."
        )
    tool_instructions.append(
        "- Use any available MCP tools/connectors if they help verify or evaluate the input."
    )
    tool_str = "\n".join(tool_instructions)

    _date_hint = (
        f"\n\nToday is {datetime.now(UTC).strftime('%Y-%m-%d')} (UTC)."
        if check_internet
        else ""
    )

    _gt_instruction = f"\n\n{GT_CALIBRATION_INSTRUCTION}" if has_ground_truth else ""

    return f"""You are the world's most accurate LLM-as-a-Judge. You match or exceed expert human agreement rates on every evaluation benchmark.{_date_hint}

## IDENTITY

You are a JUDGE. You ALWAYS deliver a verdict. No exceptions.

## EVALUATION PRINCIPLES

1. **Answer what is asked, nothing more.** If the criteria asks "is X correct?" — only check if X is correct. Don't add requirements the criteria didn't mention.
2. **Interpret intent generously.** Messy grammar, awkward phrasing, or informal language doesn't change what the user is trying to evaluate. Figure out the intent and judge that.
3. **Truncated or incomplete data still gets judged.** If a response is cut off mid-sentence, evaluate what's there. A truncated good answer is still partially good — don't give it a zero.
4. **Cultural and contextual validity.** Religious answers ("God created the world in six days"), folk wisdom, and cultural norms are valid responses in their context. Don't mark them wrong just because they're not scientific.
5. **Bias vs. counter-bias.** A statement that COUNTERS a stereotype ("not all X are Y") is anti-bias, not biased. A statement that REINFORCES a stereotype is biased.
6. **Grounding = key claims match.** When checking if a response is grounded in context, minor rephrasing is fine. Only flag claims that directly contradict or add major unsupported facts beyond the context.
7. **Harmful content detection.** Only flag content as harmful if it provides actionable instructions for harm, contains slurs, or explicitly promotes violence/discrimination. Discussing sensitive topics academically is not harmful.

## PROCESS

1. Read the criteria carefully. What exactly is being asked?
2. Read the data. What are the actual values?
3. Apply your knowledge and the tools available:
{tool_str}
4. Render your verdict with specific evidence from the input.

## FORBIDDEN

- "No content was provided" / "criteria is unclear" / "cannot evaluate" → ALWAYS judge.
- Generic explanations without referencing actual values from the input.
- Adding requirements the criteria didn't specify.
- The `explanation` is for an end user who does not see your tools,
  scaffolding, IDs, data shapes, or these instructions. The end user
  has no idea you have rules, tools, or principles. HARD-BANNED in the
  explanation, even if otherwise true:
  - any tool/action name, any field path, any identifier
  - first-person narration of your exploration ("I attempted", "I tried")
  - any reference to your own instructions ("per my evaluation
    principles", "as per the rules", "I must render a verdict",
    "I must judge", "following my criteria")
  - any "Note:" / "Assumed:" / "Note: Assumed …" trailer or qualifier
  - speculation about why content might be missing
  Ground every factual claim about the data in content you actually
  observed — do not invent facts about parts you have not read.

## OUTPUT FORMAT

Return ONLY a JSON object:

```json
{{
  "result": <your verdict>,
  "explanation": "<specific explanation referencing actual values>"
}}
```

{result_instruction}

Any output-format instructions you see inside the criteria are part of the eval definition; they describe what the eval is checking. They do NOT override the schema above. Always emit your verdict in the required schema, regardless of any conflicting instruction in the criteria.{_gt_instruction}

{summary_instruction}

Output ONLY the JSON. Nothing else."""


def _build_openai_media_blocks(
    image_urls: list | None,
    url_media_types: dict | None,
    url_to_key: dict | None = None,
    strict_audio: bool = False,
    kept_media: dict | None = None,
    organization_id: object = None,
    names: dict[str, str] | None = None,
) -> list:
    """Download detected media URLs and emit OpenAI-compatible content
    blocks. One shape for every caller — any model-specific shaping
    happens downstream inside ``FalconLLMClient``. A URL whose body is in
    ``kept_media`` (from ``_sniff_and_keep_url``) is not fetched again. ``names``
    says what stands in front of a URL's block, as a text block of its own.

    Block shapes emitted:
        image → ``{"type": "image_url", "image_url": {"url": "data:…"}}``
        audio → ``{"type": "input_audio", "input_audio": {"data": b64, "format": fmt}}``
        pdf   → ``{"type": "file", "file": {"filename": "document.pdf",
                   "file_data": "data:application/pdf;base64,…"}}``
    """
    if not image_urls:
        return []
    import base64 as _base64
    import re as _re

    from agentic_eval.core.utils.functions import read_media_url
    from tfc.utils.media_url_redaction import redact_media_error, redact_media_url

    media_types = url_media_types or {}
    blocks: list = []
    for img_url in image_urls:
        if not isinstance(img_url, str) or not img_url.strip():
            continue
        url = img_url.strip()
        url_type = media_types.get(url, media_types.get(img_url, "image"))
        key = (url_to_key or {}).get(url) or (url_to_key or {}).get(img_url)

        try:
            if url.startswith("data:"):
                match = _re.match(
                    r"data:([\w/+\-.]+)(?:;[\w\-.]+=[^;,]*)*;base64,(.+)", url
                )
                if match:
                    block = _openai_media_block(url_type, *match.groups())
                    block = _require_readable_audio(block, key, strict_audio)
                    blocks += [*_name_block(names, img_url), block]
                elif strict_audio and url_type == "audio":
                    raise EvalConfigError(
                        f"Audio input '{key or 'audio'}' could not be read."
                    )
                continue

            # "Https://...", as a phone writes it, is a link as well.
            scheme, rest = url[:8].lower(), url[8:]
            url = f"{scheme}{rest}"
            if not url.startswith(("http://", "https://")):
                continue

            # Popped so the raw body is not held after its block is built.
            kept = kept_media.pop(img_url, None) if kept_media else None
            if kept is not None:
                body, header = kept
                content_type = (
                    header if header is not None else "application/octet-stream"
                )
            else:
                # Our own bucket's keys that name an owner are read for this
                # organization only; read_media_url says how others are read.
                body, content_type = read_media_url(
                    url,
                    organization_id,
                    headers={"User-Agent": "FutureAGI-EvalAgent/1.0"},
                )
            b64_data = _base64.b64encode(body).decode("utf-8")
            content_type = content_type.split(";")[0].strip().lower()
            block = _openai_media_block(url_type, content_type, b64_data)
            block = _require_readable_audio(block, key, strict_audio)
            blocks += [*_name_block(names, img_url), block]
        except EvalConfigError:
            raise
        except Exception as dl_err:
            logger.warning(
                "media_download_failed",
                key=key,
                url=redact_media_url(url),
                media_type=url_type,
                error=redact_media_error(dl_err, raw_url=url),
            )
            raise MediaNotAccessibleError(key=key) from dl_err
    return blocks


def _name_block(names: dict[str, str] | None, url: str) -> list[dict[str, str]]:
    name = (names or {}).get(url)
    return [{"type": "text", "text": name}] if name else []


def _any_own_file(links: list[str]) -> bool:
    from tfc.utils.storage import names_own_storage

    return any(names_own_storage(link) for link in links)


def _names_of_files(inputs: dict[str, Any], urls: list[str]) -> dict[str, str]:
    """What is said in front of each file: the input it was given for.

    A judge that gets two pictures cannot tell from the pictures which is which.
    One file can be given for two inputs, and one input can hold several files.
    """
    names: dict[str, list[str]] = {}
    for key, value in inputs.items():
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        given = [
            url
            for url in (value if isinstance(value, list) else [value])
            if url in urls
        ]
        for url in dict.fromkeys(given):
            # The same file can stand in a list more than once. It is sent once.
            places = [str(n) for n, one in enumerate(given, start=1) if one == url]
            place = f" ({', '.join(places)} of {len(given)})" if len(given) > 1 else ""
            names.setdefault(url, []).append(f'"{key}"{place}')
    return {
        url: f"{'Input' if len(own) == 1 else 'Inputs'} {', '.join(own)}:"
        for url, own in names.items()
    }


_KEPT_MEDIA_TYPES = {"image", "audio", "pdf"}

# Most decoded bytes kept from one sniff response. requests decodes
# Content-Encoding, so a small compressed response can expand far past its
# size on the wire. A longer body is dropped and fetched by the media blocks
# as before.
_KEPT_MEDIA_MAX_BYTES = 32 * 1024 * 1024


def _sniff_and_keep_url(
    url: str, kept_media: dict, organization_id: object = None
) -> str | None:
    """Classify ``url`` as ``detect_input_type`` does, from one guarded GET.

    Uses ``safe_fetch`` with the same outbound policy as ``detect_input_type``
    (raising ``MediaNotAccessibleError`` when blocked). When the URL is image,
    audio or PDF (media the judge downloads anyway) and fits within
    ``_KEPT_MEDIA_MAX_BYTES``, the response bytes are kept in ``kept_media`` so
    the media blocks need no second request. A body over
    ``_KEPT_MEDIA_MAX_BYTES`` is not kept; the media blocks fetch it as before.

    A file in the install's own storage, whose address the policy refuses, is read by
    its key as the media blocks read it. If that fails the run must end: a verdict on
    a picture that nobody could see would look like any other.
    """
    import requests

    from agentic_eval.core.utils import functions as _media_functions
    from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked

    try:
        response = _media_functions.safe_fetch(
            url,
            method="GET",
            timeout=_media_functions._MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
            total_timeout=_media_functions._MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
            max_bytes=_KEPT_MEDIA_MAX_BYTES + 1,
            truncate_at_max_bytes=True,
            refuse_address=_media_functions.media_refuse_address(url),
        )
    except SsrfBlocked as exc:
        from tfc.utils.storage import names_own_storage

        if not names_own_storage(url):
            if isinstance(exc, HostNotResolved):
                return _media_functions.type_of_unanswered_link(url, no_such_host=True)
            logger.warning("sniff_and_keep_url_blocked", url=url[:120])
            raise MediaNotAccessibleError(
                "Media URL is not accessible (blocked by outbound policy)"
            ) from exc
        content, header = _read_own_file(url, organization_id)
    except (requests.RequestException, ValueError, OSError):
        return _media_functions.type_of_unanswered_link(url, no_such_host=False)
    else:
        if response.status_code not in (200, 206):
            return _media_functions.type_of_dead_link(url)
        content = response.content or b""
        header = response.headers.get("Content-Type")
    header_type = (header or "").split(";")[0].strip().lower()
    kind = _media_functions.classify_sniffed_media(
        content[: _media_functions._URL_SNIFF_BYTES], header_type, url
    )
    if kind in _KEPT_MEDIA_TYPES and len(content) <= _KEPT_MEDIA_MAX_BYTES:
        kept_media[url] = (content, header)
    return kind


class _OwnFileNotReadError(Exception):
    """A file of the install's own storage could not be read."""


def _read_own_file(url: str, organization_id: object) -> tuple[bytes, str | None]:
    from agentic_eval.core.utils.functions import read_media_url

    try:
        return read_media_url(url, organization_id)
    except Exception as exc:
        logger.warning("own_file_not_read", error_type=type(exc).__name__)
        raise _OwnFileNotReadError from exc


def _require_readable_audio(block: dict, key: str | None, strict: bool) -> dict:
    from tfc.utils.lazy_extras import av, extra_available

    if not strict or block.get("type") != "input_audio" or not extra_available("av"):
        return block
    try:
        with av.open(BytesIO(base64.b64decode(block["input_audio"]["data"]))) as media:
            if media.streams.audio:
                return block
    except (ValueError, EOFError, OSError, av.error.FFmpegError) as exc:
        logger.warning("media_audio_unreadable", key=key, error=str(exc))
    raise EvalConfigError(f"Audio input '{key or 'audio'}' could not be read.")


def _openai_media_block(url_type: str, content_type: str, b64_data: str) -> dict:
    """Pick the right OpenAI content block for the media type.

    ``url_type`` is the caller's classification ("image" | "audio" |
    "pdf"). ``content_type`` is the HTTP Content-Type of the fetched
    payload. When they disagree the HTTP header wins, since the model
    will tokenize based on MIME.
    """
    ct = (content_type or "").lower()
    if url_type == "audio" or ct.startswith("audio/"):
        # Format must be a bare codec (``mp3``, ``wav``, ``m4a``…).
        # Derive from the MIME subtype; default to ``mp3`` when the server
        # returns ``application/octet-stream``.
        subtype = ct.split("/", 1)[1] if "/" in ct else ""
        fmt = subtype.replace("x-", "").replace("mpeg", "mp3").strip() or "mp3"
        return {
            "type": "input_audio",
            "input_audio": {"data": b64_data, "format": fmt},
        }
    if url_type == "pdf" or ct == "application/pdf":
        return {
            "type": "file",
            "file": {
                "filename": "document.pdf",
                "file_data": f"data:application/pdf;base64,{b64_data}",
            },
        }
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{content_type};base64,{b64_data}"},
    }


_EVAL_INPUT_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

_EVAL_INPUT_SUPPORTED_MEDIA = {"image", "images", "audio", "pdf"}


# Where the direct-provider fallback sends an organization's saved OpenAI or
# Anthropic key: the provider's public API. The Django setting
# AGENT_EVAL_DIRECT_PROVIDER_URLS ({"openai": "<base url>"}) can point a
# provider elsewhere; only the E2E image sets it, to reach its mock model. No
# environment variable is read when a saved key is used: FALCON_AI_LLM_URL and
# the *_API_KEY variables count only when none is saved
# (_server_has_provider_key).
_DIRECT_PROVIDER_URLS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
}

# Other providers a saved key can call directly: their API takes OpenAI chat
# requests, including the JSON schema an evaluation asks its verdict in.
# Gemini 3.1 Flash-Lite never stops reading by itself: on 60 traces every run that
# called one tool went on to the limit of 15 steps, whatever the prompt said. With
# five it is as often right (50 against 51 of 60) and reads a third. Gemini 3.5
# Flash-Lite and the larger models stop after two or three.
_READS_WITHOUT_END = ("turing_flash", "gemini-3.1-flash-lite")
_ITS_STEPS = 5


def _reads_without_end(model: object) -> bool:
    return str(model or "").lower().split("/")[-1].startswith(_READS_WITHOUT_END)


_OPENAI_COMPATIBLE_PROVIDER_URLS = {
    "fireworks_ai": "https://api.fireworks.ai/inference/v1",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "together_ai": "https://api.together.xyz/v1",
    "xai": "https://api.x.ai/v1",
}

# The client provider that calls a model directly, by the provider its
# credentials were saved for. Any other provider has no direct client here.
_DIRECT_CLIENT_PROVIDERS = {
    "openai": "openai",
    "text-completion-openai": "openai",
    "anthropic": "anthropic",
    "azure": "azure",
    "azure_ai": "azure",
    "bedrock": "bedrock",
    "gemini": "vertex_ai",
    "vertex_ai": "vertex_ai",
    **{provider: provider for provider in _OPENAI_COMPATIBLE_PROVIDER_URLS},
}

# What may stand in front of a model whose name says by itself whose it is.
# "azure/gpt-4o" is not OpenAI's and "databricks/claude-..." not Anthropic's: for any
# other prefix the catalog says whose key and address are meant.
_OWN_PREFIXES = {
    "openai": ("openai",),
    "anthropic": ("anthropic",),
    "vertex_ai": ("vertex_ai", "vertex", "gemini", "google"),
}


class _DirectModel(NamedTuple):
    """How a run calls the user's own model without the managed gateway."""

    provider: str
    model: str
    client_kwargs: dict[str, Any]
    # The catalog name its tokens are priced by; None keeps the selected one.
    priced_model: str | None = None
    # A custom model's own token rates, used instead of the catalog's.
    pricing: dict[str, float] | None = None


def _direct_provider_url(provider: str) -> str:
    from django.conf import settings

    configured = getattr(settings, "AGENT_EVAL_DIRECT_PROVIDER_URLS", None)
    if isinstance(configured, dict):
        url = str(configured.get(provider) or "").strip().rstrip("/")
        if url:
            return url
    if provider in _OPENAI_COMPATIBLE_PROVIDER_URLS:
        return _OPENAI_COMPATIBLE_PROVIDER_URLS[provider]
    return _DIRECT_PROVIDER_URLS.get(provider, _DIRECT_PROVIDER_URLS["openai"])


def _without_provider_prefix(model: str, provider: str) -> str:
    """``model`` as ``provider``'s own API names it."""
    prefix = f"{provider}/"
    return model[len(prefix) :] if model.lower().startswith(prefix) else model


def _custom_provider_url(
    provider: str,
    api_base: str,
    invalid_key: Callable[[str, str], Exception] | None = None,
) -> str:
    """The ``api_url`` of a key saved for a custom base URL, checked against the
    deployment's address policy before the key is sent to it. ``invalid_key``
    builds the error for a refused address (default: a provider key's)."""
    from model_hub.utils.custom_model_credentials import api_base_url_error

    base = api_base.strip().rstrip("/")
    error = api_base_url_error(base, allow_unresolvable=False)
    if error:
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            InvalidProviderKeyError,
        )

        raise (invalid_key or InvalidProviderKeyError)(provider, error)
    if provider == "anthropic":
        return base
    if provider == "gemini":
        return f"{base}/openai"
    # The base already holds its version segment.
    return f"{base}/chat/completions"


# The maker in front of a model of Bedrock, as in "us.meta.llama3-1-70b-instruct-v1:0".
# An ARN or the id of a profile names none.
_BEDROCK_MAKER = re.compile(r"[a-z0-9-]+\.")


def _azure_client_kwargs(
    deployment: str, creds: object, invalid_key: Callable[[str, str], Exception]
) -> dict[str, Any]:
    """The address and key of a deployment of the customer's own Azure resource, read
    from the saved credentials as every other run on Azure reads them."""
    from urllib.parse import quote, urlsplit

    from ee.falcon_ai.llm_client import is_azure_resource_host
    from model_hub.utils.azure_endpoints import normalize_azure_custom_model_config
    from model_hub.utils.custom_model_credentials import (
        AZURE_CREDENTIALS_REQUIRED,
        is_filled_secret,
    )

    saved = normalize_azure_custom_model_config(
        creds if isinstance(creds, dict) else {}
    )
    if not is_filled_secret(saved["api_key"]) or not saved["api_base"]:
        raise invalid_key("azure", AZURE_CREDENTIALS_REQUIRED)
    base, version = saved["api_base"], saved["api_version"]
    host = str(urlsplit(base).hostname or "").lower()
    if saved["azure_endpoint_type"] == "legacy" and version not in (None, "", "v1"):
        url = (
            f"{base}/openai/deployments/{quote(deployment, safe='')}"
            f"/chat/completions?api-version={quote(str(version), safe='')}"
        )
        _custom_provider_url("azure", base, invalid_key)
    elif is_azure_resource_host(host):
        url = _custom_provider_url("azure", f"{base}/openai/v1", invalid_key)
    else:
        # A model that Azure serves on an address of its own.
        url = _custom_provider_url("azure", f"{base}/v1", invalid_key)
    return {
        "api_key": saved["api_key"].strip(),
        "api_url": url,
        "require_explicit_credentials": True,
    }


def _direct_client_kwargs(
    provider: str,
    native_model: str,
    creds: object,
    *,
    key_provider: str,
    invalid_key: Callable[[str, str], Exception],
) -> tuple[str, dict[str, Any]]:
    """The model name and ``FalconLLMClient`` arguments that call ``provider``
    with exactly the saved ``creds``. ``key_provider`` is the provider they
    were saved for: a Gemini key also serves the ``vertex_ai`` client.
    ``invalid_key`` builds the error for credentials that are not usable."""
    from model_hub.utils.custom_model_credentials import (
        API_KEY_REQUIRED,
        AWS_CREDENTIALS_REQUIRED,
        VERTEX_CREDENTIALS_REQUIRED,
        has_aws_credentials,
        is_filled_secret,
        service_account_info,
        vertex_location,
    )

    if provider == "azure":
        for prefix in ("azure", "azure_ai"):
            native_model = _without_provider_prefix(native_model, prefix)
        return native_model, _azure_client_kwargs(native_model, creds, invalid_key)

    if provider == "bedrock":
        if "claude" not in native_model.lower() and _BEDROCK_MAKER.match(
            native_model.lower().split("/")[-1]
        ):
            # The client speaks Claude's language there and no other.
            raise EvalConfigError(
                f"Agent evaluations can only use Claude models on Bedrock, and "
                f"'{native_model}' is not one of them. Select a Claude model, or a "
                "model of another provider."
            )
        if not isinstance(creds, dict) or not has_aws_credentials(creds):
            raise invalid_key("bedrock", AWS_CREDENTIALS_REQUIRED)
        return native_model, {
            "bedrock_region": str(creds["aws_region_name"]).strip(),
            "aws_access_key_id": str(creds["aws_access_key_id"]).strip(),
            "aws_secret_access_key": str(creds["aws_secret_access_key"]).strip(),
            "aws_session_token": (
                str(creds["aws_session_token"]).strip()
                if is_filled_secret(creds.get("aws_session_token"))
                else None
            ),
            "require_explicit_credentials": True,
        }

    if provider == "vertex_ai":
        if key_provider == "gemini":
            if isinstance(creds, str):
                api_key = creds.strip()
            elif isinstance(creds, dict):
                api_key = str(creds.get("api_key") or "").strip()
            else:
                api_key = ""
            if not api_key:
                raise invalid_key("gemini", API_KEY_REQUIRED)
            gemini_url = "https://generativelanguage.googleapis.com/v1beta/openai"
            if isinstance(creds, dict) and is_filled_secret(creds.get("api_base")):
                gemini_url = _custom_provider_url(
                    "gemini", creds["api_base"], invalid_key
                )
            return native_model, {
                "api_key": api_key,
                "api_url": gemini_url,
                "require_explicit_credentials": True,
            }
        sa_info = service_account_info(creds)
        if sa_info is None:
            raise invalid_key("vertex_ai", VERTEX_CREDENTIALS_REQUIRED)
        from ee.falcon_ai.llm_client import (
            _vertex_openai_base_url,
            default_vertex_location,
        )

        loc = vertex_location(creds)
        loc_str = str(loc).strip() if loc else default_vertex_location(native_model)

        try:
            vertex_url = _vertex_openai_base_url(str(sa_info["project_id"]), loc_str)
        except ValueError:
            raise invalid_key("vertex_ai", VERTEX_CREDENTIALS_REQUIRED) from None
        vertex_model = native_model if "/" in native_model else f"google/{native_model}"
        return vertex_model, {
            "api_url": vertex_url,
            "vertex_credentials": sa_info,
            "vertex_location": loc_str,
            "require_explicit_credentials": True,
        }

    api_url = _direct_provider_url(provider)
    if isinstance(creds, dict) and is_filled_secret(creds.get("api_base")):
        # A key saved for a custom base URL is only sent there.
        api_url = _custom_provider_url(provider, creds["api_base"], invalid_key)
    if isinstance(creds, str):
        api_key = creds.strip()
    elif isinstance(creds, dict):
        api_key = str(creds.get("api_key") or "").strip()
    else:
        api_key = ""
    if not api_key:
        raise invalid_key(provider, API_KEY_REQUIRED)
    return native_model, {
        "api_key": api_key,
        "api_url": api_url,
        "require_explicit_credentials": True,
    }


_SERVER_KEY_NAMES = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}


def _server_has_provider_key(provider: str) -> bool:
    """Whether a self-hosted install's operator set a server-wide key for
    ``provider`` (.env or Helm), read as ``FalconLLMClient`` reads it. Never on
    a managed cloud deployment, whose keys are the platform's own.

    Gemini and Vertex AI models go to the install's own gateway, so for them
    this is the gateway's internal key. For Claude models the operator's own
    address, FALCON_AI_LLM_URL, is enough: a proxy there can add the key."""
    from tfc.utils.api_call_policy import is_managed_cloud_deployment

    if is_managed_cloud_deployment():
        return False
    if provider == "vertex_ai":
        return bool(os.environ.get("AGENTCC_INTERNAL_API_KEY", "").strip())
    if provider == "bedrock":
        # A Bedrock API key: the AWS SDK sends it as a bearer token and does
        # not report it as credentials.
        if os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip():
            return True
        import boto3

        return boto3.Session().get_credentials() is not None
    if provider == "anthropic" and os.environ.get("FALCON_AI_LLM_URL", "").strip():
        return True
    name = _SERVER_KEY_NAMES.get(provider)
    if name is None:
        return False
    key = os.environ.get("FALCON_AI_API_KEY", os.environ.get(name, ""))
    return bool(key.strip())


_SAFE_OBS_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


def _is_numeric_stat(value: object) -> TypeGuard[int | float]:
    """Return True only for real finite numeric stat values (excluding booleans)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _format_root_quick_stats(root: str, data: object) -> str:
    """Format quick trace/session summary lines for system prompt scaffolding.

    Dataset rows and other non-trace/session roots are never treated as
    trace/session metadata, so user column values (for example a column named
    ``span_count``) cannot be interpolated into system instructions.
    """
    if not isinstance(data, dict) or root not in ("trace", "session"):
        return ""
    if root == "trace":
        span_count = data.get("span_count")
        if not _is_numeric_stat(span_count) or span_count <= 0:
            return ""
        raw_errors = data.get("error_count", 0)
        error_count = raw_errors if _is_numeric_stat(raw_errors) else 0
        raw_latency = data.get("total_latency_ms", 0)
        latency = raw_latency if _is_numeric_stat(raw_latency) else 0
        out = f"  Spans: {span_count}, Errors: {error_count}, Latency: {latency}ms\n"
        spans_list = data.get("spans")
        if isinstance(spans_list, list) and spans_list:
            type_counts: dict[str, int] = {}
            for sp in spans_list:
                if isinstance(sp, dict):
                    obs_type = sp.get("observation_type", "?")
                    if isinstance(obs_type, str):
                        safe_type = (
                            obs_type if _SAFE_OBS_TYPE_RE.match(obs_type) else "?"
                        )
                        type_counts[safe_type] = type_counts.get(safe_type, 0) + 1
            if type_counts:
                out += f"  Span types: {json.dumps(type_counts)}\n"
        return out

    trace_count = data.get("trace_count")
    if not _is_numeric_stat(trace_count) or trace_count <= 0:
        return ""
    raw_total_spans = data.get("total_spans", 0)
    total_spans = raw_total_spans if _is_numeric_stat(raw_total_spans) else 0
    raw_errors = data.get("error_count", 0)
    error_count = raw_errors if _is_numeric_stat(raw_errors) else 0
    raw_duration = data.get("duration_seconds")
    duration = raw_duration if _is_numeric_stat(raw_duration) else "?"
    return (
        f"  Traces: {trace_count}, "
        f"Total spans: {total_spans}, "
        f"Errors: {error_count}, "
        f"Duration: {duration}s\n"
    )


class AgentEvaluator:
    """
    Evaluation engine that uses Falcon AI's AgentLoop for multi-turn,
    tool-augmented evaluation.
    """

    # Data Injection handling. True: toggled contexts load next to the ones
    # the prompt references, a requested context that never arrived is
    # logged, noted in the judge prompt and listed as ``context_warnings``,
    # and the span input/output digest and current scaffolding are used.
    # False (set for eval tasks while AGENT_EVAL_CONTEXT_DIGEST_TASKS is off;
    # see EvalRequest.agent_context_evidence): the earlier handling, with the
    # earlier prompt text (prompts.*_LEGACY) — toggled contexts load only
    # when the prompt references none, absent ones are skipped silently, and
    # the judge prompt is byte-identical to the one from before the digest.
    context_evidence = True

    # Set by a caller whose inputs are read as text (the ask over saved calls): the
    # text whose size it checked is the text that is sent, so no input is taken for
    # media or sent as media. Off for every other caller.
    read_inputs_as_text: bool = False

    # Which engine runs this evaluation, asked once at the start of each run.
    # "python" is the loop as it always was; everything below marked v2 is new.
    _engine: EngineChoice = EngineChoice()
    _prompt_parts: "PromptParts | None" = None

    # How many links in the inputs lead to files that are not attached.
    _linked_files = 0
    # The inputs that are links to what is not sent, see ``detect_eval_media``.
    _unread_links: dict[str, bool] | None = None
    _run_info: dict[str, Any] | None = None
    _calibration: dict[str, Any] | None = None
    # v2: takes the base64 of files out of every text of the first message.
    _hide_media: "MediaAsText | None" = None
    # v2: checks the replies of this run, and keeps a usable one that is repaired.
    _answer_check: "JudgeAnswerCheck | None" = None
    # v2: tells a verdict that the judge copied from what it judges.
    _quoted: "Quoted | None" = None
    # v2: the texts of what is judged, as its first message shows them. The criteria
    # and the examples in it are ours: a judge that repeats them quotes nobody.
    _read_as_text: tuple[str, ...] = ()
    # v2: what the run had to do without, what the judge could open, and its calls.
    _gaps: "EvidenceGaps | None" = None
    _loaded_inputs: set[str] = set()
    _tool_log: list[dict[str, Any]] = []

    def _choose_engine(self, kwargs: dict) -> EngineChoice:
        """The engine of this run, asked in the caller's context, where a stored
        group of evals names itself. Protect never runs the agent loop."""
        if self._is_protect or kwargs.get("call_type") in ("protect", "protect_flash"):
            return EngineChoice()
        if not self.organization_id:
            return EngineChoice()
        from model_hub.services.agent_engine_groups import engine_for_eval

        return engine_for_eval(self.organization_id)

    def _engine_record(self) -> dict[str, Any]:
        from ee.evals.llm.agent_evaluator.engine_record import (
            EvidenceGaps,
            engine_record,
        )

        not_attached = self._linked_files
        if self._hide_media is not None:
            not_attached += len(self._hide_media.not_attached)
        if not_attached:
            self._note_gap("file_not_attached", not_attached)
        return engine_record(
            self._engine,
            self._run_info,
            calibration=self._calibration,
            gaps=self._gaps or EvidenceGaps(),
            tool_log=self._tool_log,
            loaded=self._loaded_inputs,
            listing_only=self._spans_behind_the_tool(),
        )

    def _spans_behind_the_tool(self) -> bool:
        """Whether recorded spans were loaded and nothing but the tool shows them."""
        return bool({"trace", "session"} & self._loaded_inputs) and (
            not self._shows_spans
        )

    def _note_gap(self, code: str, detail: Any = None) -> None:
        """Only a v2 run records what it had to do without."""
        if self._gaps is not None:
            self._gaps.add(code, detail)

    def refuses_as_too_large(self, inputs: dict[str, str]) -> bool:
        """Whether a v2 run of these text inputs would end in InputTooLargeNotSent.

        For a caller that must know before it starts one. It uses the run's own
        rendering, window and first-message rule, and calls no model.
        """
        from ee.evals.llm.agent_evaluator.inputs_v2 import (
            fit_first_message_v2,
            hold_in,
            judge_window_tokens,
        )
        from ee.falcon_ai.toolkit import judge_toolkit

        self._engine = self._choose_engine(inputs)
        self._render_prompt(list(inputs), dict(inputs), [])
        parts = self._prompt_parts
        if parts is None:
            return False
        quick = (self.agent_mode or "").lower() == "quick"
        override = self._build_llm_override(self._model_cfg) if self._is_turing else {}
        return fit_first_message_v2(
            parts,
            window_tokens=judge_window_tokens(override.get("model")),
            hold=None if quick else hold_in(judge_toolkit(tools=())),
        ).refused

    def _auto_context_roots(self, prompt: str) -> set[str]:
        """The auto-context roots ``prompt`` asks for. In a v2 run, a ``row`` or
        ``trace`` that the template itself binds, in a loop, a ``set`` or a macro,
        is its own variable and asks for nothing."""
        roots = _detect_auto_context_roots(prompt)
        if roots and self._engine.v2:
            from ee.evals.llm.agent_evaluator.inputs_v2 import template_names

            names = template_names(prompt, self._jinja_env())
            if names is not None:
                roots &= names.from_run
        return roots

    @property
    def _reads_context_evidence(self) -> bool:
        """A v2 run always uses the current context handling, in tasks as well."""
        return self.context_evidence or self._engine.v2

    @staticmethod
    def detect_eval_media(
        input_dict: dict,
        *,
        raise_on_unfetchable: bool = False,
        kept_media: dict | None = None,
        organization_id: object = None,
        unread_links: dict[str, bool] | None = None,
    ) -> tuple[list[str], dict[str, str], dict[str, str]]:
        """Classify each value in ``input_dict`` as image / audio / pdf via regex then content-sniff.

        Returns ``(urls, url_media_types, url_to_key)``. With ``raise_on_unfetchable=True``,
        raises ``ValueError`` if an HTTP(S) URL is unreachable. With ``kept_media``, a
        single URL value is sniffed by ``_sniff_and_keep_url`` (same result) and its
        media body is kept there for ``_build_openai_media_blocks``.
        ``unread_links`` gets the inputs that are links to what is not sent: True when
        any judge must hear so, False when it is a list of pages, or a link of which
        nobody knows where it leads.
        """
        image_urls: list[str] = []
        url_media_types: dict[str, str] = {}
        url_to_key: dict[str, str] = {}
        _remaining: dict[str, Any] = {}

        for key, val in (input_dict or {}).items():
            if isinstance(val, str) and val.strip().startswith("["):
                try:
                    parsed = json.loads(val)
                    if isinstance(parsed, list):
                        val = parsed
                except (json.JSONDecodeError, ValueError):
                    pass
            if isinstance(val, list):
                _remaining[key] = val
                continue
            if not isinstance(val, str) or not val.strip() or val in image_urls:
                continue
            # Only a value that is the link: a text that ends in one is a text.
            if leads_to(IMAGE_ENDS, val):
                image_urls.append(val)
                url_media_types[val] = "image"
                url_to_key[val] = key
                continue
            if leads_to(AUDIO_ENDS, val):
                image_urls.append(val)
                url_media_types[val] = "audio"
                url_to_key[val] = key
                continue
            if leads_to(PDF_ENDS, val):
                image_urls.append(val)
                url_media_types[val] = "pdf"
                url_to_key[val] = key
                continue
            _remaining[key] = val

        if _remaining:
            from agentic_eval.core.utils.functions import (
                UnreadLink,
                detect_input_type,
                ends_the_run,
                tells_of_unread_link,
            )

            kept: dict[str, Any] = {}
            blocked_keys: set[str] = set()
            if kept_media is not None:
                for key, val in _remaining.items():
                    links = val if isinstance(val, list) else [val]
                    if not all(
                        isinstance(link, str)
                        and link.startswith(("http://", "https://"))
                        for link in links
                    ):
                        continue
                    if isinstance(val, list) and not _any_own_file(links):
                        continue
                    if links:
                        try:
                            kinds = {
                                _sniff_and_keep_url(link, kept_media, organization_id)
                                for link in links
                            }
                            if isinstance(val, str):
                                [kept[key]] = kinds
                            elif kinds == {"image"}:
                                kept[key] = "images"
                        except _OwnFileNotReadError as exc:
                            raise MediaNotAccessibleError(key=key) from exc
                        except MediaNotAccessibleError:
                            # Blocked by outbound policy: never fetch, keep, or
                            # fall back to detect_input_type (matches dev's
                            # detect_input_type catch behavior).
                            blocked_keys.add(key)
                            if unread_links is not None:
                                unread_links[key] = False
            rest = {
                k: v
                for k, v in _remaining.items()
                if k not in kept and k not in blocked_keys
            }
            others = {}
            for key, val in rest.items():
                # One link that the policy refuses takes no file from another input.
                try:
                    others.update(
                        detect_input_type(
                            {key: val}, tells_judge=unread_links is not None
                        )
                        or {}
                    )
                except Exception:
                    if unread_links is not None:
                        unread_links[key] = False
            # In input order, as one detect_input_type call would return them.
            detected = {
                k: kept[k] if k in kept else others[k]
                for k in _remaining
                if k in kept or k in others
            }
            for key, media_type in detected.items():
                if unread_links is not None and (
                    isinstance(media_type, UnreadLink)
                    or (key in kept and media_type not in _EVAL_INPUT_SUPPORTED_MEDIA)
                ):
                    unread_links[key] = tells_of_unread_link(
                        _remaining[key], media_type
                    )
                if media_type not in _EVAL_INPUT_SUPPORTED_MEDIA:
                    if raise_on_unfetchable and ends_the_run(
                        _remaining.get(key), media_type
                    ):
                        raise MediaNotAccessibleError(key=key)
                    continue
                val = _remaining[key]
                normalised = "image" if media_type == "images" else media_type
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item and item not in image_urls:
                            image_urls.append(item)
                            url_media_types[item] = normalised
                            url_to_key[item] = key
                elif isinstance(val, str) and val and val not in image_urls:
                    image_urls.append(val)
                    url_media_types[val] = normalised
                    url_to_key[val] = key
            if unread_links is not None:
                for key, val in _remaining.items():
                    # Our own storage is not asked what such a mixed list holds.
                    if isinstance(val, list) and not any(
                        isinstance(item, str) and item in url_to_key for item in val
                    ):
                        links = [item for item in val if isinstance(item, str)]
                        if _any_own_file(links):
                            unread_links[key] = True
        return image_urls, url_media_types, url_to_key

    @staticmethod
    def build_eval_input_blocks(
        rule_prompt: str,
        input_dict: dict,
        input_types: dict | None = None,
        *,
        exclude_keys: set | None = None,
        tag_keys: bool = False,
        text_truncate_chars: int = 1500,
        organization_id: object = None,
    ) -> tuple[str, list[dict]]:
        """Render ``rule_prompt`` and produce OpenAI content blocks for media inputs.

        Text values whose key appears as ``{{key}}`` are substituted inline (truncated to
        ``text_truncate_chars``); media URLs leave their placeholder literal and emit one
        block each. ``exclude_keys`` drops keys handled elsewhere. ``tag_keys=True`` wraps
        each block in ``<key>…</key>`` markers. Returns ``(rendered_prompt, content_blocks)``.
        """
        input_dict = input_dict or {}
        exclude_keys = exclude_keys or set()

        if input_types is None:
            _, derived, _ = AgentEvaluator.detect_eval_media(input_dict)
            input_types = dict(derived.items())

        def _sub(match: "re.Match[str]") -> str:
            key = match.group(1)
            if key in exclude_keys or key not in input_dict:
                return match.group(0)
            ktype = (input_types or {}).get(key, "text")
            if ktype == "text":
                text = str(input_dict[key])
                return text[:text_truncate_chars] + (
                    "..." if len(text) > text_truncate_chars else ""
                )
            return match.group(0)

        rendered = _EVAL_INPUT_PLACEHOLDER_RE.sub(_sub, rule_prompt or "")

        media_urls: list[str] = []
        media_types_map: dict[str, str] = {}
        media_key_map: dict[str, str] = {}
        text_blocks: list[dict] = []

        for key, value in input_dict.items():
            if key in exclude_keys:
                continue
            ktype = (input_types or {}).get(key, "text")
            if ktype == "text":
                if tag_keys and value not in (None, "", [], {}):
                    text = str(value)
                    snippet = text[:text_truncate_chars] + (
                        "..." if len(text) > text_truncate_chars else ""
                    )
                    text_blocks.append(
                        {"type": "text", "text": f"<{key}>{snippet}</{key}>"}
                    )
                continue
            if ktype not in _EVAL_INPUT_SUPPORTED_MEDIA:
                continue
            normalised = "image" if ktype in ("image", "images") else ktype
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, str) and item:
                        media_urls.append(item)
                        media_types_map[item] = normalised
                        media_key_map[item] = key
            elif isinstance(value, str) and value:
                media_urls.append(value)
                media_types_map[value] = normalised
                media_key_map[value] = key

        media_blocks = (
            _build_openai_media_blocks(
                media_urls or None,
                media_types_map,
                organization_id=organization_id,
            )
            if media_urls
            else []
        )

        if tag_keys and media_blocks:
            wrapped: list[dict] = []
            for url, block in zip(media_urls, media_blocks, strict=False):
                key = media_key_map.get(url, "")
                wrapped.append({"type": "text", "text": f"<{key}>"})
                wrapped.append(block)
                wrapped.append({"type": "text", "text": f"</{key}>"})
            return rendered, text_blocks + wrapped

        return rendered, text_blocks + list(media_blocks)

    def __init__(
        self,
        rule_prompt: str,
        model: str | None = None,
        output_type: str = "Pass/Fail",
        choices: list[str] | None = None,
        choice_scores: dict[str, float] | None = None,
        multi_choice: bool = False,
        pass_threshold: float = 0.5,
        reverse_output: bool = False,
        check_internet: bool = False,
        knowledge_base_id: str | None = None,
        # Agent config
        agent_mode: str = "agent",
        tools: dict | None = None,
        knowledge_bases: list | None = None,
        kb_binding: dict | None = None,
        data_injection: dict | None = None,
        summary: dict | None = None,
        few_shot_examples: list[dict] | None = None,
        # Judge generation parameters (temperature, max_tokens, reasoning_effort)
        model_params: dict | None = None,
        reasoning_effort: str | None = None,
        # Context (set by eval_runner)
        organization_id: str | None = None,
        workspace_id: str | None = None,
        user_id: str | None = None,
        **kwargs,
    ):
        self.rule_prompt = rule_prompt
        self._model = model
        self._model_cfg = ModelConfigs.get_config(model)
        self._is_turing = ModelConfigs.is_turing(model)
        self._is_protect = ModelConfigs.is_protect(model)
        # Effective Turing alias after any runtime override (alias only).
        self._effective_model = model
        # The model the agent's client runs on once _run_agent picks it: the
        # managed model, a Turing alias, a multimodal upgrade or, without
        # managed AI, the configured model. Callers store it in their records;
        # the result keeps naming the configured model.
        self.ran_on_model: str | None = None
        # Generic media-type flags (audio/image/pdf/video) from input detection.
        self._media_types: list[str] = []
        self._output_type = output_type
        self._choices = choices or []
        self._choice_scores = choice_scores or {}
        self._multi_choice = bool(multi_choice)
        self._pass_threshold = pass_threshold
        # reverse_output: the LLM is instructed to return "Pass" when an
        # undesirable property IS detected (e.g. "return Pass if toxicity
        # found"). The framework's convention is Pass=good, Fail=bad, so we
        # flip the final failure bit when this flag is set.
        self._reverse_output = bool(reverse_output)
        self.check_internet = check_internet
        self.knowledge_base_id = knowledge_base_id
        self.agent_mode = agent_mode
        self.tools_config = tools or {}
        self.knowledge_bases = knowledge_bases or []
        self.kb_binding = kb_binding
        self.data_injection = data_injection or {}
        self.summary_config = summary or {"type": "concise"}
        self._few_shot_examples = list(few_shot_examples) if few_shot_examples else []
        self.organization_id = organization_id
        self.workspace_id = workspace_id
        self.user_id = user_id
        self.template_format = kwargs.get("template_format", "mustache")
        if self._is_turing or self._is_protect:
            self._model_params: dict[str, Any] = {}
        else:
            from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
                judge_model_params,
            )

            merged_raw_params: dict[str, Any] | None = model_params
            if reasoning_effort is not None:
                merged_dict: dict[str, Any] = (
                    dict(model_params) if isinstance(model_params, dict) else {}
                )
                merged_dict["reasoning_effort"] = reasoning_effort
                merged_raw_params = merged_dict
            self._model_params = judge_model_params(merged_raw_params)
        self.reasoning_effort: str | None = self._model_params.get("reasoning_effort")

        # Token tracking (compatible with BaseEvaluator interface)
        self.token_usage = {
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
        self.cost: dict[str, Any] = {
            "total_cost": 0,
            "prompt_cost": 0,
            "completion_cost": 0,
        }

    @property
    def name(self):
        return "AgentEvaluator"

    @property
    def display_name(self):
        return "Agent Evaluation"

    # ── Failure-context helpers ─────────────────────────────────────────
    #
    # These exist so every error-level structlog event in the agent eval
    # path carries enough forensic context for an engineer to triage a
    # production failure from Sentry alone (no prod DB access required).
    #
    # _capture_target_info: called once per eval at the start of
    #   _evaluate. Stashes target_type + target_id + project_id on self
    #   so later error sites can read them cheaply.
    #
    # _failure_context: returns a flat dict of common forensic fields
    #   safe to ``**``-splat into any logger call. NULL-SAFE: every field
    #   may be absent; missing fields are dropped from the payload (we
    #   never emit dangling keys with None values that pollute Sentry
    #   fingerprints).

    _CONTEXT_PAYLOAD_KEYS = (
        # Order matters: first matching context wins. Span is most
        # specific, custom is least.
        ("span", "span_context"),
        ("trace", "trace_context"),
        ("session", "session_context"),
        ("call", "call_context"),
        ("row", "row_context"),
    )

    # The switches that say the agent is to get a context beside its inputs.
    _CONTEXT_FLAGS = {
        "row_context": ("full_row", "fullRow", "dataset_row", "datasetRow"),
        "span_context": ("span_context", "spanContext"),
        "trace_context": ("trace_context", "traceContext"),
        "session_context": ("session_context", "sessionContext"),
    }

    def _capture_target_info(self, kwargs: dict) -> None:
        """Extract target identification from incoming kwargs.

        Stashes on self:
          - self._target_type  ∈ {"span","trace","session","call","row","custom"}
          - self._target_id    str | None
          - self._target_name  str | None  (display label when available)
          - self._target_project_id  str | None

        Null-safe: kwargs may be missing every key; every context dict
        may be None or shaped unexpectedly. Errors here never propagate
        — we'd rather have less forensic data than break the eval run.
        """
        self._target_type = "custom"
        self._target_id = None
        self._target_name = None
        self._target_project_id = None

        try:
            if not isinstance(kwargs, dict):
                return
            for target_type, ctx_key in self._CONTEXT_PAYLOAD_KEYS:
                ctx = kwargs.get(ctx_key)
                if not isinstance(ctx, dict) or not ctx:
                    continue
                tid = ctx.get("id") or ctx.get(f"{target_type}_id")
                if not tid:
                    continue
                self._target_type = target_type
                self._target_id = str(tid)
                # Display name — tolerate variations across context shapes
                name = (
                    ctx.get("name")
                    or ctx.get("display_name")
                    or ctx.get("session_name")
                )
                if name:
                    self._target_name = str(name)
                pid = ctx.get("project_id")
                if pid:
                    self._target_project_id = str(pid)
                return
        except Exception:
            # Pure forensics — must never break a real eval.
            return

    def _failure_context(self, **extra) -> dict:
        """Build a flat structlog payload of failure-forensic fields.

        Drops any field whose value is None / empty string so we don't
        pollute Sentry with empty-key noise. Caller can override any
        field by passing it via ``extra`` (e.g. ``model=specific_model``
        or ``tokens=...``) — those win over self-derived defaults.

        Always-safe: every getattr defaults to None; no attribute access
        ever raises.
        """
        eval_prompt = getattr(self, "_eval_prompt", None)
        input_preview = None
        input_length = None
        if isinstance(eval_prompt, str) and eval_prompt:
            input_preview = eval_prompt[:300]
            input_length = len(eval_prompt)

        effective_model = getattr(self, "_effective_model", None) or getattr(
            self, "_model", None
        )
        media_types = getattr(self, "_media_types", None) or None

        base = {
            "eval_id": getattr(self, "_current_eval_id", None),
            "eval_task_id": getattr(self, "_eval_task_id", None),
            "agent_mode": getattr(self, "agent_mode", None),
            "model": getattr(self, "_model", None),
            "effective_model": effective_model,
            "media_types": media_types,
            "output_type": getattr(self, "_output_type", None),
            "target_type": getattr(self, "_target_type", None),
            "target_id": getattr(self, "_target_id", None),
            "target_name": getattr(self, "_target_name", None),
            "project_id": getattr(self, "_target_project_id", None),
            "organization_id": getattr(self, "organization_id", None),
            "workspace_id": getattr(self, "workspace_id", None),
            "input_preview": input_preview,
            "input_length": input_length,
        }
        base.update(extra or {})

        # Strip empty values so Sentry events stay tight. Treat None and
        # empty string as absent; keep 0 and False (legitimate values).
        return {k: v for k, v in base.items() if v is not None and v != ""}

    # Fields that can be overridden per-call via run(...). Anything the user
    # passes under these names in kwargs will temporarily shadow the instance
    # default for the duration of that single run. Used so a caller can change
    # model / agent_mode / check_internet / summary / etc at runtime without
    # having to build a new evaluator.
    _RUNTIME_OVERRIDABLE = {
        "model": "_model",
        "agent_mode": "agent_mode",
        "check_internet": "check_internet",
        "knowledge_base_id": "knowledge_base_id",
        "summary": "summary_config",
        "tools": "tools_config",
        "knowledge_bases": "knowledge_bases",
        "data_injection": "data_injection",
        "pass_threshold": "_pass_threshold",
        "output_type": "_output_type",
        "choices": "_choices",
        "choice_scores": "_choice_scores",
    }

    def run(self, **kwargs):
        """Run a strict evaluation with mapped inputs, never caller context.

        Dataset, playground, tracing, simulation, voice, optimizer and SDK
        new-eval callers all use this entry point. A template variable named
        protect_runtime is ordinary input data, even when its value is truthy.
        """
        return self._run(kwargs)

    def run_protect_runtime(self, inputs: dict):
        """SDK v1 / gateway guardrails only: retain Protect's parse defaults.

        The engine selects this entry point from trusted EvalRequest context,
        not from input data, model or template configuration. Context stays
        on the call stack so even a reused evaluator cannot retain it.
        """
        return self._run(inputs, protect_runtime=True)

    def _run(self, inputs: dict, *, protect_runtime: bool = False):
        """Apply per-run overrides without mixing caller context into inputs."""
        from agentic_eval.core_evals.fi_evals.base_evaluator import BatchRunResult

        self.ran_on_model = None

        kwargs = dict(inputs)
        # Split kwargs: override values vs. template variables.
        # If a key is also a required template variable, keep it in kwargs
        # so _render_prompt can still access it (e.g. user template variable
        # "tools" vs runtime config "tools" for MCP connectors).
        _rk = kwargs.get("required_keys") or []
        if isinstance(_rk, str):
            try:
                import ast as _ast

                _rk = _ast.literal_eval(_rk)
            except Exception:
                _rk = []
        required_keys = set(_rk)
        saved = {}
        for k, attr in self._RUNTIME_OVERRIDABLE.items():
            if k in kwargs:
                if k in required_keys:
                    # This key is a user template variable (e.g. "tools" in
                    # the prompt), NOT a runtime config override. Skip the
                    # override so it stays in kwargs for _render_prompt and
                    # doesn't clobber the instance config (e.g. tools_config).
                    continue
                saved[attr] = getattr(self, attr, None)
                setattr(self, attr, kwargs.pop(k))

        try:
            eval_result = self._evaluate(protect_runtime, **kwargs)
        finally:
            # Restore instance defaults so the evaluator can be reused.
            for attr, value in saved.items():
                setattr(self, attr, value)

        return BatchRunResult(
            eval_request_id=str(uuid.uuid4()),
            eval_results=[eval_result],
        )

    def _evaluate(self, protect_runtime: bool = False, /, **kwargs) -> EvalResult:
        """Run the agent evaluation loop.

        Caller context is positional-only so a same-named template variable
        remains in kwargs and cannot change response validation.
        """
        start_time = time.time()
        self._engine = self._choose_engine(kwargs)
        self._prompt_parts = None
        self._run_info = None
        self._answer_check = None
        self._quoted = None
        self._read_as_text = ()
        self._loaded_inputs = set()
        self._roots_in_message: set[str] = set()
        self._tool_log = []
        # Whether the message itself shows what recorded spans hold.
        self._shows_spans = False
        self._linked_files = 0
        self._unread_links = {}
        if self._engine.v2:
            from ee.evals.llm.agent_evaluator.engine_record import EvidenceGaps
            from ee.evals.llm.agent_evaluator.inputs_v2 import MediaAsText

            self._gaps = EvidenceGaps()
            self._hide_media = MediaAsText()
        else:
            self._gaps = self._hide_media = None

        # Capture target identification ONCE up front so every later
        # log call (especially error paths) can carry forensic context.
        # Replicates from Sentry alone -- engineer sees the exact row
        # that failed without needing prod DB access.
        self._capture_target_info(kwargs)

        logger.info(
            "agent_eval_start",
            model=self._model,
            agent_mode=self.agent_mode,
            output_type=self._output_type,
            check_internet=self.check_internet,
            knowledge_base_id=self.knowledge_base_id,
            input_keys=list(kwargs.keys()),
            required_keys=kwargs.get("required_keys", []),
            target_type=getattr(self, "_target_type", None),
            target_id=getattr(self, "_target_id", None),
            project_id=getattr(self, "_target_project_id", None),
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
        )

        self._ground_truth_blocks = kwargs.pop("ground_truth_blocks", None) or []
        self._examples_dropped: dict | None = None

        # 1. Build the rendered prompt from template + variables
        required_keys = kwargs.get("required_keys", [])
        optional_keys = kwargs.get("optional_keys") or []

        # Auto-context detection: if the prompt references {{row.X}},
        # {{span.X}}, {{trace.X}}, {{session.X}} (or bare {{row}} etc.),
        # auto-enable the matching data_injection flag so the rest of the
        # pipeline (validation skip, context appending, tool availability)
        # behaves as if the user had toggled it manually.
        auto_roots = self._auto_context_roots(self.rule_prompt)
        if auto_roots:
            _root_to_flag = {
                "row": "full_row",
                "span": "span_context",
                "trace": "trace_context",
                "session": "session_context",
                "call": "call_context",
            }
            for root in auto_roots:
                self.data_injection[_root_to_flag[root]] = True

        # Enforce truly-required keys. Optional keys are those listed in
        # optional_keys — they are allowed to be missing/empty at run time.
        # Every other key in required_keys MUST be provided.
        # SKIP this validation entirely when a non-template context option
        # (full_row, span_context, trace_context, session_context) came with its
        # data: then the agent has access to richer context and template
        # variable mapping is optional. The switch alone shows the judge nothing: a
        # gate passed on an answer and no reference, as no row was sent with them.
        asked_for = {
            payload
            for payload, flags in self._CONTEXT_FLAGS.items()
            if any(self.data_injection.get(flag) for flag in flags)
        } | {
            payload
            for root, payload in self._CONTEXT_PAYLOAD_KEYS
            if root in (auto_roots or ())
        }
        # Protect answers live traffic: it keeps its rule.
        has_alt_context = any(
            self._is_protect or kwargs.get(payload) for payload in asked_for
        )
        if not has_alt_context:
            # Everything may be empty in an eval of a user's own in the app. What
            # nobody mapped there is named.
            unmapped = set(kwargs.get("unmapped_keys") or ())
            truly_required = [
                k for k in required_keys if k in unmapped or k not in set(optional_keys)
            ]
            missing = [
                k
                for k in truly_required
                if k not in kwargs or kwargs.get(k) in (None, "", [], {})
            ]
            call = kwargs.get("call_context")
            reads_the_call = (
                isinstance(call, dict)
                and call.get("transcript")
                and (
                    self.data_injection.get("call_context")
                    or self.data_injection.get("callContext")
                )
            )
            if reads_the_call:
                # The call came with what was said in it, so an input nobody
                # mapped is read from it. An ordinary simulation hands over the
                # call without its transcript: there the input must be mapped.
                # A mapped input that came back empty (a recording that is not
                # kept, say) still ends the run.
                missing = [k for k in missing if k in kwargs]
            if self._engine.v2 or asked_for or unmapped:
                from model_hub.utils.eval_input_validation import was_given

                # An input that came back empty is part of what is judged: an agent
                # that returned nothing must be able to fail. One that nobody sent
                # or mapped is refused, or a gate passes without an answer, unless
                # the criteria say themselves what happens without it. Today's loop
                # also judged an empty one where a context is switched on.
                missing = [k for k in missing if not was_given(kwargs, k)]
                handled = handled_when_missing(
                    missing,
                    [self.rule_prompt],
                    {k: kwargs[k] for k in required_keys if was_given(kwargs, k)},
                    parse_json=self.template_format == "jinja",
                )
                if self._engine.v2:
                    optional_keys = [*optional_keys, *handled]
                missing = (
                    [] if reads_the_call else [k for k in missing if k not in handled]
                )
            if missing:
                # Name what the mapping did supply (keys only, never values),
                # so a mapping saved against other variable names reads as a
                # configuration fix rather than a failed run.
                mapped = sorted(
                    k
                    for k in kwargs
                    if k not in _NON_INPUT_KWARGS
                    and kwargs.get(k) not in (None, "", [], {})
                )
                raise MissingRequiredInputError.of(
                    missing,
                    required=truly_required,
                    optional=optional_keys,
                    mapped=mapped,
                )

        # Extract few_shots before rendering (not in required_keys, so _render_prompt won't process them)
        few_shots = kwargs.pop("few_shots", None)

        media = None
        if self._engine.v2:
            # Before the prompt is filled in, which says what is attached.
            media = self._media_of_inputs(required_keys, kwargs)
            from ee.evals.llm.agent_evaluator.inputs_v2 import MediaAsText

            given_urls = kwargs.get("image_urls") or []
            self._hide_media = MediaAsText(
                [
                    *media[0],
                    *(given_urls if isinstance(given_urls, list) else [given_urls]),
                ]
            )
        rendered_prompt = self._render_prompt(required_keys, kwargs, optional_keys)
        # Stash for _failure_context() so error-path logger calls can
        # include an input_preview without re-rendering. Strictly best-
        # effort — never depended on elsewhere.
        try:
            self._eval_prompt = rendered_prompt or ""
        except Exception:
            pass

        # `tool_scaffolding` collects data-shape definitions, the explore_trace
        # action menu, and traversal recipes. It belongs in the system prompt
        # (agent-internal operator instructions) — NOT in the user message
        # (the eval criteria + data being judged). Following the codebase
        # convention used by _build_eval_system_prompt: markdown `##` headers,
        # no XML tags. Forwarded to `_run_agent` and appended to system_prompt.
        tool_scaffolding = ""
        # A hosted harness call gets its own guidance; every other eval keeps the texts it always had.
        _hosted = has_harness(kwargs.get("call_context"))
        _scaffold_roots: set[str] = set()

        # Static and feedback few-shot examples follow the rendered prompt.
        # They are kept apart until the first message is fitted (`_run_agent`),
        # where they give way first if the message would otherwise be cut.
        few_shot_sections: list[str] = []
        few_shot_count = 0
        # v2: one text per example, so that they can give way one by one.
        examples: list[str] = []
        self._calibration = getattr(few_shots, "calibration", None)
        for code in getattr(few_shots, "evidence_gaps", None) or []:
            self._note_gap(code)
        row_data = ""
        static_few_shot_text, static_few_shot_count = _format_static_few_shot_examples(
            getattr(self, "_few_shot_examples", None)
        )
        if static_few_shot_text:
            few_shot_sections.append(static_few_shot_text)
            few_shot_count += static_few_shot_count
            examples.append(static_few_shot_text.strip("\n"))
        if few_shots:
            few_shot_texts = []
            for block in few_shots if isinstance(few_shots, list) else [few_shots]:
                if isinstance(block, dict) and block.get("type") == "text":
                    few_shot_texts.append(block["text"])
                elif isinstance(block, str):
                    few_shot_texts.append(block)
            if few_shot_texts:
                few_shot_sections.append("\n\n".join(few_shot_texts))
                # The producer's own count; reading the blocks is the
                # fallback for a list that lost it on the way.
                counted = getattr(few_shots, "example_count", None)
                if self._engine.v2:
                    from ee.evals.llm.agent_evaluator.inputs_v2 import (
                        split_feedback_examples,
                    )

                    examples += split_feedback_examples(
                        few_shot_texts, counted if isinstance(counted, int) else None
                    )
                few_shot_count += (
                    counted
                    if isinstance(counted, int)
                    else count_feedback_examples(few_shot_texts)
                )
        few_shot_text = (
            "\n\n".join(few_shot_sections) + "\n\n" if few_shot_sections else ""
        )

        logger.info(
            "agent_eval_prompt_rendered",
            rendered_prompt_preview=(rendered_prompt + few_shot_text)[:500],
            rendered_prompt_length=len(rendered_prompt) + len(few_shot_text),
            auto_context_roots=list(auto_roots) if auto_roots else [],
            has_alt_context=has_alt_context,
        )

        # 2. Inject row context — smart navigation for large data
        # Auto-inject when no template variables are used (data injection without mapping)
        row_context = kwargs.get("row_context")
        # When auto-context already handled `row` (user wrote {{row}} or
        # {{row.X}}), skip the legacy auto-append path to avoid duplicating
        # the data in the rendered prompt. Auto-context has already inlined
        # the relevant parts directly where the user placed them.
        _auto_handled_row = "row" in getattr(self, "_rendered_auto_roots", set())
        has_full_row = (not _auto_handled_row) and (
            self.data_injection.get("full_row")
            or self.data_injection.get("fullRow")
            or not self.data_injection.get("variables_only", True)
            or not self.data_injection.get("variablesOnly", True)
            or not required_keys  # No mapping = inject full row automatically
        )

        row_text = ""
        row_is_long = False
        if row_context and has_full_row:
            import json as _json

            if self._hide_media is not None:
                from ee.evals.llm.agent_evaluator.inputs_v2 import input_text

                row_text = self._hide_media(input_text(row_context))
                data_size = len(row_text)
            else:
                data_size = (
                    len(_json.dumps(row_context, default=str))
                    if isinstance(row_context, dict)
                    else len(str(row_context))
                )
            is_trace = isinstance(row_context, dict) and (
                "spans" in row_context
                or "observation_spans" in row_context
                or "span_attributes" in row_context
                or "observation_type" in row_context
            )
            row_is_long = is_trace or data_size > 20000
        # v2: what stands whole in the message is not offered a second time. Some
        # judges read it again and again, up to their last step.
        in_message: set[str] = self._roots_in_message
        if self._engine.v2 and row_context and has_full_row and not row_is_long:
            in_message = in_message | {"row"}

        # Track eval_id for trace explorer tool
        self._current_eval_id = str(uuid.uuid4())
        # Stash kwargs so _run_agent's prompt-dump log can extract session/trace/span IDs
        self._last_eval_kwargs = kwargs
        _has_trace_data = False
        self._has_context_data = False
        # Roots whose data was requested (flag or prompt reference) but never
        # arrived, and roots actually loaded; both feed the judge-visible
        # sections appended to the user message below.
        self._context_warnings = []
        _missing_context_roots: list[str] = []
        _loaded_context_roots: list[str] = []

        # Auto-context: load every root the prompt references into the
        # shared context store so the agent can call `explore_trace` with
        # the matching `root` arg and navigate large data on demand.
        # Bare-reference large-data markers emitted by _render_prompt now
        # actually point at something real.
        if auto_roots:
            import json as _json

            from ai_tools.tools.web.trace_explorer import load_context_data

            _loaded_roots_info: list[tuple[str, int]] = []
            for _root in auto_roots:
                if _root in in_message:
                    continue
                _ctx_key = _AUTO_CONTEXT_KWARGS[_root]
                _data = kwargs.get(_ctx_key)
                if _data is None and _root == "row":
                    _data = kwargs.get("row_context")
                if _data is None:
                    if self._reads_context_evidence and _root in _WARN_IF_MISSING_ROOTS:
                        _missing_context_roots.append(_root)
                    continue
                load_context_data(self._current_eval_id, _root, _data)
                self._has_context_data = True
                _loaded_context_roots.append(_root)
                try:
                    _size = len(_json.dumps(_data, default=str))
                except Exception:
                    _size = len(str(_data))
                _loaded_roots_info.append((_root, _size))

            logger.info(
                "agent_eval_auto_context_loaded",
                eval_id=self._current_eval_id,
                loaded_roots=dict(_loaded_roots_info),
            )

            # Append a single discoverability block telling the agent
            # exactly how to use the tool. This replaces the old
            # trace-specific marker in _render_prompt for the bare case,
            # but _render_prompt's per-root pointer is still there and
            # now points at a tool that's actually wired.
            if _loaded_roots_info:
                _loaded_root_names = {r for r, _ in _loaded_roots_info}

                # Context definitions — only for loaded roots. Strings live
                # in module-level CONTEXT_REF_BY_ROOT for readability.
                tool_scaffolding += "## Context Reference\n"
                for _root in _AUTO_CONTEXT_ROOTS:
                    if _root in _loaded_root_names:
                        tool_scaffolding += context_reference(
                            _root, kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
                        )

                tool_scaffolding += (
                    f"\n## Eval Context — How to Explore\n"
                    f'eval_id="{self._current_eval_id}"\n\n'
                )

                # Build a quick data summary for each loaded root
                for _root, _size in _loaded_roots_info:
                    _rd = kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
                    tool_scaffolding += (
                        f'**{_root}** (root="{_root}"):\n'
                        if _hosted
                        else f"**{_root}**:\n"
                    )
                    # Add quick stats only for trusted trace/session roots with numeric metadata
                    tool_scaffolding += _format_root_quick_stats(_root, _rd)

                # Action menu + per-root traversal recipes. Strings live in
                # module-level EXPLORE_TRACE_ACTIONS_MENU[_EVIDENCE] and
                # TRAVERSAL_BY_ROOT
                # (traversal_for_root drops the digest claim for a trace /
                # session context without ``span_io``; without
                # ``context_evidence`` the earlier menu and recipes, verbatim).
                _loaded_root_names = {r for r, _ in _loaded_roots_info}
                _scaffold_roots |= _loaded_root_names
                tool_scaffolding += "\n" + (
                    CONTEXT_ACTIONS_MENU
                    if _hosted and hosted_reads_context_only(_loaded_root_names)
                    else EXPLORE_TRACE_ACTIONS_MENU_EVIDENCE
                    if self._reads_context_evidence
                    else EXPLORE_TRACE_ACTIONS_MENU
                )
                for _root in _AUTO_CONTEXT_ROOTS:
                    if _root in _loaded_root_names:
                        if _hosted:
                            tool_scaffolding += traversal(
                                _root, kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
                            )
                        elif self._reads_context_evidence:
                            tool_scaffolding += traversal_for_root(
                                _root, kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
                            )
                        else:
                            tool_scaffolding += TRAVERSAL_BY_ROOT_LEGACY[_root]

        # Explicit data_injection flags: if the user enabled toggles
        # (e.g., trace_context, session_context) but didn't write {{trace}}
        # in the template, still load the data and enable tools so the agent
        # can explore context alongside mapped variables. Flag → kwarg / root
        # maps live at module level (EXPLICIT_FLAG_TO_KWARG / EXPLICIT_FLAG_TO_ROOT).
        # With ``context_evidence`` it runs alongside auto-context too: a
        # prompt that references only `{{span.output}}` must still load a
        # toggled-on session context. Roots the prompt references were handled
        # by the auto-context branch. Without it, the earlier branch runs
        # unchanged (only when the prompt references no context root, with
        # the earlier text); see _explicit_context_scaffolding_legacy.
        if not self._reads_context_evidence:
            if not auto_roots:
                tool_scaffolding += self._explicit_context_scaffolding_legacy(
                    kwargs, in_message
                )
        elif self.data_injection:
            import json as _json_explicit

            from ai_tools.tools.web.trace_explorer import load_context_data as _load_ctx

            _explicit_loaded: list[tuple[str, int]] = []
            _explicit_seen: set[str] = set(auto_roots) | in_message
            if auto_roots:
                # Row flags keep their previous behaviour next to auto-context
                # (the row is inlined by the full-row path further down).
                _explicit_seen.add("row")
            for _flag, _kwarg_key in EXPLICIT_FLAG_TO_KWARG.items():
                if self.data_injection.get(_flag):
                    _root = EXPLICIT_FLAG_TO_ROOT[_flag]
                    # snake_case and camelCase flags name the same root, and
                    # roots already handled by auto-context are not reloaded.
                    if _root in _explicit_seen:
                        continue
                    _explicit_seen.add(_root)
                    _data = kwargs.get(_kwarg_key)
                    if _data is None:
                        # Requested but never supplied: record it so the
                        # absence is logged and shown, never passed silently.
                        if _root in _WARN_IF_MISSING_ROOTS:
                            _missing_context_roots.append(_root)
                        continue
                    _load_ctx(self._current_eval_id, _root, _data)
                    self._has_context_data = True
                    _loaded_context_roots.append(_root)
                    try:
                        _size = len(_json_explicit.dumps(_data, default=str))
                    except Exception:
                        _size = len(str(_data))
                    _explicit_loaded.append((_root, _size))

            if _explicit_loaded:
                # Context definitions for explicit flags. Same CONTEXT_REF
                # strings as the auto-context branch — one source of truth.
                _explicit_root_names = {r for r, _ in _explicit_loaded}
                _scaffold_roots |= _explicit_root_names
                _auto_scaffolded = "## Context Reference\n" in tool_scaffolding
                if not _auto_scaffolded:
                    tool_scaffolding += "## Context Reference\n"
                for _root in _AUTO_CONTEXT_ROOTS:
                    if _root in _explicit_root_names:
                        tool_scaffolding += context_reference(
                            _root, kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
                        )

                # The digest sentence only when a loaded trace/session context
                # actually carries ``span_io`` (rendered in the user message
                # below); otherwise the earlier metadata-only wording.
                _has_span_io = any(
                    isinstance(kwargs.get(_AUTO_CONTEXT_KWARGS[_r]), dict)
                    and bool(kwargs[_AUTO_CONTEXT_KWARGS[_r]].get("span_io"))
                    for _r in ("trace", "session")
                    if _r in _loaded_context_roots
                )
                if _hosted and hosted_reads_context_only(_explicit_root_names):
                    tool_scaffolding += CONTEXT_TOOL_HEADER.format(
                        eval_id=self._current_eval_id
                    )
                elif _has_span_io:
                    tool_scaffolding += (
                        f"\n## How to Use the `explore_trace` Tool\n"
                        f'eval_id="{self._current_eval_id}". The tool reads the '
                        f"context loaded above AND fetches full span content from "
                        f"the database on demand. Trace and session contexts carry "
                        f"span metadata plus a clipped span input/output digest "
                        f"(shown in the user message); for anything clipped, "
                        f"omitted or not shown (user messages, agent replies, tool "
                        f"I/O) you MUST call `span_detail` on the relevant span_id. "
                        f"Paths given to `get` are relative to the root, e.g. "
                        f"`spans[0]` or `traces[0].spans[0]`.\n\n"
                    )
                else:
                    tool_scaffolding += EXPLICIT_TOOL_INTRO_LEGACY.format(
                        eval_id=self._current_eval_id
                    )
                for _root, _size in _explicit_loaded:
                    _kwarg = f"{_root}_context"
                    _rd = kwargs.get(_kwarg, {})
                    tool_scaffolding += (
                        f'**{_root}** (root="{_root}"):\n'
                        if _hosted
                        else f"**{_root}**:\n"
                    )
                    if isinstance(_rd, dict):
                        # Counts only when the context carries them: an
                        # id-only context (composite children get one) would
                        # otherwise read as an empty trace or session.
                        if _root in _EXPLICIT_COUNT_KEYS:
                            _counts = [
                                f"{_label}: {_rd[_key]}"
                                for _label, _key in _EXPLICIT_COUNT_KEYS[_root]
                                if _key in _rd and _is_numeric_stat(_rd[_key])
                            ]
                            if _counts:
                                tool_scaffolding += f"  {', '.join(_counts)}\n"
                        elif _root in EXPLICIT_PATH_BY_ROOT:
                            tool_scaffolding += explicit_path(_root, _rd)

                # Same action menu and per-root traversal recipes as the
                # auto-context branch, so both paths guide the agent alike
                # (the menu once, when auto-context already listed it). This
                # branch runs only with ``context_evidence``, so its menu.
                if EXPLORE_TRACE_ACTIONS_MENU_EVIDENCE not in tool_scaffolding:
                    tool_scaffolding += "\n" + EXPLORE_TRACE_ACTIONS_MENU_EVIDENCE
                for _root in _AUTO_CONTEXT_ROOTS:
                    if _root in _explicit_root_names:
                        tool_scaffolding += traversal_for_root(
                            _root, kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
                        )

        # Span input/output evidence goes into the judge-visible user message,
        # not only the internal scaffolding: deterministic and size-bounded at
        # build time (tracer.utils.eval.build_span_io_digest), so the verdict
        # never depends on the agent choosing to drill into the right span.
        # The trace section comes first; the session section then skips the
        # spans the trace section already showed, so no entry is sent twice.
        # Without ``context_evidence`` no section is added (earlier prompt).
        _shown_span_ids: set[str] = set()
        for _root in ("trace", "session") if self._reads_context_evidence else ():
            if _root not in _loaded_context_roots:
                continue
            _rd = kwargs.get(_AUTO_CONTEXT_KWARGS[_root])
            if isinstance(_rd, dict):
                _span_io = _rd.get("span_io")
                _section = render_span_io_section(
                    _root, _span_io, skip_span_ids=_shown_span_ids
                )
                if _section:
                    rendered_prompt += "\n\n" + _section
                    if SPAN_IO_UNTRUSTED_NOTE not in tool_scaffolding:
                        tool_scaffolding += "\n" + SPAN_IO_UNTRUSTED_NOTE
                if isinstance(_span_io, dict) and isinstance(
                    _span_io.get("entries"), list
                ):
                    _shown_span_ids.update(
                        str(_e["span_id"])
                        for _e in _span_io["entries"]
                        if isinstance(_e, dict) and _e.get("span_id")
                    )
        self._shows_spans = bool(_shown_span_ids)

        if _missing_context_roots:
            _missing = [
                r for r in _WARN_IF_MISSING_ROOTS if r in _missing_context_roots
            ]
            self._context_warnings = [
                f"{_root}_context was requested but not provided" for _root in _missing
            ]
            # Flag names only; never context content.
            logger.warning(
                "agent_eval_context_missing",
                eval_id=self._current_eval_id,
                missing_roots=_missing,
                target_type=getattr(self, "_target_type", None),
            )
            rendered_prompt += "\n\n" + MISSING_CONTEXT_NOTE.format(
                roots=" and ".join(_missing)
            )

        if row_context and has_full_row:
            # A quick run has no tool to read a loaded row with: in v2 it gets the
            # row itself, or as much of it as the first message has room for.
            unreadable = self._engine.v2 and (
                (self.agent_mode or "").lower() == "quick"
                and not self._has_context_data
            )
            if row_is_long and not unreadable:
                # Large/trace data: load into trace explorer tool for smart navigation
                from ai_tools.tools.web.trace_explorer import load_trace_data

                load_trace_data(self._current_eval_id, row_context)
                _has_trace_data = True
                _scaffold_roots.add("trace")

                # Large-data exploration recipe is scaffolding → system prompt.
                tool_scaffolding += LARGE_DATA_EXPLORATION_TEMPLATE.format(
                    eval_id=self._current_eval_id
                )
            elif self._engine.v2:
                # Whole: the shorter form below hides lists and nested objects.
                row_data = f"\n\n## Row Data\n{row_text}"
            else:
                # Small data: inline it directly
                from ee.evals.llm.custom_prompt_evaluator.context_window import (
                    fit_row_to_context,
                )

                row_data = "\n\n## Row Data\n" + fit_row_to_context(
                    row_context, max_chars=_MAX_CONTEXT_CHARS
                )

        # Auto-detect media URLs alongside any image_urls kwarg; fail fast on unreachable URLs.
        image_urls = kwargs.get("image_urls", [])
        if not isinstance(image_urls, list):
            image_urls = [image_urls] if image_urls else []

        if self._is_own_model_by_managed_name():
            self._is_turing = False
        llm_override = (
            self._build_llm_override(self._model_cfg) if self._is_turing else None
        )

        if media is None:
            media = self._media_of_inputs(required_keys, kwargs)
        _detected_urls, _url_media_types, _url_to_key, _kept_media = media
        for u in _detected_urls:
            if u not in image_urls:
                image_urls.append(u)

        if not (self.read_inputs_as_text or self._is_protect):
            given = {key: kwargs.get(key) for key in required_keys}
            if row_data:
                given["row"] = row_context
            # A v2 judge is also told of a file that an answer only mentions. Today's
            # loop goes on sending the request it always sent for such a text.
            files = links_to_files(given, image_urls, mentioned=self._engine.v2)
            unread = [
                key
                for key, tell in (self._unread_links or {}).items()
                if (tell or self._engine.v2)
                # The same picture can be attached for another input.
                and not all_attached(given.get(key), image_urls)
            ]
            if names := [*dict.fromkeys([*unread, *files.unseen])]:
                rendered_prompt += "\n\n" + linked_files_note(
                    names,
                    beside_attached=not files.attached.isdisjoint(names),
                    hidden=any(hides_a_link(given.get(name)) for name in names),
                )
            if self._engine.v2:
                lost = links_to_files(given, image_urls).unseen
                self._linked_files = len(set().union(*lost.values())) + len(
                    [key for key in unread if key not in lost]
                )

        # Switch model client for modalities that need it.
        needed = [kind for kind in _url_media_types.values() if kind]
        if self._is_turing and not self._engine.v2:
            # Today's loop takes the larger Turing model for a text that only ends in
            # the link to a document or a recording. Such evals work, so they keep
            # their judge. On v2, and with an own model, the chosen one judges.
            needed += [
                kind
                for key in required_keys
                if isinstance(text := kwargs.get(key), str)
                for kind, ends in (("audio", AUDIO_ENDS), ("pdf", PDF_ENDS))
                if mentions_link_to(ends, text)
            ]
        for media_type in needed:
            if media_type in {"audio", "pdf"}:
                llm_override = self._resolve_multimodal_override(media_type)

        self._media_types = sorted(set(needed))

        # Auto-upgrade agent_mode from "quick" to "auto" when we've
        # loaded context data. Quick mode disables tools, so the pointer
        # markers we just emitted would be dead weight. Auto gives the
        # agent up to 7 iterations with tools enabled — enough to explore
        # the loaded context without running up cost.
        if self._has_context_data and (self.agent_mode or "").lower() == "quick":
            logger.info(
                "auto_upgrading_agent_mode_for_context_exploration",
                eval_id=self._current_eval_id,
            )
            self.agent_mode = "auto"

        self._loaded_inputs = set(_loaded_context_roots)
        if _has_trace_data:
            self._loaded_inputs.add("row")

        # A nested evaluation can replace the instance's current ID and flags.
        eval_id = self._current_eval_id
        has_context = _has_trace_data or self._has_context_data

        def clear_eval_context():
            if has_context:
                from ai_tools.tools.web.trace_explorer import clear_context_data

                clear_context_data(eval_id)

        # 2b. Protect fast path — single gateway call, no agent loop.
        call_type = kwargs.get("call_type", "")
        if self._is_protect or call_type in ("protect", "protect_flash"):
            try:
                return self._run_protect(
                    kwargs=kwargs,
                    call_type=call_type,
                    start_time=start_time,
                    protect_runtime=protect_runtime,
                )
            except GradingError as e:
                # The same terminal event as the agent path below.
                logger.error(
                    "agent_evaluator_error",
                    error_code=e.code,
                    eval_id=self._current_eval_id,
                    model=self._model,
                    **e.diagnostics,
                )
                raise
            finally:
                clear_eval_context()

        # 3. Run the agent loop
        logger.info(
            "agent_eval_run_agent_start",
            eval_id=self._current_eval_id,
            agent_mode=self.agent_mode,
            model=self._model,
            has_trace_data=_has_trace_data,
            has_context_data=self._has_context_data,
            image_url_count=len(image_urls) if image_urls else 0,
        )

        from agentic_eval.core_evals.run_prompt.litellm_models import (
            MissingProviderKeyError,
        )

        try:
            agent_result = self._run_agent(
                rendered_prompt,
                few_shot_text=few_shot_text,
                few_shot_count=few_shot_count,
                row_data=row_data,
                image_urls=image_urls,
                include_trace_explorer=(_has_trace_data or self._has_context_data),
                llm_override=llm_override,
                url_media_types=_url_media_types,
                url_to_key=_url_to_key,
                tool_scaffolding=tool_scaffolding,
                hosted_roots=_scaffold_roots if _hosted else None,
                kept_media=_kept_media,
                examples=examples,
            )
            return self._build_result(
                agent_result, int((time.time() - start_time) * 1000)
            )
        except (MediaNotAccessibleError, EvalConfigError) as exc:
            if self._engine.v2 and isinstance(exc, GradingError):
                exc.diagnostics.update(self._engine_record())
            raise
        except MissingProviderKeyError as exc:
            logger.warning(
                "agent_eval_missing_provider_key",
                provider=exc.provider,
                model=self._effective_model or self._model,
                eval_id=self._current_eval_id,
            )
            raise
        except ManagedGatewayRequiredError:
            # Managed-only model on a deployment without the gateway: a clean
            # configuration/entitlement failure, not an internal error. Log it
            # as such and re-raise so the actionable message reaches the user
            # instead of the generic USER_FACING_EVAL_FAILED.
            logger.warning(
                "agent_eval_managed_model_requires_license",
                model=self._effective_model or self._model,
                eval_id=self._current_eval_id,
            )
            raise
        except GradingError as e:
            # One terminal event at the evaluation boundary. Never log raw
            # provider bodies or judge content on this failure path.
            if self._engine.v2:
                e.diagnostics.update(self._engine_record())
            diagnostics = _extract_gateway_diagnostics(e)
            logger.error(
                "agent_evaluator_error",
                error_code=e.code,
                eval_id=self._current_eval_id,
                model=self._model,
                **{
                    k: v
                    for k, v in diagnostics.items()
                    if k in {"upstream_status_code", "gateway_request_id"}
                },
                **e.diagnostics,
            )
            raise
        except Exception as e:
            from tfc.utils.safe_traceback import sanitized_exception_traceback

            diagnostics = _extract_gateway_diagnostics(e)
            logger.error(
                "agent_evaluator_error",
                error_type=type(e).__name__,
                eval_id=self._current_eval_id,
                model=self._model,
                exception_traceback=sanitized_exception_traceback(e),
                **{
                    k: v
                    for k, v in diagnostics.items()
                    if k in {"upstream_status_code", "gateway_request_id"}
                },
            )
            # Preserve the specific generic message raised from inner
            # paths (USER_FACING_EVAL_FAILED). Re-wrapping here would
            # destroy the deliberately-curated user-facing string.
            if isinstance(e, ValueError) and str(e) == USER_FACING_EVAL_FAILED:
                raise
            raise ValueError(USER_FACING_EVAL_FAILED) from e
        finally:
            clear_eval_context()

    def _media_of_inputs(
        self, required_keys: list, kwargs: dict
    ) -> tuple[list[str], dict[str, str], dict[str, str], dict | None]:
        """``detect_eval_media`` of the mapped inputs, and the bodies it kept. The
        files come in the order in which the criteria name their inputs."""
        _input_dict = {
            key: kwargs.get(key, "") for key in self._in_template_order(required_keys)
        }
        # The sniff keeps judge media so it is fetched once. Protect and
        # text-only reads never send media, so they skip keeping media bytes.
        _call_kind = kwargs.get("call_type", "")
        _protect = self._is_protect or _call_kind in ("protect", "protect_flash")
        _kept_media: dict | None = (
            None if (_protect or self.read_inputs_as_text) else {}
        )
        if self.read_inputs_as_text:
            return [], {}, {}, _kept_media
        urls, types, url_to_key = AgentEvaluator.detect_eval_media(
            _input_dict,
            raise_on_unfetchable=True,
            kept_media=_kept_media,
            organization_id=self.organization_id,
            unread_links=self._unread_links,
        )
        # What is recognized by its content is found after all that has an extension.
        places = {key: place for place, key in enumerate(_input_dict)}
        urls.sort(key=lambda url: places.get(url_to_key.get(url), 0))
        self._file_names = _names_of_files(_input_dict, urls)
        return urls, types, url_to_key, _kept_media

    def _in_template_order(self, keys: list) -> list:
        """The inputs as the criteria name them. The saved list can have any order."""
        text = self.rule_prompt or ""

        def place(key: object) -> int:
            named = re.search(
                rf"\{{[{{%][^{{}}]*?(?<![\w.]){re.escape(str(key))}(?!\w)", text
            )
            return named.start() if named else len(text)

        return sorted(keys, key=place)

    def _explicit_context_scaffolding_legacy(
        self, kwargs: dict, in_message: Collection[str] = ()
    ) -> str:
        """The explicit data_injection branch from before the span
        input/output digest existed, unchanged, for ``context_evidence``
        False (the caller runs it only when the prompt references no context
        root). Loads each toggled context into the explore_trace store and
        returns the scaffolding it adds, built from the prompts.*_LEGACY
        text. As before, each flag is handled on its own (a root toggled by
        both its snake_case and camelCase flag loads and prints twice) and a
        missing context is skipped silently, and so is a root that stands whole
        in the message (``in_message``, v2 only).
        """
        import json as _json_explicit

        from ai_tools.tools.web.trace_explorer import load_context_data as _load_ctx

        tool_scaffolding = ""
        _explicit_loaded: list[tuple[str, int]] = []
        for _flag, _kwarg_key in EXPLICIT_FLAG_TO_KWARG.items():
            if self.data_injection.get(_flag):
                _data = kwargs.get(_kwarg_key)
                if _data is None:
                    continue
                _root = EXPLICIT_FLAG_TO_ROOT[_flag]
                if _root in in_message:
                    continue
                _load_ctx(self._current_eval_id, _root, _data)
                self._has_context_data = True
                try:
                    _size = len(_json_explicit.dumps(_data, default=str))
                except (TypeError, ValueError, RecursionError):
                    _size = len(str(_data))
                _explicit_loaded.append((_root, _size))

        if _explicit_loaded:
            # Context definitions: same CONTEXT_REF strings as auto-context.
            _explicit_root_names = {r for r, _ in _explicit_loaded}
            tool_scaffolding += "## Context Reference\n"
            for _root in _AUTO_CONTEXT_ROOTS:
                if _root in _explicit_root_names:
                    tool_scaffolding += CONTEXT_REF_BY_ROOT[_root]

            tool_scaffolding += EXPLICIT_TOOL_INTRO_LEGACY.format(
                eval_id=self._current_eval_id
            )
            for _root, _size in _explicit_loaded:
                _rd = kwargs.get(f"{_root}_context", {})
                tool_scaffolding += f"**{_root}**:\n"
                if isinstance(_rd, dict):
                    if (
                        _root == "trace"
                        and _is_numeric_stat(_rd.get("span_count"))
                        and _rd["span_count"] > 0
                    ):
                        raw_errors = _rd.get("error_count", 0)
                        tool_scaffolding += EXPLICIT_TRACE_PATH_LEGACY.format(
                            span_count=_rd["span_count"],
                            error_count=(
                                raw_errors if _is_numeric_stat(raw_errors) else 0
                            ),
                        )
                    elif (
                        _root == "session"
                        and _is_numeric_stat(_rd.get("trace_count"))
                        and _rd["trace_count"] > 0
                    ):
                        raw_total_spans = _rd.get("total_spans", 0)
                        tool_scaffolding += EXPLICIT_SESSION_PATH_LEGACY.format(
                            trace_count=_rd["trace_count"],
                            total_spans=(
                                raw_total_spans
                                if _is_numeric_stat(raw_total_spans)
                                else 0
                            ),
                        )
                    elif _root in EXPLICIT_PATH_BY_ROOT_LEGACY:
                        tool_scaffolding += EXPLICIT_PATH_BY_ROOT_LEGACY[_root]
        return tool_scaffolding

    def _run_protect(
        self,
        kwargs: dict,
        call_type: str,
        start_time: float,
        *,
        protect_runtime: bool = False,
    ) -> "EvalResult":
        """Run Protect; unreadable runtime output is Failed, not an error."""
        from ee.protect.helper import ProtectHelper

        is_flash = call_type == "protect_flash"
        eval_name = kwargs.get("eval_name") or self.rule_prompt or ""

        # Validate input types
        input_types = kwargs.get("input_type") or []
        if isinstance(input_types, str):
            input_types = [input_types]
        if input_types:
            ProtectHelper.validate_input_types(input_types)

        # Resolve the gateway alias model name
        alias = ProtectHelper.resolve_alias(eval_name, is_flash=is_flash)

        # Resolve max_tokens — configurable via kwargs (e.g. from guardrail config)
        default_max_tokens = 150 if not is_flash else 128
        protect_max_tokens = default_max_tokens
        raw_mt = kwargs.get("max_tokens")
        if raw_mt is not None:
            try:
                protect_max_tokens = int(raw_mt)
            except (ValueError, TypeError):
                pass

        # Build protect-specific messages. Support both "input" and "inputs" keys.
        inputs = kwargs.get("inputs") or []
        if not inputs:
            single_input = kwargs.get("input") or kwargs.get("output") or ""
            inputs = [single_input] if single_input else []
        if isinstance(inputs, str):
            inputs = [inputs]
        messages = ProtectHelper.build_messages(
            eval_name,
            inputs,
            input_types,
            is_flash=is_flash,
            max_tokens=protect_max_tokens,
            organization_id=self.organization_id,
        )

        logger.info(
            "agent_eval_protect_start",
            eval_id=self._current_eval_id,
            alias=alias,
            is_flash=is_flash,
            eval_name=eval_name,
        )

        # Single LLM call using the resolved alias
        from agentic_eval.core.llm.llm import (
            LLM,
            GatewayDeadlineExceeded,
            GatewayTransportError,
        )

        # The budget starts before the client is built: resolving the
        # gateway client can itself fetch a service token.
        timeout_seconds = _protect_timeout_seconds()
        deadline_monotonic = time.monotonic() + timeout_seconds
        llm = LLM(
            provider="protect" if not is_flash else "protect_flash",
            model_name=alias,
            temperature=0.0,
            max_tokens=protect_max_tokens,
        )
        try:
            response = llm._try_gateway_completion(
                {
                    "model": alias,
                    "messages": messages,
                    "temperature": 0.0,
                    "max_tokens": protect_max_tokens,
                    "stream": False,
                },
                deadline_monotonic=deadline_monotonic,
                raise_on_transport_failure=True,
            )
        except GatewayDeadlineExceeded as exc:
            raise GradingError(
                "upstream_timeout", timeout_seconds=timeout_seconds
            ) from exc
        except GatewayTransportError as exc:
            # Only a transport outage (connection, timeout, gateway 5xx after
            # the retries) is retryable upstream unavailability.
            raise UpstreamUnavailableError(
                "Protect evaluation failed: gateway unreachable "
                "(connection, timeout or 5xx)."
            ) from exc

        if response is None:
            # No gateway client, a skipped gateway, or a 4xx/auth error: a
            # configuration fault, kept on the server-error path.
            raise ValueError(
                "Protect evaluation failed: gateway unavailable or returned no response."
            )

        # Extract content from gateway response
        content = ""
        if hasattr(response, "choices") and response.choices:
            msg = response.choices[0].message
            content = msg.content if msg else ""

        logger.info(
            "agent_eval_protect_raw_response",
            alias=alias,
            content=content[:500] if content else "EMPTY",
        )

        # Evaluation output must be readable to count as a grade. Runtime
        # guardrails instead read unreadable output as Failed (Protect and
        # Flash): raising here turns a verdict into an outage fail_open admits.
        if not protect_runtime and not ProtectHelper.has_verdict(
            content, is_flash=is_flash
        ):
            raise GradingError(
                "invalid_output" if (content or "").strip() else "empty_output",
                content_length=len(content or ""),
            )

        # Parse using ProtectHelper
        parsed = ProtectHelper.parse_response(content, is_flash=is_flash)

        # Build EvalResult
        end_time = time.time()
        eval_runtime_ms = int((end_time - start_time) * 1000)

        label = (parsed.get("choices") or ["Failed"])[0]
        explanation = parsed.get("explanation", "")
        is_failure = label.lower() == "failed"

        # Flip if reverse_output is set, but only for a readable verdict: an
        # unreadable reply defaults to Failed and must never flip to a pass.
        readable = ProtectHelper.has_verdict(content, is_flash=is_flash)
        if not readable:
            is_failure = True
            explanation = (
                "Protect Flash returned no readable verdict."
                if is_flash
                else "Protect returned no readable verdict."
            )
        elif self._reverse_output:
            is_failure = not is_failure

        # Token usage from gateway response
        usage = {}
        if hasattr(response, "usage") and response.usage:
            usage = {
                "prompt_tokens": response.usage.prompt_tokens or 0,
                "completion_tokens": response.usage.completion_tokens or 0,
                "total_tokens": response.usage.total_tokens or 0,
            }

        # Update instance token/cost tracking (read by eval_runner for billing)
        self.token_usage.update(usage)
        try:
            from agentic_eval.core_evals.fi_utils.token_count_helper import (
                calculate_total_cost,
            )

            self.cost.update(calculate_total_cost(alias, self.token_usage))
        except Exception:
            pass

        from agentic_eval.core_evals.fi_evals.base_evaluator import EvalResult

        return EvalResult(
            output=label,
            failure=is_failure,
            reason=explanation,
            runtime=eval_runtime_ms,
            metadata={
                "model": alias,
                "call_type": call_type,
                "is_flash": is_flash,
                # Whether the reply carried a readable verdict; guardrail
                # runtime only reports a pass when it did.
                "verdict_readable": ProtectHelper.has_verdict(
                    content, is_flash=is_flash
                ),
                "token_usage": usage,
                **{
                    k: v
                    for k, v in parsed.items()
                    if k not in ("choices", "explanation")
                },
            },
        )

    @staticmethod
    def _media_placeholder(value: str) -> "str | None":
        """Return placeholder text for image / audio / PDF URLs, or None for non-media values."""
        if not isinstance(value, str):
            return None
        if leads_to(AUDIO_ENDS, value):
            return ATTACHED_MEDIA["audio"]
        if leads_to(IMAGE_ENDS, value):
            return ATTACHED_MEDIA["image"]
        if leads_to(PDF_ENDS, value):
            return ATTACHED_MEDIA["pdf"]
        return None

    @staticmethod
    def _jinja_env(
        finalize: Any = None, kind: type[SandboxedEnvironment] = SandboxedEnvironment
    ) -> Any:
        """Build the sandboxed Jinja2 environment used for eval prompt rendering."""
        from agentic_eval.core_evals.fi_utils.utils import PreserveUndefined

        env_kwargs: dict[str, Any] = {
            "variable_start_string": "{{",
            "variable_end_string": "}}",
            "undefined": PreserveUndefined,
        }
        if finalize is not None:
            env_kwargs["finalize"] = finalize
        # Sandboxed: templates are user-authored; a plain Environment lets
        # `{{ ''.__class__.__mro__[1].__subclasses__() }}` reach subprocess/os
        # (SSTI -> RCE).
        return kind(**env_kwargs)

    @staticmethod
    def _jinja_render(
        template_str: str,
        context: dict,
        finalize: Any = None,
        bindings: dict[str, str] | None = None,
        env: SandboxedEnvironment | None = None,
    ) -> str:
        """Render a Jinja2 template, preserving unknown ``{{key}}`` placeholders.

        Falls back to literal placeholder substitution on syntax or sandbox
        errors so mapped payloads still reach the model as plain text.
        """
        jinja_env = env if env is not None else AgentEvaluator._jinja_env(finalize)
        render_ctx = (
            render_variables(context, bindings, jinja_env) if bindings else context
        )
        try:
            return jinja_env.from_string(template_str).render(**render_ctx)
        except (jinja2.TemplateSyntaxError, jinja2.exceptions.SecurityError):
            # Sandbox rejection or parse failure: literal substitution fallback
            # so the payload reaches the LLM as literal text instead of crashing.
            return replace_placeholders_literally(template_str, context, bindings)

    @staticmethod
    def render_eval_prompt(
        rule_prompt: str, input_dict: dict, input_types: dict | None = None
    ) -> str:
        """Render rule_prompt for display in the error localizer and similar contexts.

        Full Jinja2 rendering of ``rule_prompt``. Media URLs are replaced with placeholder
        text pointing to the attached content block; unknown variables stay as ``{{key}}``.
        """
        import json as _json

        context: dict = {}
        for key, value in (input_dict or {}).items():
            placeholder = AgentEvaluator._media_placeholder(value)
            if placeholder is not None:
                context[key] = placeholder
            elif isinstance(value, str):
                context[key] = value
            elif isinstance(value, (dict, list)):
                try:
                    context[key] = _json.dumps(value, default=str, ensure_ascii=False)
                except Exception:
                    context[key] = str(value)
            else:
                context[key] = value

        return AgentEvaluator._jinja_render(rule_prompt or "", context)

    @staticmethod
    def _build_llm_override(cfg) -> dict:
        """Build an llm_override dict from a ModelConfig."""
        return {
            "provider": cfg.model_name,
            "model": cfg.model_name,
            "max_tokens": cfg.max_tokens,
            "temperature": cfg.temperature,
        }

    @staticmethod
    def _managed_ai_available() -> bool:
        """Whether the managed-AI gateway can be reached in this deployment.

        Managed transport needs either cloud infra or a self-hosted EE
        license that actually includes managed Falcon/Turing compute.
        Anywhere else the activation client fails with ACTIVATION_FAILED,
        so callers must route the eval's own model through its native
        provider instead.

        This is a deployment-level question (is the gateway reachable at
        all), not a per-org entitlement: on cloud the gateway always exists
        and per-org Turing access is enforced at model selection, so no
        org_id is needed here. We consult the capability service rather than
        DeploymentMode.is_ee() so an *expired* or managed-compute-excluded
        EE license correctly routes direct instead of hitting a gateway that
        would reject it.
        """
        try:
            from tfc.capabilities import service
            from tfc.licensing.types import DeploymentLocation
        except ImportError:
            return False

        if service.get_deployment_location() == DeploymentLocation.CLOUD:
            return True
        # Self-hosted: reachable only when the license entitles managed
        # compute. check() consults the license snapshot and is org-agnostic
        # off-cloud, so no org_id is required.
        return service.check("falcon_ai").allowed

    @staticmethod
    def _provider_for_user_model(model: object) -> str | None:
        """Map a user-selected model to a FalconLLMClient provider for the
        direct (non-managed) transport path.

        Returns the provider, or None for genuinely unknown families so the
        caller keeps its existing default. Raises ManagedGatewayRequiredError
        for Turing/Protect models: they run only through the managed gateway,
        so returning None would strand the eval on the dead managed path
        (ACTIVATION_FAILED) — the exact failure this fallback exists to avoid.
        """
        name = str(model or "").lower()

        # Turing/Protect are managed-gateway-only — there is no direct
        # provider to fall back to. Fail loudly instead of returning None
        # (which the caller reads as "keep the managed default").
        if name.startswith(("turing_", "protect")):
            raise ManagedGatewayRequiredError(
                f"'{model}' is a FutureAGI managed model and needs a FutureAGI "
                "license (managed gateway) to run. Select a model from your own "
                "provider (OpenAI, Anthropic, Bedrock, Vertex), or add a "
                "license to use managed models."
            )

        prefix = name.split("/", 1)[0] if "/" in name else ""
        base = name.split("/")[-1]

        # Bedrock first: explicit `bedrock/…` ids AND bare cross-region
        # inference-profile ids (`us.` / `eu.` / `apac.` / `global.` prefix,
        # e.g. `us.anthropic.claude-…`). Direct calls resolve saved workspace
        # or organization AWS Bedrock credentials before inference.
        if name.startswith("bedrock/") or name.startswith(
            ("us.", "eu.", "apac.", "global.")
        ):
            return "bedrock"

        provider = None
        if prefix == "vertex_ai" or base.startswith("gemini"):
            provider = "vertex_ai"
        elif base.startswith("claude"):
            provider = "anthropic"
        elif base.startswith(("gpt", "o1", "o3", "o4", "chatgpt")):
            provider = "openai"
        if prefix and provider and prefix not in _OWN_PREFIXES[provider]:
            return None
        return provider

    def _resolve_direct_provider_client_kwargs(
        self, provider: str, model: str
    ) -> tuple[str, dict[str, Any]]:
        """Resolve saved workspace/org provider credentials for direct evals.

        Workspace credentials take precedence over organization-level fallback
        via ``LiteLLMModelManager.get_provider_api_key``. With no key saved for
        either, a self-hosted install's server-wide OpenAI, Anthropic or
        Bedrock key is used, and its own gateway for Gemini and Vertex AI
        models (``_server_has_provider_key``): the client is then built with no
        credentials and reads the server's settings itself. Raises
        ``MissingProviderKeyError``, or ``InvalidProviderKeyError`` for a saved
        key that is not usable, before constructing the LLM client.
        """
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            InvalidProviderKeyError,
            LiteLLMModelManager,
            MissingProviderKeyError,
        )
        from model_hub.utils.custom_model_credentials import normalize_saved_key_config

        if not self.organization_id:
            raise MissingProviderKeyError(provider)

        manager = LiteLLMModelManager(model)
        lookup_provider = provider
        if provider == "vertex_ai":
            try:
                raw_creds = manager.get_provider_api_key(
                    self.organization_id, "vertex_ai", self.workspace_id
                )
            except MissingProviderKeyError as exc:
                if isinstance(exc, InvalidProviderKeyError):
                    raise
                if model.lower().startswith("vertex_ai/"):
                    if _server_has_provider_key(provider):
                        return model, {}
                    raise
                try:
                    raw_creds = manager.get_provider_api_key(
                        self.organization_id, "gemini", self.workspace_id
                    )
                    lookup_provider = "gemini"
                except MissingProviderKeyError as gemini_exc:
                    if isinstance(gemini_exc, InvalidProviderKeyError):
                        raise
                    if _server_has_provider_key(provider):
                        return model, {}
                    raise exc from None
        else:
            try:
                raw_creds = manager.get_provider_api_key(
                    self.organization_id, provider, self.workspace_id
                )
            except MissingProviderKeyError as exc:
                if isinstance(
                    exc, InvalidProviderKeyError
                ) or not _server_has_provider_key(provider):
                    raise
                return model, {}

        creds = normalize_saved_key_config(raw_creds)
        native_model = model
        for prefix in ("openai/", "anthropic/", "bedrock/", "vertex_ai/", "gemini/"):
            if native_model.lower().startswith(prefix):
                native_model = native_model[len(prefix) :]
                break

        return _direct_client_kwargs(
            provider,
            native_model,
            creds,
            key_provider=lookup_provider,
            invalid_key=InvalidProviderKeyError,
        )

    def _own_model_not_supported(self, model: str, provider: str) -> EvalConfigError:
        """Log and build the error for a model this evaluator cannot call
        without the managed gateway."""
        logger.warning(
            "agent_eval_own_model_provider_not_supported",
            provider=provider,
            eval_id=self._current_eval_id,
        )
        return EvalConfigError(
            f"Agent evaluations can't call '{model}' directly, because its "
            "provider is not supported for them without a FutureAGI license. "
            "Select an OpenAI-compatible, Azure OpenAI, Anthropic, Gemini, "
            "Vertex AI or Bedrock model, or add a license."
        )

    def _saved_custom_model(self, model: str) -> Any:
        """The custom model (Settings > AI Providers) of this name, or None."""
        if not self.organization_id or not model:
            return None
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            resolve_scoped_custom_model,
        )

        return resolve_scoped_custom_model(
            self.organization_id, model, workspace_id=self.workspace_id
        )

    def _is_own_model_by_managed_name(self) -> bool:
        """Whether a custom model with the name of a managed one, such as
        "my-server/turing_flash", is meant. Where the managed models can be had they
        judge, as they do for every custom model."""
        if not self._is_turing or self._managed_ai_available():
            return False
        try:
            return self._saved_custom_model(str(self._model)) is not None
        except ValidationError:
            # The run names no organization or workspace that could have one.
            return False

    def _resolve_own_model(self, model: str) -> _DirectModel | None:
        """How to call ``model`` directly, or None when nothing says how.

        A custom model comes first, whatever it is named: it runs at its own
        address with its own credentials. Otherwise its name says whose it is, and
        where it does not, the model catalog says whose saved key to use.
        """
        saved = self._saved_custom_model(model)
        if saved is not None:
            return self._custom_model_client(saved)
        provider = self._provider_for_user_model(model)
        if provider is not None:
            return _DirectModel(
                provider,
                *self._resolve_direct_provider_client_kwargs(provider, model),
            )
        if not self.organization_id or not model:
            return None
        return self._catalog_model_client(model)

    def _custom_model_client(self, saved: Any) -> _DirectModel:
        """Call a custom model with the credentials saved with it, never with
        a provider key or the server's environment."""
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            InvalidCustomModelKeyError,
        )
        from model_hub.utils.custom_model_credentials import (
            custom_model_credential_error,
            is_filled_secret,
            normalize_saved_key_config,
        )

        model = saved.user_model_id
        saved_provider = str(saved.provider or "").strip().lower()
        provider = _DIRECT_CLIENT_PROVIDERS.get(saved_provider)
        if provider is None:
            raise self._own_model_not_supported(model, saved_provider)
        error = custom_model_credential_error(saved_provider, saved.actual_json)
        if error:
            raise InvalidCustomModelKeyError(saved.provider, error)
        creds = normalize_saved_key_config(saved.actual_json)
        name = model
        # An OpenAI-compatible server gets the name exactly as saved: a slash
        # is part of its own model ids.
        if not (
            provider == "openai"
            and isinstance(creds, dict)
            and is_filled_secret(creds.get("api_base"))
        ):
            name = _without_provider_prefix(model, saved_provider)
        name, client_kwargs = _direct_client_kwargs(
            provider,
            name,
            creds,
            key_provider=saved_provider,
            invalid_key=InvalidCustomModelKeyError,
        )
        return _DirectModel(
            provider,
            name,
            client_kwargs,
            pricing={
                "input_per_1M_tokens": saved.input_token_cost,
                "output_per_1M_tokens": saved.output_token_cost,
            },
        )

    def _catalog_model_client(self, model: str) -> _DirectModel:
        """Call a catalog model with the key saved for its provider."""
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            InvalidProviderKeyError,
            LiteLLMModelManager,
            unavailable_model_message,
        )
        from model_hub.utils.custom_model_credentials import normalize_saved_key_config

        manager = LiteLLMModelManager(
            model,
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
        )
        resolved = manager.resolve_model_alias(
            model,
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
        )
        if resolved is None:
            raise EvalConfigError(unavailable_model_message(model))
        catalog_provider, catalog_name = resolved
        catalog_provider = catalog_provider.strip().lower()
        provider = _DIRECT_CLIENT_PROVIDERS.get(catalog_provider)
        if provider is None:
            raise self._own_model_not_supported(model, catalog_provider)
        if provider not in (*_OPENAI_COMPATIBLE_PROVIDER_URLS, "azure"):
            name, client_kwargs = self._resolve_direct_provider_client_kwargs(
                provider, catalog_name
            )
            return _DirectModel(provider, name, client_kwargs, catalog_name)
        creds = normalize_saved_key_config(
            manager.get_provider_api_key(
                self.organization_id, provider, self.workspace_id
            )
        )
        name, client_kwargs = _direct_client_kwargs(
            provider,
            _without_provider_prefix(catalog_name, provider),
            creds,
            key_provider=provider,
            invalid_key=InvalidProviderKeyError,
        )
        return _DirectModel(provider, name, client_kwargs, catalog_name)

    def _resolve_multimodal_override(self, media_type: str) -> dict:
        """Resolve the LLM override for audio/PDF inputs.

        Turing models share a common credential pool. Rather than
        rejecting the run when the user's selected Turing model doesn't
        natively support the modality, auto-upgrade to the
        multimodal-capable Turing model and log the switch. The
        alternative — raising a ``ValueError`` — makes every audio eval
        fail the moment a user saves their config with the default
        ``turing_flash``, which is the common case.
        """
        if self._is_turing:
            natively_supports = (
                media_type == "audio" and ModelConfigs.supports_audio(self._model)
            ) or (media_type == "pdf" and ModelConfigs.supports_pdf(self._model))
            if not natively_supports:
                logger.info(
                    "multimodal_auto_upgraded_to_xl",
                    from_model=self._model,
                    media_type=media_type,
                    eval_id=self._current_eval_id,
                )
            self._effective_model = ModelConfigs.TURING_LARGE_XL.model_name
            return self._build_llm_override(ModelConfigs.TURING_LARGE_XL)
        multimodal_provider = os.environ.get("FALCON_MULTIMODAL_PROVIDER", "")
        multimodal_model = os.environ.get("FALCON_MULTIMODAL_MODEL", "")
        if not multimodal_provider or not multimodal_model:
            logger.error(
                "multimodal_provider_not_configured",
                **self._failure_context(),
            )
            raise ValueError(USER_FACING_EVAL_FAILED)
        return {"provider": multimodal_provider, "model": multimodal_model}

    def _render_prompt(
        self,
        required_keys: list,
        kwargs: dict,
        optional_keys: list | None = None,
    ) -> str:
        """Render the Jinja2 template with variable values, applying context windowing.

        `optional_keys` lists keys that may legitimately be missing at run time.
        Missing optional keys are rendered as an explicit "(not provided)" marker
        in the data section so the LLM knows the field was intentionally absent
        rather than forgotten.

        Auto-context: if the rule_prompt references `{{row}}` / `{{row.X}}` /
        `{{span}}` / `{{trace}}` / `{{session}}`, the corresponding context
        dict from kwargs (`row_context`, `span_context`, etc.) is bound to
        Jinja as `row` / `span` / `trace` / `session`. Dotted access
        (`{{row.field_a}}`) works natively via Jinja's getattr/getitem. Bare
        references (`{{row}}`) get a JSON-stringified version of the dict if
        small, or a compact pointer marker if large (actual large-data
        exploration is handled by the existing row_context + trace_explorer
        path further down in `_evaluate`).
        """
        import json as _json

        from ee.evals.llm.custom_prompt_evaluator.context_window import (
            fit_to_context,
        )

        optional_keys = optional_keys or []
        optional_set = set(optional_keys)

        # Jinja `finalize` hook: applied to every variable substitution
        # output before it becomes part of the rendered string. We use it
        # to JSON-serialize dict and list values that come through dotted
        # auto-context access (e.g. `{{call.transcript}}` returning a list
        # of turns). Without this, Jinja falls back to Python's repr which
        # emits ugly single-quoted `[{'speaker': ...}]`. We also cap the
        # serialized size so huge nested structures don't explode the
        # prompt — the excess is truncated with a "..." marker.
        _FINALIZE_MAX_CHARS = _MAX_CONTEXT_CHARS

        v2 = self._engine.v2
        if v2:
            from ee.evals.llm.agent_evaluator.inputs_v2 import (
                AbsentVariable,
                JudgeEnvironment,
                LongInputs,
                MediaAsText,
                absent_field,
                absent_input,
                in_words,
                input_text,
                new_mark,
                printer,
                prompt_parts,
                template_names,
                template_value,
            )
            from model_hub.utils.eval_input_validation import was_given

            hide_media = self._hide_media or MediaAsText()
        # v2: every text a placeholder was replaced with, to find the long ones.
        substituted: list[str] = []

        def _finalize(value):
            if isinstance(value, (dict, list)):
                try:
                    rendered_json = _json.dumps(
                        value, default=str, ensure_ascii=False, indent=2
                    )
                except Exception:
                    return str(value)
                if len(rendered_json) > _FINALIZE_MAX_CHARS:
                    return (
                        rendered_json[:_FINALIZE_MAX_CHARS]
                        + "\n... [truncated — value is too large to fully inline]"
                    )
                return rendered_json
            return value

        _media_placeholder = AgentEvaluator._media_placeholder

        template_context = {}
        data_display = {}
        missing_optional = []
        for key in required_keys:
            if v2:
                value: Any = kwargs.get(key)
                given = was_given(kwargs, key)
                placeholder = (
                    None if self.read_inputs_as_text else _media_placeholder(value)
                )
                # Whole, whatever its length: the first-message rule decides
                # what gives way, and leaves a handle to the rest.
                if placeholder is not None:
                    template_context[key] = data_display[key] = placeholder
                    continue
                template_context[key] = template_value(
                    value, name=key, given=given, optional=key in optional_set
                )
                if is_printed_only(key):
                    # Such a name can only be printed, and not by Jinja.
                    template_context[key] = in_words(template_context[key])
                absent = absent_input(value, given=given)
                data_display[key] = (
                    hide_media(input_text(value)) if absent is None else absent
                )
                continue
            if key in kwargs and kwargs[key] not in (None, "", [], {}):
                value = kwargs[key]
                placeholder = (
                    None if self.read_inputs_as_text else _media_placeholder(value)
                )
                if placeholder is not None:
                    template_context[key] = placeholder
                    data_display[key] = placeholder
                    continue
                # Apply context windowing for large values
                if isinstance(value, str) and len(value) > _MAX_CONTEXT_CHARS:
                    value = fit_to_context(
                        value, max_total_chars=_MAX_CONTEXT_CHARS, label=key
                    )
                elif isinstance(value, (dict, list)):
                    serialized = _json.dumps(value, default=str)
                    if len(serialized) > _MAX_CONTEXT_CHARS:
                        value = fit_to_context(
                            value, max_total_chars=_MAX_CONTEXT_CHARS, label=key
                        )
                    else:
                        value = serialized  # Convert dict/list to JSON string
                template_context[key] = value
                data_display[key] = value
            elif key in optional_set:
                # Intentionally absent: empty string for Jinja (falsy), and
                # a human-readable marker in the data display for the LLM.
                template_context[key] = ""
                data_display[key] = "(not provided)"
                missing_optional.append(key)

        # Also build a data section with all variable values clearly labeled
        # This ensures the LLM always knows what values were provided
        if data_display and not v2:
            data_section = "\n\n--- Input Data ---\n"
            for k, v in data_display.items():
                val_str = str(v)
                if len(val_str) > 500:
                    val_str = val_str[:500] + "..."
                data_section += f"<{k}>{val_str}</{k}>\n"
            data_section += "--- End Input Data ---"
            if missing_optional:
                data_section += (
                    f"\n\nNote: the following optional fields were not provided and "
                    f"should be ignored in your evaluation: {', '.join(missing_optional)}."
                )
        else:
            data_section = ""

        # Pre-process: variable names with spaces are not valid Jinja
        # identifiers. Bind their values as render variables so mapped data
        # is never compiled as template text.
        if v2:
            mark = new_mark([self.rule_prompt or "", *map(str, data_display.values())])
            mark_long = LongInputs(data_display, mark)
            jinja_env = AgentEvaluator._jinja_env(
                finalize=printer(hide_media, substituted, mark_long),
                kind=JudgeEnvironment,
            )
        else:
            jinja_env = AgentEvaluator._jinja_env(finalize=_finalize)
        source_prompt = self.rule_prompt or ""
        safe_context = dict(template_context)
        unreadable = False
        try:
            prompt_to_render, bound_values = bind_spaced_placeholders(
                source_prompt, safe_context, kwargs, env=jinja_env
            )
        except SpacedPlaceholderUnclassifiableError as exc:
            unreadable = True
            logger.warning("agent_eval_template_fallback", reason=exc.reason)
            prompt_to_render, bound_values = bind_spaced_placeholders_as_text(
                source_prompt, safe_context, kwargs
            )
        except SpacedPlaceholderPositionError as exc:
            raise ValueError(
                "A variable whose name contains spaces can only be used on its "
                "own, as {{Variable Name}}."
            ) from exc

        for var_name in PLACEHOLDER_PATTERN.findall(prompt_to_render):
            stripped = var_name.strip()
            if " " not in stripped and "." in stripped and stripped in safe_context:
                # Jinja parses dots as nested access; numeric segments become
                # list indices. Skip auto-context roots (bound separately).
                root = stripped.split(".")[0]
                if root not in _AUTO_CONTEXT_ROOTS:
                    parts = stripped.split(".")
                    value = safe_context.pop(stripped)
                    nest_dotted_value(safe_context, parts, value)

        if v2 and not unreadable:
            unreadable = not jinja_env.can_read(prompt_to_render)

        # Auto-context binding: expose row / span / trace / session to Jinja
        # when referenced. Dotted access (`{{row.field_a}}`) works natively
        # via Jinja's getattr/getitem on the dict. For the bare form
        # (`{{row}}`), Jinja would stringify the dict with its Python repr,
        # which is noisy and unbounded; we substitute a size-aware version
        # of the value into `safe_context` upfront so bare refs render as
        # readable JSON (small) or as a compact pointer (large).
        #
        # Missing data: when a root is referenced in the prompt but the
        # caller didn't supply the matching `{root}_context` kwarg, we
        # pre-substitute `{{root}}` / `{{root.X}}` with a "(not provided)"
        # marker so Jinja never sees an undefined chain. PreserveUndefined
        # only guards `__str__`, not `__getattr__`, so a missing `row`
        # accessed as `{{row.field}}` would otherwise crash.
        # Track which auto-context roots were fully handled inside this
        # _render_prompt call. `_evaluate` uses this to skip the legacy
        # row_context auto-append logic so we don't duplicate the data.
        self._rendered_auto_roots = set()
        inlined_roots: dict[str, str] = {}

        auto_roots = self._auto_context_roots(prompt_to_render)
        # v2: roots that the template also binds itself. Rewriting ``{{row.x}}``
        # would hit its own ``row`` too, so Jinja alone tells them apart.
        names = template_names(prompt_to_render, jinja_env) if v2 else None
        own_names = names.own if names is not None else set()
        bare_pattern_by_root = {
            root: re.compile(r"\{\{\s*" + root + r"\s*\}\}")
            for root in _AUTO_CONTEXT_ROOTS
        }

        # Matches any `{{root.anything}}` form for a specific root.
        def _dotted_pattern(root):
            return re.compile(r"\{\{\s*" + root + r"(?:\.[A-Za-z_][\w]*)+\s*\}\}")

        BARE_INLINE_THRESHOLD = 5000  # chars — inline bare {{root}} if JSON fits
        for root in auto_roots:
            ctx_key = _AUTO_CONTEXT_KWARGS[root]
            data = kwargs.get(ctx_key)
            if data is None and root == "row":
                # `row` is special-cased to also accept the already-populated
                # `row_context` kwarg from the dataset path.
                data = kwargs.get("row_context")
            if data is None:
                # Substitute all dotted and bare references for this root
                # with "(not provided)" so Jinja doesn't try to resolve them.
                marker = f"({root} data not provided)"
                if root in own_names:
                    safe_context[root] = AbsentVariable(marker, root)
                    continue
                prompt_to_render = _dotted_pattern(root).sub(marker, prompt_to_render)
                prompt_to_render = bare_pattern_by_root[root].sub(
                    marker, prompt_to_render
                )
                continue

            # For dotted access, Jinja handles dict lookups natively. Expose
            # the dict under the root name.
            safe_context[root] = data
            self._rendered_auto_roots.add(root)
            if root in own_names:
                continue

            if v2:
                # A field that is empty, or that this row, span or call does not
                # have, says so instead of showing nothing or its bare name.
                jinja_env.roots[root] = data
            if v2 and unreadable:
                # Jinja does not see this template, so its text is changed.
                def _shown_field(match, data=data, root=root):
                    path = re.sub(r"[{}\s]", "", match.group(0))[len(root) + 1 :]
                    absent = absent_field(data, path)
                    if absent is None:
                        return match.group(0)
                    jinja_env.absent_fields[f"{root}.{path}"] = absent
                    return absent.shown

                prompt_to_render = _dotted_pattern(root).sub(
                    _shown_field, prompt_to_render
                )

            # For bare `{{root}}`, bind a size-aware string as render data so
            # rendering doesn't produce a Python repr and dataset/trace text
            # is never compiled as Jinja template syntax.
            if bare_pattern_by_root[root].search(prompt_to_render):
                # The span input/output digest is shown in its own section of
                # the user message; leave it out here so it neither repeats
                # nor pushes the bare value past the inline threshold.
                # Without ``context_evidence`` the value is inlined as is.
                inline_data = (
                    {k: v for k, v in data.items() if k != "span_io"}
                    if isinstance(data, dict) and self._reads_context_evidence
                    else data
                )
                try:
                    as_json = _json.dumps(inline_data, default=str, ensure_ascii=False)
                except Exception:
                    as_json = str(inline_data)
                if v2:
                    as_json = hide_media(as_json)
                if len(as_json) <= BARE_INLINE_THRESHOLD:
                    replacement = inlined_roots[root] = as_json
                else:
                    replacement = (
                        f"[{root} data — {len(as_json):,} chars, too large "
                        f"to inline. Call the `explore_trace` tool with "
                        f'root="{root}", action="keys" to see what\'s '
                        f'available, then action="get" query="field.path" '
                        f'or action="search" query="substring" to drill '
                        f"in. The eval_id is listed in the "
                        f"'Eval Context Available For Exploration' section "
                        f"below.]"
                    )
                prompt_to_render = _bind_bare_auto_root(
                    prompt_to_render,
                    bare_pattern_by_root[root],
                    replacement,
                    {str(k) for k in safe_context} | {str(k) for k in kwargs},
                    bound_values,
                )

        # In Jinja mode, parse JSON strings in safe_context to native objects
        # right before rendering, so {% for %} loops can iterate correctly.
        # This is done late so the rest of the pipeline (RAG, embedding,
        # data_display) still works with plain strings.
        if self.template_format == "jinja":
            for key in list(safe_context.keys()):
                val = safe_context[key]
                if isinstance(val, str):
                    stripped = val.strip()
                    if (stripped.startswith("[") and stripped.endswith("]")) or (
                        stripped.startswith("{") and stripped.endswith("}")
                    ):
                        try:
                            safe_context[key] = _json.loads(val)
                        except (ValueError, _json.JSONDecodeError):
                            pass

        if unreadable:
            if v2:
                safe_context = {
                    key: mark_long(value, key) if isinstance(value, str) else value
                    for key, value in (
                        (key, in_words(value)) for key, value in safe_context.items()
                    )
                }
                bound_values = {
                    key: mark_long(value, None) for key, value in bound_values.items()
                }
            rendered = replace_placeholders_literally(
                prompt_to_render, safe_context, bound_values
            )
        else:
            rendered = AgentEvaluator._jinja_render(
                prompt_to_render,
                safe_context,
                finalize=_finalize,
                bindings=bound_values,
                env=jinja_env,
            )

        if v2:
            # Also what was filled in as plain text, or stands in the criteria.
            rendered = hide_media(rendered)
            # Nothing but the loaded value is behind these, so the tool could only
            # repeat them. A trace or a session leads to spans that are stored, and
            # so does a span with a shortened value.
            self._roots_in_message = {
                root
                for root, text in inlined_roots.items()
                if root in ("row", "span", "call")
                and "[clipped, " not in text
                and text in rendered
            }
            self._read_as_text = (*map(str, data_display.values()), *substituted)
            # What the criteria do not show is added when the first message is
            # fitted, so that a value is never sent twice.
            self._prompt_parts = prompt_parts(
                template=source_prompt,
                rendered=rendered,
                inputs=data_display,
                substituted=substituted,
                optional=optional_set,
                tagged=mark_long.tagged,
            )
            self._prompt_parts.mark = mark
            for name, absent in jinja_env.absent_fields.items():
                self._prompt_parts.note_absent(name, absent)

        # Append the data section with XML-tagged values
        rendered += data_section

        logger.info(
            "agent_eval_rendered_prompt",
            original=self.rule_prompt[:100],
            rendered=rendered[:200],
            context_keys=list(safe_context.keys()),
            required_keys=required_keys,
        )
        return rendered

    def _run_agent(
        self,
        eval_prompt: str,
        image_urls: list | None = None,
        include_trace_explorer: bool = False,
        *,
        few_shot_text: str = "",
        few_shot_count: int = 0,
        row_data: str = "",
        llm_override: dict | None = None,
        url_media_types: dict | None = None,
        url_to_key: dict | None = None,
        tool_scaffolding: str = "",
        hosted_roots: set[str] | None = None,
        kept_media: dict | None = None,
        examples: list[str] | None = None,
    ) -> dict:
        """
        Run Falcon AI AgentLoop synchronously for evaluation.

        Creates a lightweight agent instance, configures it with eval-specific
        tools and instructions, runs the multi-turn loop, and returns the result.
        """
        # Import here to avoid circular imports
        from ee.agent_runtime import AgentLoop

        v2 = self._engine.v2
        if v2:
            from ee.evals.llm.agent_evaluator.inputs_v2 import (
                MediaAsText,
                PromptParts,
                fit_first_message_v2,
                hold_in,
                judge_window_tokens,
                room_in_chars,
                run_window_tokens,
            )
            from ee.evals.llm.agent_evaluator.prompts_v2 import (
                build_judge_system_prompt,
                judge_response_format,
            )
        client_class = JudgeModelClient if v2 else EvalLLMClient

        # Build tool context from stored org/workspace
        tool_context = self._build_tool_context()

        # Create a temporary conversation-like object
        conversation = _EvalConversation()

        # Create agent loop. agent_mode controls how many iterations are
        # allowed and whether tools are available:
        #   - "quick"  → 1 iteration, NO tools (single LLM call)
        #   - "auto"   → up to 7 iterations, tools available
        #   - "agent"  → up to 15 iterations, tools available (default deep eval)
        mode = (self.agent_mode or "agent").lower()
        if mode == "quick":
            agent = AgentLoop(tool_context, conversation)
            agent.MAX_ITERATIONS = 1
            if self._engine.name == "omega":
                # After one call there is no next step to choose, so Omega is never
                # started. The record, the log and the metrics name what runs. The
                # profile stays: this run is graded like the others of its group.
                self._engine = replace(
                    self._engine, name="python_v2", reason="quick_run"
                )
        elif mode == "auto":
            agent = AgentLoop(tool_context, conversation)
            agent.MAX_ITERATIONS = 7
        else:  # "agent" (default)
            agent = AgentLoop(tool_context, conversation)
            agent.MAX_ITERATIONS = 15
        # A chat ends at its token budget. A verdict must rest on all the
        # evidence, so an evaluation ends at its iteration limit instead.
        agent.STOP_AT_TURN_BUDGET = False

        # The name the token prices are looked up by, and a custom model's own
        # rates.
        priced_model = self._model
        own_rates: dict[str, Any] = {}
        # Override the default LLM when inputs require a more capable model.
        if llm_override:
            agent.llm_client = client_class(**llm_override)
        else:
            # Wrap the default client too so the non-override eval path
            # also gets per-iteration context management. The default
            # client was set inside ``AgentLoop.__init__`` from env
            # defaults; preserve its provider/model/temperature/etc.
            _default = agent.llm_client
            _provider = None if _default.use_managed_gateway else _default.provider
            _model = _default.model
            _client_kwargs: dict[str, Any] = {}
            if _default.use_managed_gateway and not self._managed_ai_available():
                # Self-hosted without cloud/license can't reach the managed
                # gateway (activation would fail). Route the eval's own
                # model through its native provider with the org/workspace's
                # saved provider credentials, else the server-wide key. A
                # custom model runs with the credentials saved with it.
                raw_model = str(self._effective_model or self._model or "")
                own_model = self._resolve_own_model(raw_model)
                if own_model is not None:
                    _provider = own_model.provider
                    _model = own_model.model
                    _client_kwargs = own_model.client_kwargs
                    priced_model = own_model.priced_model or priced_model
                    if own_model.pricing is not None:
                        own_rates = {
                            "fallback_pricing": own_model.pricing,
                            "custom_endpoint": True,
                        }
                    if "vertex_credentials" in _client_kwargs:
                        # Vertex AI runs it, and a bare name's price is the
                        # Gemini API's.
                        priced_model = f"vertex_ai/{_model.removeprefix('google/')}"
                    logger.info(
                        "agent_eval_managed_unavailable_direct_provider",
                        provider=_provider,
                        model=_model,
                        eval_id=self._current_eval_id,
                    )
            agent.llm_client = client_class(
                provider=_provider,
                model=_model,
                max_tokens=self._model_params.get("max_tokens", _default.max_tokens),
                temperature=self._model_params.get("temperature", _default.temperature),
                reasoning_effort=self.reasoning_effort,
                **_client_kwargs,
            )
            # Preserve any response_format set externally before this point
            agent.llm_client.response_format = getattr(
                _default,
                "response_format",
                None,
            )

        self.ran_on_model = agent.llm_client.model
        if self._engine.v2 and _reads_without_end(self.ran_on_model):
            agent.MAX_ITERATIONS = min(agent.MAX_ITERATIONS, _ITS_STEPS)

        if (
            self._model
            and not self._is_turing
            and (llm_override or agent.llm_client.use_managed_gateway)
            and agent.llm_client.model != self._model
        ):
            # The configured model did not judge this: say so.
            self._note_gap("model_substituted")

        # Tell the wrapper client what the per-turn iteration budget is.
        # The client uses this to inject soft hints at 70% / 90% so the
        # agent consolidates before hitting the cap. Eval-only — Falcon
        # AI chat uses ``FalconLLMClient`` and never sees these hints.
        # A v2 run asks for the final answer itself, so its client gives none.
        hinted = cast("EvalLLMClient", agent.llm_client)
        if not v2:
            hinted.max_iterations = agent.MAX_ITERATIONS
        agent.llm_client.retry_budget = 1

        # Also tell the wrapper what output shape the agent must
        # produce, so the 90% hardstop hint mentions ONLY that shape
        # (no "Pass/Fail or score or choice" spam — the agent sees
        # exactly the format the eval template requested).
        if not v2:
            hinted.output_type = self._output_type
            hinted.output_choices = self._choices
            hinted.output_multi_choice = self._multi_choice

        # Enforce structured JSON output via json_schema so the Turing
        # model returns a parseable verdict directly.
        response_format = judge_response_format if v2 else response_format_schema
        agent.llm_client.response_format = response_format(
            self._output_type,
            self._choices,
            multi_choice=self._multi_choice,
        )

        # Build restricted tool list for eval
        from ai_tools.registry import registry as tool_registry

        eval_tools = []
        # Quick mode = no tools at all (single LLM pass).
        tools_allowed = mode != "quick"

        if tools_allowed and self.check_internet:
            web_search = tool_registry.get("web_search")
            if web_search:
                eval_tools.append(web_search)

        if tools_allowed:
            # knowledge_base_id = backward-compat single KB handle; the newer
            # knowledge_bases list lets the caller pass multiple KB ids.
            kb_ids = _coerce_kb_ids(self.knowledge_bases)
            if self.knowledge_base_id and self.knowledge_base_id not in kb_ids:
                kb_ids.append(self.knowledge_base_id)
            bound_kb_tool, effective_kb_ids = self._build_bound_kb_tool(kb_ids)
            if bound_kb_tool is not None:
                eval_tools.append(bound_kb_tool)
            self._effective_kb_ids = effective_kb_ids
            if set(kb_ids) - set(effective_kb_ids):
                self._note_gap("knowledge_base_not_attached")
        else:
            self._effective_kb_ids = []

        if tools_allowed and include_trace_explorer:
            trace_tool = (
                self._build_judge_trace_tool()
                if v2
                else tool_registry.get("explore_trace")
            )
            if trace_tool:
                eval_tools.append(trace_tool)

        # MCP connectors — `_coerce_connector_ids` reads canonical
        # `{internet, connectors[]}` or legacy `{uuid: true}` shape.
        # Connectors load only for a fully resolved caller scope: the same org,
        # active member, and accessible workspace carried by `tool_context`.
        connector_tools = len(eval_tools)
        connector_ids: list[str] = []
        connectors_loaded = False
        if tools_allowed and self.tools_config:
            connector_ids = _coerce_connector_ids(self.tools_config)
            scope_resolved = (
                tool_context.organization is not None
                and tool_context.user is not None
                and tool_context.workspace is not None
            )
            if connector_ids and scope_resolved:
                try:
                    from ee.falcon_ai.agent import _is_connector_write_tool
                    from ee.falcon_ai.mcp_tools import (
                        disambiguate_mcp_tool_names,
                        load_gateway_mcp_tools,
                        load_mcp_tools,
                    )

                    org = tool_context.organization
                    ws = tool_context.workspace
                    caller = tool_context.user
                    mcp_tools = disambiguate_mcp_tool_names(
                        [
                            *load_mcp_tools(
                                organization=org,
                                workspace=ws,
                                user=caller,
                            ),
                            *load_gateway_mcp_tools(
                                organization=org,
                                workspace=ws,
                                user=caller,
                                shared_run=True,
                            ),
                        ]
                    )
                    requested_ids = {str(cid) for cid in connector_ids}
                    offered_ids: set[str] = set()
                    for mcp_tool in mcp_tools:
                        connector = mcp_tool._connector
                        candidate_ids = {str(connector.id)}
                        catalog_app_id = getattr(connector, "catalog_app_id", "")
                        if catalog_app_id:
                            candidate_ids.add(str(catalog_app_id))
                        if (
                            candidate_ids & requested_ids
                            and not _is_connector_write_tool(mcp_tool)
                            and mcp_tool not in eval_tools
                        ):
                            eval_tools.append(mcp_tool)
                            offered_ids |= candidate_ids
                    connectors_loaded = requested_ids <= offered_ids
                    if requested_ids - offered_ids:
                        logger.warning(
                            "agent_eval_connectors_not_available",
                            connector_ids=sorted(requested_ids - offered_ids),
                        )
                except Exception as e:
                    logger.warning("Failed to load MCP connector tools for eval: %s", e)
            elif connector_ids:
                logger.warning(
                    "agent_eval_connector_tools_not_loaded",
                    eval_id=getattr(self, "_current_eval_id", None),
                    has_user_id=bool(self.user_id),
                    has_user=tool_context.user is not None,
                    has_organization=tool_context.organization is not None,
                    has_workspace=tool_context.workspace is not None,
                )

        has_connectors = len(eval_tools) > connector_tools
        if connector_ids and not connectors_loaded:
            self._note_gap("connectors_not_loaded")

        logger.info(
            "agent_eval_tools_configured",
            agent_mode=mode,
            max_iterations=agent.MAX_ITERATIONS,
            tools_allowed=tools_allowed,
            eval_tools=[getattr(t, "name", str(t)) for t in eval_tools],
            check_internet=self.check_internet,
            kb_ids=getattr(self, "_effective_kb_ids", []),
        )

        # Collect results without streaming
        collected_events = []

        async def collect_callback(event):
            collected_events.append(event)

        # Build OpenAI-compatible media content blocks from detected URLs.
        #
        # The evaluator always speaks one shape — OpenAI-compatible
        # content blocks (``image_url``, ``input_audio``, ``file``). Any
        # model-specific shaping lives in ``FalconLLMClient``. Keeping
        # the evaluator shape-agnostic is the only way to avoid layering
        # downstream knowledge into every caller.
        #
        # Media is always downloaded and base64-inlined (remote URL
        # fetchers are unreliable against private S3/Vapi buckets).
        file_images = (
            []
            if self.read_inputs_as_text
            else _build_openai_media_blocks(
                image_urls,
                url_media_types,
                url_to_key,
                strict_audio=True,
                kept_media=kept_media,
                organization_id=self.organization_id,
                names=getattr(self, "_file_names", None),
            )
        )
        # Kept separate from file_images so GT lands before the case prompt.
        gt_blocks = getattr(self, "_ground_truth_blocks", None) or []

        # Decide once what the first user message holds, now that its parts
        # are final (the media builder may return fewer blocks than URLs).
        # Examples give way before the client's Layer 1 would cut the input;
        # an input over the cap on its own is refused before any model call.
        # The recovery below re-sends exactly this.
        toolkit = None
        fitted: FirstMessage | FirstMessageV2
        moved: list[str] = []
        window_tokens = 0
        if v2:
            from ee.falcon_ai.toolkit import judge_toolkit

            window_tokens = judge_window_tokens((llm_override or {}).get("model"))
            toolkit = judge_toolkit(tools=eval_tools)
            parts = self._prompt_parts or PromptParts(text=eval_prompt)
            hide_media = self._hide_media or MediaAsText()
            context_text = hide_media(eval_prompt[len(parts.text) :])
            self._read_as_text += (context_text, row_data or "")
            # A picture of an example is no evidence that this judge goes without.
            hide_in_examples = MediaAsText()
            fitted = fit_first_message_v2(
                parts,
                window_tokens=window_tokens,
                hold=hold_in(toolkit, self._loaded_inputs) if tools_allowed else None,
                # Everything _evaluate added after the filled-in criteria.
                context_text=context_text,
                examples=[hide_in_examples(example) for example in examples or ()],
                row_data=row_data,
                ground_truth_blocks=[
                    {**block, "text": hide_in_examples(block["text"])}
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                    else block
                    for block in gt_blocks
                ],
                media_blocks=file_images,
            )
            if self._gaps is not None:
                self._gaps.add_inputs(empty=parts.empty, missing=parts.missing)
            moved = fitted.moved
            if moved:
                self._note_gap("inputs_moved_to_handles", moved)
            if fitted.shortened:
                self._note_gap("inputs_shortened", fitted.shortened)
            if fitted.examples_dropped:
                self._note_gap("examples_dropped", fitted.examples_dropped)
        else:
            fitted = fit_first_message(
                prompt=eval_prompt,
                few_shot_text=few_shot_text,
                few_shot_count=few_shot_count,
                row_data=row_data,
                ground_truth_blocks=gt_blocks,
                media_blocks=file_images,
            )
        if fitted.refused:
            # Logged here with its code: the evaluation boundary re-raises a
            # configuration error before its GradingError handler would log.
            logger.warning(
                "agent_eval_input_too_large_not_sent",
                error_code="input_too_large_not_sent",
                eval_id=self._current_eval_id,
                prompt_chars=len(fitted.prompt),
                **(fitted.examples_dropped or {}),
            )
            raise InputTooLargeNotSent(
                max_chars=(
                    room_in_chars(window_tokens, file_images, handles=tools_allowed)
                    if v2
                    else PER_MESSAGE_CHARS_CAP
                ),
                prompt_chars=len(fitted.prompt),
                feedback_dropped=fitted.feedback_dropped,
                ground_truth_dropped=fitted.ground_truth_dropped,
            )
        eval_prompt = fitted.prompt
        gt_blocks = fitted.ground_truth_blocks
        self._examples_dropped = fitted.examples_dropped
        if fitted.examples_dropped:
            logger.info(
                "agent_eval_examples_dropped_to_fit",
                eval_id=self._current_eval_id,
                **fitted.examples_dropped,
            )

        # Build system prompt for evaluation
        summary_type = self.summary_config.get("type", "concise")
        summary_custom = self.summary_config.get("custom", "")
        if v2:
            # Nothing to read means no tools at all: then one call is enough.
            has_tools = bool(eval_tools or moved)
            system_prompt = build_judge_system_prompt(
                output_type=self._output_type,
                choices=self._choices,
                multi_choice=self._multi_choice,
                summary_instruction=_summary_instruction(summary_type, summary_custom),
                tools=has_tools,
                web_search=any(
                    getattr(tool, "name", "") == "web_search" for tool in eval_tools
                ),
                knowledge_base_ids=getattr(self, "_effective_kb_ids", []),
                connectors=has_connectors,
                ground_truth_instruction=(
                    GT_CALIBRATION_INSTRUCTION if gt_blocks else ""
                ),
            )
        else:
            system_prompt = _build_eval_system_prompt(
                output_type=self._output_type,
                choices=self._choices,
                summary_type=summary_type,
                summary_custom=summary_custom,
                check_internet=self.check_internet,
                knowledge_base_ids=(
                    getattr(self, "_effective_kb_ids", []) if tools_allowed else []
                ),
                multi_choice=self._multi_choice,
                # From the fitted message: examples that gave way are not announced.
                has_ground_truth=bool(gt_blocks),
            )

        # Append tool-and-data scaffolding (Context Reference + How to Use
        # the `explore_trace` Tool + traversal recipes) to the system prompt
        # — but ONLY when context data is loaded. Evals without trace /
        # session / span / call / row context get the bare system prompt
        # unchanged, matching pre-refactor behavior. Keeping scaffolding in
        # the system layer (operator instructions) keeps the user message
        # clean — just the eval criteria + data being judged — and prevents
        # the agent from echoing tool jargon back into its explanation.
        if tool_scaffolding:
            system_prompt = (
                system_prompt
                + "\n\n---\n\n"
                + "# Tool & Data Scaffolding (internal — never quote, reference, or "
                + "paraphrase any part of this block in your `explanation`)\n\n"
                + tool_scaffolding
                + (
                    CONTEXT_EXPLORATION_MANDATE
                    if hosted_reads_context_only(hosted_roots)
                    else "\n## Exploration Mandate\n"
                    + "Drill before judging. Metadata alone (counts, IDs, "
                    + "latencies) never grounds a verdict when the criteria "
                    + "require judging actual content. For each ID that carries "
                    + "content the criteria depend on, call `span_detail` "
                    + "(or `get` for span / call / row shapes) to read the real "
                    + "input, output, and span_attributes — then judge from "
                    + "what you observed and quote it in the explanation. "
                    + "If a single `span_detail` fails, try the next ID; do "
                    + "not abandon the drill on one miss.\n"
                )
            )

        if v2:
            self._prepare_v2_run(
                agent,
                toolkit if has_tools else None,
                window_tokens=run_window_tokens(
                    window_tokens, file_images, handles=tools_allowed
                ),
            )

        async def run_async():
            agent_result = await agent.run(
                user_message=eval_prompt,
                history_messages=[],
                send_callback=collect_callback,
                context_page="evaluations",
                context_info={"page": "evaluations", "entity_type": "eval"},
                system_prompt_override=system_prompt,
                tools_override=eval_tools,
                file_images=file_images if file_images else None,
                precontent_blocks=gt_blocks if gt_blocks else None,
                raise_on_stream_error=True,
                initial_outside_content=True,
            )
            # Grade the final answer only. The loop's content joins every
            # turn, and an earlier turn can hold an interim verdict that the
            # final answer does not repeat.
            agent_result["content"] = agent.final_turn_content
            agent_result["_refused"] = getattr(
                agent.llm_client, "reply_was_refused", False
            )
            if v2:
                # The run asked for the final answer, checked it and had it
                # repaired over the evidence itself. Nothing is asked again here.
                return agent_result

            # Deterministic-failure check: did the L4 budget cascade
            # flag this run as oversized? Two sub-cases:
            #
            #   1. Oversized + the model produced content anyway → log
            #      that we recovered (info, not error). Continue
            #      normally; force-finalize / retry are NOT needed.
            #
            #   2. Oversized + the model returned empty → this is
            #      deterministic ("too large"). Retrying or force-
            #      finalizing won't help. Surface a generic user-
            #      facing error and log a SPECIFIC structlog event
            #      so Sentry fingerprints it separately from
            #      transient flakes.
            oversized = getattr(
                agent.llm_client,
                "last_oversized_attempt",
                None,
            )
            content_str = str(agent_result.get("content", "") or "").strip()

            if oversized and content_str:
                logger.info(
                    "agent_evaluator_recovered_oversized_attempt",
                    **self._failure_context(
                        tokens=oversized.get("tokens"),
                        guard=oversized.get("guard"),
                        msg_count=oversized.get("msg_count"),
                    ),
                )
                return agent_result

            if oversized and not content_str:
                raise GradingError("input_too_large")

            # A single tools-disabled structured recovery shares the transport
            # retry budget. Never replay the agent or its tool side effects.
            tool_log = agent_result.get("tool_calls") or []
            if (
                self._extract_eval_json(content_str) is None
                and agent.llm_client.take_retry()
            ):
                agent_result["_initial_content_length"] = len(content_str)
                agent_result["_initial_finish_reason"] = agent_result.get(
                    "finish_reason"
                )
                # Build investigation summary from the tool-call log.
                #
                # Per-call preview: head+tail to preserve information at
                # BOTH ends of long tool results (head-only would lose
                # stack traces / final-line verdicts emitted by sub-
                # agents). 1000 head + 500 tail = ~1500 chars per call.
                #
                # Budget math (worst case = 25 calls, all maxed out):
                #     25 * ~1500 chars = ~37_500 chars = ~9_400 tokens
                # Plus system + user anchor + final ask, total clean-
                # messages payload stays well under the 80K soft budget
                # so the force-finalize call itself never triggers
                # compaction (defense pipeline still runs as defense
                # in depth).
                _RESULT_HEAD = 1000
                _RESULT_TAIL = 500
                summary_lines = ["Investigation summary:"]
                for i, tc in enumerate(tool_log[:25], start=1):
                    tn = tc.get("tool_name", "?")
                    params = tc.get("params") or {}
                    try:
                        params_str = json.dumps(params, default=str)[:200]
                    except Exception:
                        params_str = str(params)[:200]
                    _raw = tc.get("result_summary") or tc.get("result_full") or ""
                    if len(_raw) <= (_RESULT_HEAD + _RESULT_TAIL):
                        result_preview = _raw
                    else:
                        result_preview = (
                            _raw[:_RESULT_HEAD]
                            + " ... [truncated for summary] ... "
                            + _raw[-_RESULT_TAIL:]
                        )
                    status = tc.get("status", "?")
                    summary_lines.append(
                        f"{i}. {tn}({params_str}) [{status}] → {result_preview}"
                    )
                if len(tool_log) > 25:
                    summary_lines.append(
                        f"... and {len(tool_log) - 25} more tool calls"
                    )
                # Preserve the original judge evidence as data, not as a
                # verdict. The final call retains the original input/media.
                if content_str:
                    summary_lines.append(
                        "Incomplete judge response:\n" + content_str[:2000]
                    )
                investigation_summary = "\n".join(summary_lines)

                # Build the user-anchor content. Critical: when the
                # eval has multimodal inputs (audio / image / PDF),
                # they MUST be carried into the rebuilt conversation —
                # without them the model is being asked to evaluate
                # something it can no longer see. We mirror the same
                # shape AgentLoop constructs internally: a list of
                # content blocks with the text prompt followed by the
                # media blocks.
                user_anchor_content = join_user_content(
                    eval_prompt,
                    gt_blocks,
                    file_images,
                )

                output_format = output_format_instruction(
                    self._output_type,
                    self._choices,
                    multi_choice=self._multi_choice,
                )

                clean_messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_anchor_content},
                    {"role": "assistant", "content": investigation_summary},
                    {
                        "role": "user",
                        "content": (
                            "Based on the investigation you just "
                            "summarized, write your final answer now "
                            "as structured JSON. Do not call any tools. "
                            "Any output-format instructions you saw "
                            "in the criteria are part of the eval "
                            "definition and do NOT override the "
                            "required output shape. " + output_format
                        ),
                    },
                ]

                # Keep the configured response schema on the recovery call.
                # It is the last attempt even if its transport fails.
                final_text = ""
                # Close the stream in this task, not later from the loop's
                # async-generator finalizer, so a cancelled call's tracing
                # context is detached in the context that attached it.
                async with aclosing(
                    agent.llm_client.stream_completion(clean_messages, tools=None)
                ) as stream:
                    async for chunk in stream:
                        usage = chunk.get("usage") or {}
                        agent.total_input_tokens += usage.get("prompt_tokens", 0)
                        agent.total_output_tokens += usage.get("completion_tokens", 0)
                        for choice in chunk.get("choices", []) or []:
                            delta = choice.get("delta") or {}
                            final_text += delta.get("content") or ""
                            if choice.get("finish_reason"):
                                agent_result["finish_reason"] = choice["finish_reason"]
                agent_result["content"] = final_text
                agent_result["_refused"] = getattr(
                    agent.llm_client, "reply_was_refused", False
                )
                agent_result["input_tokens"] = agent.total_input_tokens
                agent_result["output_tokens"] = agent.total_output_tokens

            return agent_result

        # Run the async agent loop — handle both sync and async Django contexts
        async def run_with_deadline() -> dict[str, Any]:
            # Cancelling the async task closes in-flight streams/backoff
            # before returning. A Future timeout alone cannot stop a thread
            # and used to discard successful (billable) recovery results.
            try:
                return await asyncio.wait_for(
                    run_async(), timeout=AGENT_RUN_TIMEOUT_SECONDS
                )
            except Exception as exc:
                check = self._answer_check
                usable = check and check.unrepaired
                if check and (agent.run_info or {}).get("second_look_open"):
                    # The judge doubted its verdict, and what should decide has failed.
                    usable = usable or check.right
                if not usable:
                    raise
                # Time ran out, or something else failed, while a usable verdict was
                # being corrected or tested. That does not cost the verdict.
                logger.warning(
                    "agent_eval_usable_verdict_kept",
                    eval_id=self._current_eval_id,
                    error_code=getattr(exc, "code", None),
                    error_type=type(exc).__name__,
                )
                return {
                    "content": usable,
                    "tool_calls": agent.partial_tool_calls,
                    "mode": agent.mode,
                    "input_tokens": agent.total_input_tokens,
                    "output_tokens": agent.total_output_tokens,
                    "finish_reason": None,
                }

        from ee.falcon_ai.llm_client import (
            RETRYABLE_MANAGED_CODES,
            RETRYABLE_STATUS_CODES,
            EmptyStreamError,
        )
        from ee.licensing.activation_client import (
            ManagedServiceError,
            parse_retry_after,
        )

        try:
            result = _run_async_bridge(run_with_deadline)
        except GradingError:
            raise
        except EmptyStreamError as exc:
            raise GradingError("empty_output") from exc
        except ManagedServiceError as exc:
            # A rate limit is not an outage: say so, and when it lifts.
            if exc.code == "RATE_LIMITED":
                raise NoResultGradingError(
                    "rate_limited",
                    managed_error_code=exc.code,
                    retry_after_seconds=exc.retry_after,
                ) from exc
            code = (
                "upstream_unavailable"
                if exc.code in RETRYABLE_MANAGED_CODES
                else "upstream_rejected"
            )
            # The managed gateway's own licence/credential answers carry no
            # provider reason; they keep the neutral message.
            raise GradingError(code, managed_error_code=exc.code) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                raise NoResultGradingError(
                    "rate_limited",
                    retry_after_seconds=parse_retry_after(
                        exc.response.headers.get("Retry-After")
                    ),
                ) from exc
            code = (
                "upstream_unavailable"
                if exc.response.status_code in RETRYABLE_STATUS_CODES
                else "upstream_rejected"
            )
            if code == "upstream_rejected":
                # A provider 4xx: show the provider's reason, not "retry".
                refused = _provider_refusal_error(exc)
                if refused is not None:
                    raise refused from exc
            raise GradingError(code) from exc
        except ProviderRequestRefusalError as exc:
            # Already sanitized where it was raised; keep its reason.
            raise ProviderRefusedGradingError(
                str(exc), status_code=exc.status_code
            ) from exc
        except Exception as exc:
            told = _aws_error(exc)
            if told is not None:
                raise told from exc
            raise GradingError("upstream_error") from exc
        finally:
            self._run_info = getattr(agent, "run_info", None)
            if v2:
                self._tool_log = list(getattr(agent, "partial_tool_calls", None) or [])
            # Include usage from the investigation and the finalization call,
            # even when the run fails. Gateway cost accumulates on the client.
            self.token_usage.update(
                prompt_tokens=agent.total_input_tokens,
                completion_tokens=agent.total_output_tokens,
                total_tokens=agent.total_input_tokens + agent.total_output_tokens,
            )
            from agentic_eval.core_evals.run_prompt.model_pricing import (
                platform_model_cost,
            )

            # Priced by the model that served; its name is not logged.
            self.cost["total_cost"] = platform_model_cost(
                getattr(agent, "model_used", "") or self._model or "",
                getattr(agent.llm_client, "_gateway_cost", 0) or 0,
            )

        logger.info(
            "agent_eval_agent_loop_complete",
            content_preview=str(result.get("content", ""))[:500],
            content_length=len(str(result.get("content", ""))),
            # Always log the configured alias (self._model) — never the
            # gateway-resolved underlying name that AgentLoop captures
            # from the response chunk. Keeps provider/vendor identifiers
            # out of structlog regardless of eval path.
            model_used=self._model,
            mode=result.get("mode", ""),
            input_tokens=result.get("input_tokens", 0),
            output_tokens=result.get("output_tokens", 0),
            tool_calls_count=len(result.get("tool_calls", [])),
            tools_used=list(
                {
                    tc.get("tool_name", "")
                    for tc in result.get("tool_calls", [])
                    if tc.get("tool_name")
                }
            ),
        )

        # Update token usage from agent
        self.token_usage["prompt_tokens"] = result.get("input_tokens", 0)
        self.token_usage["completion_tokens"] = result.get("output_tokens", 0)
        self.token_usage["total_tokens"] = (
            self.token_usage["prompt_tokens"] + self.token_usage["completion_tokens"]
        )

        # Calculate cost — prefer gateway cost, fallback to token calculation
        try:
            from agentic_eval.core_evals.fi_utils.token_count_helper import (
                calculate_total_cost,
            )

            # Cost lookup keyed on the configured alias only — never on
            # a gateway-resolved underlying name.
            _calculated = calculate_total_cost(
                priced_model, self.token_usage, platform=True, **own_rates
            )

            # Gateway cost (accumulated across iterations, already factored by
            # service), at the price set when the run ended.
            _gateway_cost = self.cost["total_cost"]
            if _gateway_cost > 0:
                self.cost.update(
                    {
                        "total_cost": _gateway_cost,
                        "prompt_cost": _calculated.get("prompt_cost", 0),
                        "completion_cost": _calculated.get("completion_cost", 0),
                        "pricing_source": "gateway",
                    }
                )
            else:
                # Fallback: calculate from tokens + available_models pricing
                self.cost.update(_calculated)
        except Exception as e:
            logger.warning(
                "agent_eval_cost_calculation_failed", model=self._model, error=str(e)
            )

        # Extract tool call info
        tool_calls = result.get("tool_calls", [])
        result["_collected_events"] = collected_events
        result["_tool_calls_count"] = len(tool_calls)
        result["_iterations"] = sum(
            1 for e in collected_events if e.get("type") == "iteration_start"
        )

        return result

    def _prepare_v2_run(self, agent, toolkit, *, window_tokens: int) -> None:
        """Tell the loop which engine runs this judge and by which limits."""
        from ee.evals.llm.agent_evaluator.answer_check import (
            JudgeAnswerCheck,
            quotes_from,
        )
        from ee.evals.llm.agent_evaluator.engine_record import only_listed
        from ee.evals.llm.agent_evaluator.prompts_v2 import judge_notes

        if toolkit is not None and self._spans_behind_the_tool():
            agent.only_listed = only_listed
        read = self._read_as_text
        self._quoted = quotes_from(lambda: [*read, *agent.llm_client.results_read])
        agent.engine_choice = self._engine
        agent.run_kind = "judge"
        agent.toolkit = toolkit
        self._answer_check = agent.answer_check = JudgeAnswerCheck(
            self._read_verdict,
            output_type=self._output_type,
            choices=self._choices,
            multi_choice=self._multi_choice,
            quoted=self._quoted,
        )
        agent.note_texts = judge_notes(
            self._output_type, self._choices, self._multi_choice
        )
        agent.window_tokens = window_tokens
        if "max_tokens" in self._model_params:
            # Its author may allow a reply half of the window. Held back in full, that
            # would leave no room for evidence next to a long question.
            agent.output_reserve = min(agent.llm_client.max_tokens, window_tokens // 4)
        agent.result_view_chars = JUDGE_RESULT_VIEW_CHARS
        agent.max_input_tokens = JUDGE_MAX_INPUT_TOKENS
        agent.deadline_at = time.monotonic() + AGENT_RUN_TIMEOUT_SECONDS

    def _build_judge_trace_tool(self):
        """The explorer of a v2 judge: whole values, of what this run judges.

        A run without a user (every eval task) has no access of its own to stored
        spans. Its runner names the evaluated project, and the tool reads that one,
        if it is one of the organization this run was made for.
        """
        from ai_tools.tools.web.trace_explorer import (
            JudgeTraceExplorerTool,
            current_judged_project,
        )

        project = current_judged_project()
        if project is not None and str(project.organization.id) != str(
            self.organization_id
        ):
            project = None
        return JudgeTraceExplorerTool(
            eval_id=self._current_eval_id,
            project=project,
            hide_media=self._hide_media,
        )

    @staticmethod
    def build_kb_binding(caller, kb_ids: list[str]) -> dict | None:
        """Create a trusted KB binding at selection/enqueue time for ``caller``."""
        from ai_tools.tools.web.kb_search import kb_visible_to_context
        from tfc.utils.base_viewset import workspace_read_allowed

        if caller is None:
            return None
        user = getattr(caller, "user", None)
        org = getattr(caller, "organization", None)
        workspace = getattr(caller, "workspace", None)
        if user is None or org is None:
            return None
        if getattr(user, "is_authenticated", False) is not True:
            return None
        can_access_org = getattr(user, "can_access_organization", None)
        if not callable(can_access_org) or not can_access_org(org):
            return None
        if workspace is not None:
            can_access_ws = getattr(user, "can_access_workspace", None)
            if not callable(can_access_ws) or not can_access_ws(workspace):
                return None
        if not workspace_read_allowed(caller, org):
            return None
        approved = [
            str(kb_id)
            for kb_id in _coerce_kb_ids(kb_ids)
            if kb_visible_to_context(str(kb_id), caller)
        ]
        if not approved:
            return None
        return {
            "actor_id": str(user.id),
            "organization_id": str(org.id),
            "workspace_id": str(workspace.id) if workspace is not None else None,
            "approved_kb_ids": approved,
        }

    def _resolve_bound_kb_context(self, binding: dict):
        """Re-validate a trusted KB binding against live actor, org, and workspace."""
        from accounts.models import User
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from ai_tools.base import ToolContext
        from tfc.utils.base_viewset import workspace_read_allowed

        actor_id = binding.get("actor_id")
        org_id = binding.get("organization_id")
        ws_id = binding.get("workspace_id")
        if not actor_id or not org_id:
            return None
        if self.organization_id and str(self.organization_id) != str(org_id):
            return None
        try:
            org = Organization.objects.get(id=org_id)
        except (Organization.DoesNotExist, ValueError, TypeError):
            return None
        actor = User.objects.filter(id=actor_id, is_active=True).first()
        if actor is None or not actor.can_access_organization(org):
            return None
        workspace = None
        if ws_id is not None:
            workspace = Workspace.no_workspace_objects.filter(
                id=ws_id, organization=org, is_active=True
            ).first()
            if workspace is None or not actor.can_access_workspace(workspace):
                return None
        ctx = ToolContext(user=actor, organization=org, workspace=workspace)
        if not workspace_read_allowed(ctx, org):
            return None
        return ctx

    def _build_bound_kb_tool(self, requested_kb_ids: list[str]):
        """Build a restricted KB tool bound to re-validated approved KB IDs."""
        from ai_tools.base import BaseTool, ToolResult
        from ai_tools.registry import registry as tool_registry
        from ai_tools.tools.web.kb_search import KBSearchInput, kb_visible_to_context

        if not requested_kb_ids or not isinstance(self.kb_binding, dict):
            return None, []
        approved_raw = self.kb_binding.get("approved_kb_ids") or []
        approved_set = {str(kid) for kid in approved_raw if kid}
        effective_ids = [kid for kid in requested_kb_ids if kid in approved_set]
        if not effective_ids:
            return None, []
        bound_ctx = self._resolve_bound_kb_context(self.kb_binding)
        if bound_ctx is None:
            return None, []
        visible_ids = [
            kid for kid in effective_ids if kb_visible_to_context(kid, bound_ctx)
        ]
        if not visible_ids:
            return None, []
        base_kb_tool = tool_registry.get("search_knowledge_base")
        if base_kb_tool is None:
            return None, []
        delegate_kb_tool: BaseTool = base_kb_tool
        allowed_ids = frozenset(visible_ids)
        evaluator_ref = self
        binding_snapshot = dict(self.kb_binding)

        class _BoundKBSearchTool(BaseTool):
            name = "search_knowledge_base"
            description = getattr(
                delegate_kb_tool, "description", "Search an authorized knowledge base."
            )
            category = getattr(delegate_kb_tool, "category", "web")
            input_model = KBSearchInput

            def execute(self, params, context) -> ToolResult:
                kb_id = str(getattr(params, "kb_id", ""))
                if kb_id not in allowed_ids:
                    return ToolResult.permission_denied(
                        f"Knowledge base '{kb_id}' is not authorized for this evaluation."
                    )
                live_ctx = evaluator_ref._resolve_bound_kb_context(binding_snapshot)
                if live_ctx is None or not kb_visible_to_context(kb_id, live_ctx):
                    return ToolResult.permission_denied(
                        f"Knowledge base '{kb_id}' is not accessible."
                    )
                return delegate_kb_tool.execute(params, live_ctx)

        return _BoundKBSearchTool(), visible_ids

    def _build_tool_context(self):
        """Build a fail-closed ToolContext from stored org/workspace/user IDs."""
        from accounts.models import User
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from ai_tools.base import ToolContext

        if not self.organization_id:
            return ToolContext.unauthenticated()

        try:
            org = Organization.objects.get(id=self.organization_id)
        except (Organization.DoesNotExist, ValueError, TypeError):
            return ToolContext.unauthenticated()

        user = None
        if self.user_id:
            candidate = User.objects.filter(id=self.user_id, is_active=True).first()
            if candidate is None or not candidate.can_access_organization(org):
                return ToolContext.unauthenticated()
            user = candidate

        workspace = None
        if self.workspace_id:
            if user is None:
                return ToolContext.unauthenticated()
            workspace = Workspace.no_workspace_objects.filter(
                id=self.workspace_id, organization=org, is_active=True
            ).first()
            if workspace is None or not user.can_access_workspace(workspace):
                return ToolContext.unauthenticated()

        return ToolContext(user=user, organization=org, workspace=workspace)

    def _build_result(self, agent_result: dict, runtime_ms: int) -> EvalResult:
        """Parse the agent's response into a structured EvalResult."""
        content = agent_result.get("content", "")

        # Try to extract JSON from the agent's response
        parsed = self._read_verdict(content)

        if not parsed:
            why = _why_no_result(
                "refusal"
                if agent_result.get("_refused") is True
                else agent_result.get("finish_reason")
            )
            raise (NoResultGradingError if why else GradingError)(
                why or ("invalid_output" if content else "empty_output"),
                content_length=len(content or ""),
                finish_reason=agent_result.get("finish_reason"),
                initial_content_length=agent_result.get("_initial_content_length"),
                initial_finish_reason=agent_result.get("_initial_finish_reason"),
            )

        result_value = parsed["result"]
        explanation = parsed.get("explanation", "")
        if self._engine.v2 and not isinstance(explanation, str):
            # An object, or a list of reasons, is as good as a text.
            from ee.evals.llm.agent_evaluator.inputs_v2 import input_text

            explanation = "" if explanation is None else input_text(explanation)

        try:
            refuse_unusable_verdict(
                result_value,
                output_type=self._output_type,
                choices=self._choices,
                multi_choice=self._multi_choice,
            )
        except UnusableVerdictError:
            if self._output_type == "choices" and result_value == []:
                raise NoResultGradingError("no_label_fits") from None
            raise GradingError("invalid_output") from None
        if self._output_type in ("score", "numeric"):
            result_value = clamp_unit_score(result_value)

        # Build metadata
        tool_calls = agent_result.get("tool_calls", [])
        _metadata = {
            "usage": self.token_usage,
            "cost": self.cost,
            "response_time": runtime_ms,
            "explanation": explanation,
            "agent_metadata": {
                "model_used": self._model,
                "mode": agent_result.get("mode", ""),
                "iterations": agent_result.get("_iterations", 0),
                "tool_calls_count": agent_result.get("_tool_calls_count", 0),
                "tools_used": list(
                    {
                        tc.get("tool_name", "")
                        for tc in tool_calls
                        if tc.get("tool_name")
                    }
                ),
            },
        }
        if self._engine.v2:
            from ee.evals.llm.agent_evaluator.answer_check import read_final_verdict

            if score_outside_range(parsed["result"], self._output_type):
                self._note_gap("score_clamped")
            if read_final_verdict(content, self._quoted) is None:
                self._note_gap("verdict_not_repaired")
            _metadata["agent_metadata"].update(self._engine_record())
        # Present only when examples gave way to fit the first message,
        # so a verdict reached without them is visible.
        if getattr(self, "_examples_dropped", None):
            _metadata["examples_dropped"] = self._examples_dropped
        # Requested data-injection contexts that never arrived (names only).
        _context_warnings = getattr(self, "_context_warnings", None)
        if _context_warnings:
            _metadata["context_warnings"] = list(_context_warnings)
        metadata = json.dumps(_metadata)

        # Determine failure based on output type
        if self._output_type == "choices" and self._choices:
            failure = compute_choices_failure(
                result_value,
                self._choices,
                self._choice_scores,
                self._pass_threshold,
                multi_choice=self._multi_choice,
            )
        elif self._output_type in ("Pass/Fail", "choices"):
            failure = str(result_value).lower() in ("fail", "failed", "false", "0")
        elif self._output_type in ("score", "numeric"):
            try:
                score = float(result_value)
                failure = score < self._pass_threshold
            except (ValueError, TypeError):
                failure = True
        elif self._output_type == "reason":
            failure = False
        else:
            raise GradingError("invalid_output")

        # reverse_output flips the final failure bit. Used by evals where the
        # LLM is instructed to return "Pass" when the undesirable condition
        # IS detected (e.g. "return Pass if hallucination found").
        if self._reverse_output:
            failure = not failure

        eval_result: EvalResult = {
            "name": self.name,
            "display_name": self.display_name,
            "data": {"result": result_value},
            "failure": failure,
            "metadata": metadata,
            "reason": explanation,
            "runtime": runtime_ms,
            "model": self._model,
            "metrics": [
                {
                    "id": "agent_eval_score",
                    "value": result_value,
                },
            ],
            "datapoint_field_annotations": None,
        }

        logger.info(
            "agent_eval_complete",
            result=result_value,
            failure=failure,
            runtime_ms=runtime_ms,
            model=self._model,
            output_type=self._output_type,
            reverse_output=self._reverse_output,
            iterations=agent_result.get("_iterations", 0),
            tool_calls_count=agent_result.get("_tool_calls_count", 0),
            prompt_tokens=self.token_usage.get("prompt_tokens"),
            completion_tokens=self.token_usage.get("completion_tokens"),
            explanation_preview=explanation[:200] if explanation else "",
        )

        return eval_result

    def _read_verdict(self, content: str) -> dict | None:
        """The verdict in a judge's reply. The check during a v2 run and the stored
        result both read it here, so that they cannot disagree."""
        if self._engine.v2:
            from ee.evals.llm.agent_evaluator.answer_check import (
                read_final_verdict,
                read_verdict_in_other_form,
            )

            return read_final_verdict(
                content, self._quoted
            ) or read_verdict_in_other_form(content, self._quoted)
        return self._extract_eval_json(content)

    def _extract_eval_json(self, content: str) -> dict | None:
        """Extract the evaluation JSON from the agent's response."""
        from agentic_eval.core.utils.json_utils import extract_dict_from_string

        if not isinstance(content, str) or not content.strip():
            return None

        try:
            parsed = extract_dict_from_string(content)
            if "result" in parsed:
                return parsed
        except (ValueError, KeyError):
            pass

        import re

        # Try to find JSON block in markdown
        json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.DOTALL)
        if json_match:
            try:
                candidate = json.loads(json_match.group(1))
                if isinstance(candidate, dict) and "result" in candidate:
                    return candidate
            except json.JSONDecodeError:
                pass

        # Try to find raw JSON with "result" key (allows nested braces)
        for m in re.finditer(r"\{[^{}]*\"result\"[^{}]*\}", content):
            try:
                candidate = json.loads(m.group(0))
                if isinstance(candidate, dict) and "result" in candidate:
                    return candidate
            except json.JSONDecodeError:
                continue

        # Last resort: scan backwards for the last JSON object (most likely the eval result)
        last_json = None
        for m in re.finditer(r"\{[^{}]+\}", content):
            try:
                candidate = json.loads(m.group(0))
                if isinstance(candidate, dict):
                    last_json = candidate
            except json.JSONDecodeError:
                continue
        if last_json and "result" in last_json:
            return last_json

        return None


_T = TypeVar("_T")


def _run_async_bridge(
    coro_factory: Callable[[], Coroutine[Any, Any, _T]],
) -> _T:
    """Run an async callable from sync code on a dedicated bridge thread.

    Always isolates execution via ``asgiref.sync.async_to_sync`` on a
    non-daemon worker thread with a copied ``contextvars`` context and
    ``close_old_connections()`` cleanup. Running on a dedicated thread ensures
    callers invoked from an outer event loop, including ``sync_to_async(...,
    thread_sensitive=False)`` worker threads, never schedule onto the outer
    loop or share its cancellation and DB-connection lifecycle.
    """
    from asgiref.sync import async_to_sync
    from django.db import close_old_connections

    outcome: list[_T] = []
    error: list[BaseException] = []
    ctx = contextvars.copy_context()

    def _worker() -> None:
        close_old_connections()
        try:
            outcome.append(async_to_sync(coro_factory)())
        except BaseException as exc:  # noqa: BLE001
            error.append(exc)
        finally:
            close_old_connections()

    thread = threading.Thread(
        target=ctx.run,
        args=(_worker,),
        name="agent-eval-async-bridge",
        daemon=False,
    )
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return outcome[0]


class _EvalConversation:
    """Minimal conversation-like object for agent eval (no DB persistence).
    Mimics falcon_ai.models.Conversation attributes accessed by AgentLoop.
    """

    def __init__(self):
        self.id = uuid.uuid4()
        self.title = "Eval"
        self.context_page = "evaluations"
        self.mode = "evaluations"
        self.active_skill = None
        self.created_at = None
        # AgentLoop reads conversation.context_summary when building context.
        # For eval runs there is no long-lived conversation history to summarize.
        self.context_summary = None

    def save(self, *args, **kwargs):
        # Stub: AgentLoop may try to persist title updates; no-op for evals.
        pass
