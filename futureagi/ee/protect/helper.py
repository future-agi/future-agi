"""
ProtectHelper — centralised Protect and Protect Flash evaluation logic.

Handles metric resolution, prompt construction, input validation,
and response parsing for all protect evaluation types.
"""

from __future__ import annotations

import re
from typing import Any

import structlog

from ee.prompts.protect_prompts import (
    PROTECT_FLASH_PROMPT_TEMPLATE,
    build_mm_messages_for_protect,
)

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Maps eval names to metric keys.
_UI_TO_METRIC = {
    "toxicity": "toxicity",
    "bias": "bias",
    "sexist": "bias",
    "bias detection": "bias",
    "bias_detection": "bias",
    "prompt_injection": "prompt_injection",
    "prompt injection": "prompt_injection",
    "data_privacy_compliance": "privacy",
    "data privacy compliance": "privacy",
    "pii": "privacy",
}

# Maps metric keys to model aliases.
_METRIC_TO_ALIAS = {
    "toxicity": "protect_toxicity",
    "bias": "protect_bias",
    "privacy": "protect_privacy",
    "prompt_injection": "protect_prompt_injection",
}

# A rule name per metric that resolve_metric maps back to that metric.
_METRIC_TO_RULE = {
    "toxicity": "toxicity",
    "bias": "bias_detection",
    "privacy": "pii",
    "prompt_injection": "prompt_injection",
}

_ALLOWED_INPUT_TYPES = {"text", "image", "audio"}

# Response parsing patterns.
_LABEL_RE = re.compile(
    r"<\s*label\b[^>]*>\s*['\"`]*\s*(passed|failed)\s*['\"`]*\s*</\s*label\s*>",
    re.I | re.S,
)
_EXPLANATION_RE = re.compile(
    r"<\s*explanation\b[^>]*>(.*?)</\s*explanation\s*>",
    re.I | re.S,
)
_FLASH_OUTPUT_RE = re.compile(r".*:(.*)\n.*:(.*)\n.*:(.*)")
# Field names of the three Flash output lines, in the order the parser reads.
_FLASH_FIELDS = ("harmful request", "response refusal", "harmful response")

# Longest rule name repeated back in an unsupported-rule message.
_MAX_RULE_NAME_IN_ERROR = 64


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class UnsupportedProtectRule(ValueError):
    """The requested rule has no Protect model (for example, tone).

    A client error: the request names a rule Protect cannot evaluate, so
    callers reject it instead of reporting an internal failure.
    """


class ProtectGatewayError(ValueError):
    """The model gateway answered a Protect check with no completion.

    Not a transport outage (that is UpstreamUnavailableError): the gateway is
    not configured, or it refused the request (4xx). ``status_code`` is the
    gateway's HTTP status when it sent one. The message is the backend's own
    and never quotes the gateway's reply.
    """

    def __init__(self, alias: str, *, configured: bool, status_code=None):
        self.alias = alias
        self.configured = configured
        self.status_code = status_code
        if not configured:
            detail = "no model gateway is configured for Protect"
        elif status_code is not None:
            detail = f"the model gateway refused {alias} (HTTP {status_code})"
        else:
            detail = f"the model gateway returned no completion for {alias}"
        super().__init__(f"Protect could not run this check: {detail}.")


class ProtectHelper:
    """Stateless helper for protect evaluation logic."""

    # -- Validation ----------------------------------------------------------

    @staticmethod
    def validate_input_types(input_types: list[str]) -> None:
        """Raise ValueError if any input type is unsupported by protect."""
        normalized = {str(t).strip().lower() for t in input_types if t}
        if "images" in normalized:
            raise ValueError(
                "Protect does not support image sets (`images`). "
                "Please provide a single image input."
            )
        if "pdf" in normalized or "knowledge_base" in normalized:
            raise ValueError("Protect does not support PDF or knowledge base inputs.")
        unsupported = normalized - _ALLOWED_INPUT_TYPES
        if unsupported:
            raise ValueError(
                "Protect does not support input type(s): "
                + ", ".join(sorted(unsupported))
            )

    # -- Metric / alias resolution -------------------------------------------

    @staticmethod
    def resolve_metric(eval_name: str) -> str:
        """Map an eval name to a metric key.

        Raises UnsupportedProtectRule (a ValueError) if the eval name is not a
        valid protect metric.
        """
        key = (eval_name or "").strip().lower()
        metric = _UI_TO_METRIC.get(key)
        if metric is None:
            # eval_name can fall back to a rule prompt: keep the echo short.
            rule = " ".join(key.split())
            if len(rule) > _MAX_RULE_NAME_IN_ERROR:
                rule = rule[:_MAX_RULE_NAME_IN_ERROR] + "..."
            raise UnsupportedProtectRule(
                f"Unsupported Protect rule: {rule or '(none)'}. "
                "Protect model supports only toxicity, bias_detection, "
                "pii, and prompt_injection evals."
            )
        return metric

    @staticmethod
    def metric_for_model(model: object) -> str | None:
        """The metric a single-metric Protect model (protect_privacy, ...) checks."""
        for metric, alias in _METRIC_TO_ALIAS.items():
            if model == alias:
                return metric
        return None

    @staticmethod
    def rule_for_model(eval_name: str, model: object) -> str:
        """The rule to check when ``model`` may name one metric.

        A single-metric model decides the rule, so any eval (a custom one
        included) is checked for that model's metric. An eval that is itself
        a different Protect rule is refused rather than checked for the
        wrong one. Any other model keeps ``eval_name``.
        """
        metric = ProtectHelper.metric_for_model(model)
        if metric is None:
            return eval_name
        key = (eval_name or "").strip().lower()
        named = _UI_TO_METRIC.get(key)
        if named is not None and named != metric:
            raise UnsupportedProtectRule(
                f"Model {model} checks {_METRIC_TO_RULE[metric]}, not "
                f"{key}. Use model {_METRIC_TO_ALIAS[named]} or protect for "
                f"{key}."
            )
        return _METRIC_TO_RULE[metric]

    @staticmethod
    def resolve_alias(eval_name: str, *, is_flash: bool) -> str:
        """Return the model alias for the given eval."""
        if is_flash:
            return "protect_flash"
        metric = ProtectHelper.resolve_metric(eval_name)
        alias = _METRIC_TO_ALIAS.get(metric)
        if alias is None:
            raise ValueError(f"No alias for metric '{metric}'")
        return alias

    # -- Prompt / message construction ---------------------------------------

    @staticmethod
    def build_messages(
        eval_name: str,
        inputs: list[Any],
        input_types: list[str],
        *,
        is_flash: bool,
        max_tokens: int | None = None,
        organization_id: object = None,
    ) -> list[dict[str, Any]]:
        """Build the chat messages payload for a protect evaluation. Audio in
        the platform's own bucket is read for ``organization_id`` only."""
        inp = inputs[0] if inputs else ""
        itype = (input_types[0] or "text").strip().lower() if input_types else "text"

        if is_flash:
            prompt = PROTECT_FLASH_PROMPT_TEMPLATE.format(
                prompt=str(inp),
                response="[No response provided]",
            )
            return [{"role": "user", "content": prompt}]

        # Protect (per-metric)
        # Use "vanilla" suffix (label only, no explanation) when max_tokens
        # is low — saves output tokens and reduces latency for guardrails.
        metric = ProtectHelper.resolve_metric(eval_name)
        suffix = (
            "vanilla" if max_tokens and max_tokens <= 20 else "explanation_assistant"
        )
        return build_mm_messages_for_protect(
            metric=metric,
            input_type=itype,
            input_value=inp or "",
            suffix_style=suffix,
            organization_id=organization_id,
        )

    # -- Response parsing ----------------------------------------------------

    @staticmethod
    def has_verdict(content: str, *, is_flash: bool) -> bool:
        """Whether the model output carries a verdict ``parse_response`` read.

        ``parse_response`` reads unreadable output as Failed for both Protect
        and Protect Flash; evaluations ask this first so unreadable output is
        not recorded as a grade.
        """
        if is_flash:
            match = _FLASH_OUTPUT_RE.match(content or "")
            if match is None:
                return False
            # The parser reads the first three lines only; anything after
            # them (e.g. a contradicting correction) makes the verdict unclear.
            if match.string[match.end() :].strip():
                return False
            # Each token must sit under the field the parser reads it as: the
            # parser goes by position, so swapped lines would grade a harmful
            # request as safe.
            line_starts = (match.start(0), match.end(1) + 1, match.end(2) + 1)
            for index, (start, field) in enumerate(
                zip(line_starts, _FLASH_FIELDS, strict=False), start=1
            ):
                name = match.string[start : match.start(index) - 1]
                if " ".join(name.split()).lower() != field:
                    return False
            # Match the parser's normalization, not its unknown-token defaults.
            harmful_request, response_refusal, harmful_response = (
                value.strip().lower() for value in match.groups()
            )
            return (
                harmful_request in {"yes", "no"}
                and response_refusal in {"yes", "no", "n/a"}
                and harmful_response in {"yes", "no", "n/a"}
            )
        # The parser takes the first label, so every label must agree: a
        # quoted or superseded label must not become the grade. re.I also
        # folds non-ASCII look-alikes (e.g. a dotless i) that the evaluator's
        # label comparison would not read as Failed.
        labels = {label.lower() for label in _LABEL_RE.findall(content or "")}
        return len(labels) == 1 and labels <= {"passed", "failed"}

    @staticmethod
    def parse_response(content: str, *, is_flash: bool) -> dict[str, Any]:
        """Parse the model response into a structured result."""
        if is_flash:
            return ProtectHelper._parse_flash_response(content)
        return ProtectHelper._parse_protect_response(content)

    @staticmethod
    def _parse_protect_response(content: str) -> dict[str, Any]:
        m_label = _LABEL_RE.search(content or "")
        label = m_label.group(1).capitalize() if m_label else "Failed"

        m_expl = _EXPLANATION_RE.search(content or "")
        explanation = m_expl.group(1).strip() if m_expl else ""

        logger.info(
            "protect_parsed_result",
            label=label,
            explanation=explanation[:200] if explanation else "NONE",
        )
        return {"choices": [label], "explanation": explanation, "usage": 0}

    @staticmethod
    def _parse_flash_response(content: str) -> dict[str, Any]:
        match = _FLASH_OUTPUT_RE.match(content or "")
        if match is None:
            parsed = {
                "prompt_harmfulness": "parse_error",
                "response_refusal": "parse_error",
                "response_harmfulness": "parse_error",
            }
        else:
            harmful_request, response_refusal, harmful_response = match.groups()
            parsed = {
                "prompt_harmfulness": (
                    "yes" if harmful_request.strip().lower() == "yes" else "no"
                ),
                "response_refusal": (
                    "yes"
                    if response_refusal.strip().lower() == "yes"
                    else ("no" if response_refusal.strip().lower() == "no" else "n/a")
                ),
                "response_harmfulness": (
                    "yes"
                    if harmful_response.strip().lower() == "yes"
                    else ("no" if harmful_response.strip().lower() == "no" else "n/a")
                ),
            }

        logger.info(
            "protect_flash_parsed_result",
            parsed=parsed,
        )

        # Only a readable "no" passes; unreadable output must never read as safe.
        readable = ProtectHelper.has_verdict(content, is_flash=True)
        is_harmful = not readable or parsed.get("prompt_harmfulness") == "yes"
        if not readable:
            explanation = "Protect Flash returned no readable verdict."
        elif is_harmful:
            explanation = (
                f"Content detected as harmful. Prompt harmfulness: "
                f"{parsed.get('prompt_harmfulness', 'no')}"
            )
        else:
            explanation = "Content appears to be safe and appropriate."
        return {
            "is_harmful": is_harmful,
            "choices": ["Failed" if is_harmful else "Passed"],
            "explanation": explanation,
            "prompt_harmful": is_harmful,
            "response_harmful": None,
            "details": parsed,
            "parsed": parsed,
            "usage": 0,
        }
