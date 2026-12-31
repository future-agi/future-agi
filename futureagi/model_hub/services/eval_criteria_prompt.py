"""Keep an evaluator's judge prompt in step with its criteria.

The criteria text is stored twice: in ``criteria``, which the editor shows, and
in the prompt fields of the config, which the judge runs. A save that changes
only ``criteria`` must change both.
"""

import re
from typing import Any

from model_hub.utils.jinja_variables import extract_jinja_variables

# The evaluators that read their prompt from ``config["rule_prompt"]``. The
# others run ``criteria`` itself unless their config already carries a prompt.
_RULE_PROMPT_EVALUATORS = frozenset({"AgentEvaluator", "CustomPromptEvaluator"})
# Config keys that can hold a second copy of the prompt.
_PROMPT_COPY_KEYS = ("system_prompt", "instructions", "criteria")
# Variables the runner fills from the evaluated item itself: they switch on its
# context instead of asking for an input.
_CONTEXT_ROOT_FLAGS = {
    "row": "full_row",
    "span": "span_context",
    "trace": "trace_context",
    "session": "session_context",
    "call": "call_context",
}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _variables(texts: list[str], template_format: str | None) -> set[str]:
    if template_format == "jinja":
        return {name for text in texts for name in extract_jinja_variables(text)}
    return {
        name.strip()
        for text in texts
        for name in re.findall(r"\{\{\s*([^{}]+?)\s*\}\}", text)
    }


def _sync_variables(config: dict[str, Any]) -> None:
    """Set the inputs and context the prompt asks for, as a template update does."""
    messages = [m for m in config.get("messages") or [] if isinstance(m, dict)]
    texts = [_text(config["rule_prompt"]), *(_text(m.get("content")) for m in messages)]
    if not any(m.get("role") == "system" for m in messages):
        # A system message replaces ``system_prompt`` when the judge runs.
        texts.append(_text(config.get("system_prompt")))

    required_keys = set()
    context_flags = {}
    for name in _variables(texts, config.get("template_format")):
        flag = _CONTEXT_ROOT_FLAGS.get(name.split(".", 1)[0].strip())
        if flag:
            context_flags[flag] = True
        else:
            required_keys.add(name)

    config["required_keys"] = sorted(required_keys)
    if context_flags:
        data_injection = {**(config.get("data_injection") or {}), **context_flags}
        data_injection.pop("variables_only", None)
        data_injection.pop("variablesOnly", None)
        config["data_injection"] = data_injection


def sync_prompt_from_criteria(
    config: dict[str, Any], prompt: str, *, previous_criteria: str | None
) -> None:
    """Make ``prompt`` the prompt the judge runs, in place.

    Every copy of the previous prompt is replaced: ``rule_prompt``, the config's
    other prompt keys, and the chat messages that mirror it. Messages with their
    own text are the author's and stay. Evaluators without a judge prompt (code,
    functions, remote scorers, decision trees) are left alone.
    """
    if config.get("eval_type_id") == "CustomCodeEval" or (
        config.get("eval_type_id") not in _RULE_PROMPT_EVALUATORS
        and "rule_prompt" not in config
    ):
        return
    if not _text(prompt) or _text(prompt) == _text(config.get("rule_prompt")):
        return

    previous = {_text(config.get("rule_prompt")), _text(previous_criteria)} - {""}
    config["rule_prompt"] = prompt
    for key in _PROMPT_COPY_KEYS:
        if _text(config.get(key)) in previous:
            config[key] = prompt
    if isinstance(config.get("messages"), list):
        config["messages"] = [
            {**message, "content": prompt}
            if isinstance(message, dict) and _text(message.get("content")) in previous
            else message
            for message in config["messages"]
        ]
    _sync_variables(config)
