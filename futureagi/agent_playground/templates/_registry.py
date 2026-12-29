from collections.abc import Callable
from typing import Any, Literal, NotRequired, TypedDict


class Availability(TypedDict):
    palette: bool
    editable: bool
    reason: str | None


class TemplatePresentation(TypedDict, total=False):
    icon: str
    color: str
    palette_order: int
    output_handles: Literal["single", "per_port"]
    port_label: str | None
    run_output: dict[str, Any] | None


class TemplateForm(TypedDict, total=False):
    config_schema: dict[str, Any]
    ui_schema: dict[str, Any]
    default_config: dict[str, Any]


class TemplateUI(TypedDict, total=False):
    """Builder hints served from code at request time; never stored in the DB."""

    presentation: TemplatePresentation
    form: TemplateForm
    available: Callable[[Any], Availability]


class TemplateDefinition(TypedDict):
    name: str
    display_name: str
    description: str
    icon: str | None
    categories: list[str]
    input_definition: list[dict[str, Any]]
    output_definition: list[dict[str, Any]]
    input_mode: str
    output_mode: str
    config_schema: dict[str, Any]
    ui: NotRequired[TemplateUI]


# Definition keys that are not NodeTemplate columns.
NOT_STORED_FIELDS = frozenset({"name", "ui"})

DEFAULT_PRESENTATION: TemplatePresentation = {
    "icon": "generic",
    "color": "neutral",
    "palette_order": 100,
    "output_handles": "single",
    "port_label": None,
    "run_output": None,
}
DEFAULT_AVAILABILITY: Availability = {"palette": True, "editable": True, "reason": None}


def palette_hidden(_request: Any) -> Availability:
    """Availability of a template that exists but is not offered in the palette."""
    return {"palette": False, "editable": True, "reason": None}


_TEMPLATE_REGISTRY: dict[str, TemplateDefinition] = {}


def register_template(definition: TemplateDefinition) -> None:
    """Register a template definition. Silently skips if already registered."""
    name = definition["name"]
    if name in _TEMPLATE_REGISTRY:
        return  # already registered, skip
    _TEMPLATE_REGISTRY[name] = definition


def get_all_templates() -> dict[str, TemplateDefinition]:
    """Import all template modules and return a copy of the registry."""
    # Import template modules to trigger registration
    import agent_playground.templates.code_execution  # noqa: F401
    import agent_playground.templates.conditional  # noqa: F401
    import agent_playground.templates.deterministic_text  # noqa: F401
    import agent_playground.templates.eval_node  # noqa: F401
    import agent_playground.templates.http_request  # noqa: F401
    import agent_playground.templates.llm_prompt  # noqa: F401

    return dict(_TEMPLATE_REGISTRY)


def get_template_ui(name: str) -> TemplateUI:
    """The code-registry ``ui`` block of a template; empty when it has none."""
    definition = get_all_templates().get(name)
    if definition is None:
        return {}
    return definition.get("ui") or {}


def template_code_copy(name: str) -> dict[str, Any]:
    """Stored fields whose code copy wins when served; empty when not in code."""
    definition = get_all_templates().get(name)
    if definition is None:
        return {}
    return {
        "display_name": definition["display_name"],
        "description": definition["description"],
        "categories": definition["categories"],
    }


def template_presentation(name: str) -> TemplatePresentation:
    """The complete presentation block: defaults overlaid with the code hints."""
    return {**DEFAULT_PRESENTATION, **get_template_ui(name).get("presentation", {})}


def template_form(name: str, stored_config_schema: dict[str, Any]) -> TemplateForm:
    """The complete form block; the schema defaults to the stored one."""
    return {
        "config_schema": stored_config_schema,
        "ui_schema": {},
        "default_config": {},
        **get_template_ui(name).get("form", {}),
    }


def template_availability(name: str, request: Any) -> Availability:
    """Availability of a template for this request (default: fully available)."""
    available = get_template_ui(name).get("available")
    if available is None:
        return {**DEFAULT_AVAILABILITY}
    return {**DEFAULT_AVAILABILITY, **available(request)}
