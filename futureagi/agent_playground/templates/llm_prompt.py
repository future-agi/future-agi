from agent_playground.templates._registry import TemplateDefinition, register_template

LLM_PROMPT_TEMPLATE: TemplateDefinition = {
    "name": "llm_prompt",
    "display_name": "Prompt node",
    "description": "Run a prompt through LLM",
    "icon": None,
    "categories": ["llm", "ai", "prompt"],
    "input_definition": [],
    "output_definition": [
        {
            "key": "response",
            "data_schema": {},
            "schema_source": "prompt_version",
        }
    ],
    "input_mode": "dynamic",
    "output_mode": "strict",
    "config_schema": {},
    # Rendered by a frontend override, so no form is served.
    "ui": {
        "presentation": {
            "icon": "prompt",
            "color": "warning",
            "palette_order": 10,
            "output_handles": "single",
        },
    },
}

register_template(LLM_PROMPT_TEMPLATE)
