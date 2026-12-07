"""The evaluation template the agent optimiser grades with."""

import uuid
from dataclasses import dataclass
from typing import Any, cast

from evaluations.engine import instance as eval_instance_module
from evaluations.engine.version_switch import build_from_version_enabled
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services import eval_template_as_of as eval_template_as_of_module


@dataclass(frozen=True)
class OptimiserEvalTemplate:
    # Everything after the call reads this template.
    template: Any
    # The version resolved, or None.
    version: Any | None
    # True only when the setting is on and the saved row was read.
    built_from_row: bool


def _parse_template_id(held_template) -> uuid.UUID | None:
    template_id = getattr(held_template, "id", None)
    if isinstance(template_id, uuid.UUID):
        return template_id
    if isinstance(template_id, str) and template_id:
        try:
            return uuid.UUID(template_id)
        except ValueError:
            return None
    return None


def template_for_optimiser_eval(held_template) -> OptimiserEvalTemplate:
    if not build_from_version_enabled():
        return OptimiserEvalTemplate(
            template=held_template,
            version=None,
            built_from_row=False,
        )

    template_id = _parse_template_id(held_template)
    if template_id is None:
        return OptimiserEvalTemplate(
            template=held_template,
            version=None,
            built_from_row=False,
        )

    try:
        row = EvalTemplate.no_workspace_objects.select_related("organization").get(
            id=template_id
        )
    except EvalTemplate.DoesNotExist:
        return OptimiserEvalTemplate(
            template=held_template,
            version=None,
            built_from_row=False,
        )

    version = eval_instance_module.resolve_version(row, organization=None)
    template_copy = eval_template_as_of_module.template_as_of_version(row, version)
    return OptimiserEvalTemplate(
        template=template_copy,
        version=version,
        built_from_row=True,
    )


def model_for_optimiser_eval(
    *, binding_model, template, fallback_model=None
) -> str | None:
    if eval_template_as_of_module.is_template_version_copy(template):
        template_model = (getattr(template, "config", None) or {}).get(
            "model"
        ) or getattr(template, "model", None)
    else:
        template_model = getattr(template, "model", None)
    for candidate in (binding_model, template_model, fallback_model):
        if candidate not in (None, ""):
            return candidate
    return None


def stored_binding_model(eval_data: dict) -> str | None:
    if build_from_version_enabled() and "binding_model" in eval_data:
        return cast(str | None, eval_data["binding_model"])
    return cast(str | None, eval_data.get("model"))
