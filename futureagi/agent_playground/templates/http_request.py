from agent_playground.templates._registry import TemplateDefinition, register_template

HTTP_REQUEST_TEMPLATE: TemplateDefinition = {
    "name": "http_request",
    "display_name": "API Node",
    "description": "Call external APIs as a step",
    "icon": None,
    "categories": ["http", "api", "integration"],
    "input_definition": [],
    "output_definition": [
        {
            "key": "response",
            "data_schema": {},
        }
    ],
    "input_mode": "dynamic",
    "output_mode": "strict",
    "config_schema": {
        "type": "object",
        "properties": {
            "method": {
                "type": "string",
                "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"],
            },
            "url": {"type": "string", "minLength": 1},
            "headers": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            },
            "body": {"type": ["string", "object", "null"]},
            "auth": {
                "type": ["object", "null"],
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["none", "bearer", "basic"],
                    },
                    "token": {"type": "string"},
                    "username": {"type": "string"},
                    "password": {"type": "string"},
                },
            },
            "timeout": {
                "type": "integer",
                "minimum": 1,
                "maximum": 300,
                "default": 30,
            },
            "retries": {
                "type": "integer",
                "minimum": 0,
                "maximum": 5,
                "default": 0,
            },
        },
        "required": ["method", "url"],
        "additionalProperties": False,
    },
    # Rendered by a frontend override, so no form is served.
    "ui": {
        "presentation": {
            "icon": "http",
            "color": "success",
            "palette_order": 50,
            "output_handles": "single",
        },
    },
}

register_template(HTTP_REQUEST_TEMPLATE)
