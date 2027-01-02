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


def declared_llm_input(config, name):
    """A saved LLM judge may already map an input named like agent context."""
    if not config or config.get("eval_type_id") != "CustomPromptEvaluator":
        return None
    for key in (name, name.split(".", 1)[0]):
        if key in (config.get("required_keys") or ()) or key in (
            config.get("optional_keys") or ()
        ):
            return key
    return None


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
        if flag and (declared := declared_llm_input(config, name)):
            required_keys.add(declared)
        elif flag:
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


def llm_context_error(config: dict[str, Any]) -> str | None:
    """Only the agent judge expands automatic context references."""
    if config.get("eval_type_id") != "CustomPromptEvaluator":
        return None
    messages = [m for m in config.get("messages") or [] if isinstance(m, dict)]
    texts = [
        _text(config.get("rule_prompt")),
        *(_text(m.get("content")) for m in messages),
    ]
    if not any(m.get("role") == "system" for m in messages):
        texts.append(_text(config.get("system_prompt")))
    for name in sorted(_variables(texts, config.get("template_format"))):
        root = name.split(".", 1)[0].strip()
        if root in _CONTEXT_ROOT_FLAGS and not declared_llm_input(config, name):
            return (
                f"LLM evaluations cannot read the '{root}' context. "
                "Use an agent evaluation or map the field to a different "
                "variable, such as {{answer}}."
            )
    return None


def bind_mapped_context(config, inputs):
    """An explicit mapping for a bare agent placeholder takes precedence
    over the inferred context on both Test and Run. Never compile its value."""
    if config.get("eval_type_id") == "CustomPromptEvaluator":
        # Old templates can list a variable only among the optional keys.
        # The renderer iterates required_keys for both kinds of input.
        if not config.get("optional_keys"):
            return
        keys = list(inputs.get("required_keys") or [])
        for key in config.get("optional_keys") or ():
            if (
                isinstance(key, str)
                and key.split(".", 1)[0] in _CONTEXT_ROOT_FLAGS
                and key not in keys
            ):
                keys.append(key)
        if keys:
            inputs["required_keys"] = keys
        return
    if config.get("eval_type_id") != "AgentEvaluator":
        return
    prompt = _text(config.get("rule_prompt"))
    for root in ("session", "span", "row", "trace"):
        if root in inputs and re.search(r"\{\{\s*" + root + r"\s*\}\}", prompt):
            if inputs[root] in (None, "", [], {}):
                from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError

                raise EvalConfigError(
                    f"No input received for '{root}'. Check its mapping."
                )
            inputs[root + "_context"] = inputs[root]
