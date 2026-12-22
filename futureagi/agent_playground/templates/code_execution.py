from typing import Final

from django.conf import settings

from agent_playground.templates._registry import TemplateDefinition, register_template

CODE_EXECUTION_TEMPLATE_NAME: Final = "code_execution"
# Language -> display name; the single list of supported languages.
CODE_LANGUAGE_LABELS: Final = {"python": "Python", "javascript": "JavaScript"}
CODE_LANGUAGES: Final = tuple(CODE_LANGUAGE_LABELS)
CODE_OUTPUT_KEY: Final = "result"
MAX_CODE_CHARS: Final = 100_000
CODE_NODE_DISABLED_MESSAGE: Final = (
    "Code execution nodes are not enabled on this deployment."
)


def code_node_enabled() -> bool:
    """Whether code nodes may be listed, created, edited and run here."""
    return bool(getattr(settings, "AGENT_PLAYGROUND_CODE_NODE_ENABLED", False))


# Ports and config_schema freeze on first seed: keep product limits
# (languages, timeout bounds, code size, which outputs are allowed) in code,
# not in the template. Outputs are extensible; the handler allows only
# CODE_OUTPUT_KEY for now.
CODE_EXECUTION_TEMPLATE: TemplateDefinition = {
    "name": CODE_EXECUTION_TEMPLATE_NAME,
    "display_name": "Custom code execution",
    "description": (
        "Write Python or JavaScript code for advanced agent logic. main() "
        "receives the input ports; its return value is the result output."
    ),
    "icon": None,
    "categories": ["code"],
    "input_definition": [],
    "output_definition": [{"key": CODE_OUTPUT_KEY, "data_schema": {}}],
    "input_mode": "extensible",
    "output_mode": "extensible",
    "config_schema": {
        "type": "object",
        "properties": {
            "language": {"type": "string"},
            "code": {"type": "string"},
            "timeout_seconds": {"type": "integer"},
        },
        "required": ["language", "code"],
    },
    "ui": {
        "presentation": {"icon": "code", "color": "info", "palette_order": 40},
    },
}

register_template(CODE_EXECUTION_TEMPLATE)
