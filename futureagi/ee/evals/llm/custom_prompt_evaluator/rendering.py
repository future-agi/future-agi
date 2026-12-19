"""Shared prompt rendering; preserves the existing custom judge semantics."""

import json

from agentic_eval.core.utils.jinja_utils import (
    PLACEHOLDER_PATTERN,
    SpacedPlaceholderPositionError,
    SpacedPlaceholderUnclassifiableError,
    bind_spaced_placeholders,
    nest_dotted_value,
    render_variables,
)

_AUTO_CONTEXT_ROOTS = ("row", "span", "trace", "session", "call")
_SPACED_POSITION_ERROR_MESSAGE = (
    "A variable whose name contains spaces can only be used on its "
    "own, as {{Variable Name}}."
)


def render_prompt(prompt, template_context, template_format, env):
    # Pre-process: variable names with spaces are not valid Jinja identifiers.
    # Bind their values as render variables via the shared jinja_utils helpers
    # so mapped data is never compiled as template source.
    safe_context = dict(template_context)
    try:
        prompt_to_render, bound_values = bind_spaced_placeholders(
            prompt, safe_context, env=env
        )
    except SpacedPlaceholderPositionError as exc:
        raise ValueError(_SPACED_POSITION_ERROR_MESSAGE) from exc
    except SpacedPlaceholderUnclassifiableError as exc:
        # Template cannot be parsed by Jinja even with placeholders replaced as
        # plain text; compile the original prompt so callers receive Jinja's
        # normal TemplateSyntaxError.
        env.from_string(prompt)
        raise ValueError(_SPACED_POSITION_ERROR_MESSAGE) from exc

    # Preserve the existing flat dotted-key handling.
    # Dotted variable names (e.g., {{json_col.field}}) are flat keys in
    # template_context but Jinja2 interprets dots as nested object access.
    # Nest them into dicts/lists so Jinja resolves naturally. Skip
    # auto-context roots — those are handled by AgentEvaluator separately.
    for var_name in PLACEHOLDER_PATTERN.findall(prompt_to_render):
        stripped = var_name.strip()
        if " " not in stripped and "." in stripped and stripped in safe_context:
            root = stripped.split(".")[0]
            if root not in _AUTO_CONTEXT_ROOTS:
                parts = stripped.split(".")
                value = safe_context.pop(stripped)
                nest_dotted_value(safe_context, parts, value)

    # In Jinja mode, parse JSON strings to native objects right
    # before rendering so {% for %} loops work correctly.
    if template_format == "jinja":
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

    template = env.from_string(prompt_to_render)
    # Spaced values retain their original string formatting, outside JSON
    # normalization. Internal aliases are not exposed in the returned context.
    render_ctx = (
        render_variables(safe_context, bound_values, env)
        if bound_values
        else safe_context
    )
    rendered_prompt = template.render(**render_ctx)
    return rendered_prompt, safe_context
