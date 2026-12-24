from typing import Any, Final

from django.conf import settings

from agent_playground.templates._registry import TemplateDefinition, register_template

CODE_EXECUTION_TEMPLATE_NAME: Final = "code_execution"
# Language -> display name; the single list of supported languages.
CODE_LANGUAGE_LABELS: Final = {"python": "Python", "javascript": "JavaScript"}
CODE_LANGUAGES: Final = tuple(CODE_LANGUAGE_LABELS)
CODE_OUTPUT_KEY: Final = "result"
MAX_CODE_CHARS: Final = 100_000
DEFAULT_TIMEOUT_SECONDS: Final = 30
# Below the code executor's own 60s limit, so a node times out on its own
# terms before the executor ends the run.
MAX_TIMEOUT_SECONDS: Final = 45
ALL_ORGANIZATIONS: Final = "*"
CODE_NODE_DISABLED_MESSAGE: Final = (
    "Code execution nodes are not enabled on this deployment."
)


def _organization_id(organization: Any) -> str | None:
    if organization is None:
        return None
    value = getattr(organization, "pk", organization)
    return str(value) if value not in (None, "") else None


def code_node_enabled(organization: Any) -> bool:
    """Whether code nodes may be listed, created, edited and run for an org.

    Needs the deployment flag and the organization in
    AGENT_PLAYGROUND_CODE_NODE_ORG_IDS ("*" allows every organization).
    No organization, or an empty list, means off.
    """
    if not getattr(settings, "AGENT_PLAYGROUND_CODE_NODE_ENABLED", False):
        return False
    org_id = _organization_id(organization)
    if org_id is None:
        return False
    allowed = {
        str(item).strip().lower()
        for item in getattr(settings, "AGENT_PLAYGROUND_CODE_NODE_ORG_IDS", ())
    }
    return ALL_ORGANIZATIONS in allowed or org_id.lower() in allowed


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
