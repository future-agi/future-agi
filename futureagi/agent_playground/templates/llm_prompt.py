from agent_playground.templates._registry import TemplateDefinition, register_template

LLM_PROMPT_TEMPLATE: TemplateDefinition = {
    "name": "llm_prompt",
    "display_name": "LLM Prompt",
    "description": (
        "Run a prompt against an LLM using the linked prompt's model, messages, "
        "and parameters. Input ports are generated automatically from variables "
        "in the prompt."
    ),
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
}

register_template(LLM_PROMPT_TEMPLATE)
