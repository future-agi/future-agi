"""Transitive hash of a resolved eval definition.

``resolved_config_hash`` answers one question: would re-running this eval on a
row right now give a different result than the one already stored? It rolls the
config instance, its template, the template's composite children (recursively),
and any pinned versions (the config's own and its children's) into a single
sha256 — covering everything that
determines output and nothing cosmetic.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplateVersion

if TYPE_CHECKING:
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.eval_task import EvalTask

_CONFIG_FIELDS = ("config", "mapping", "model", "error_localizer")

_TEMPLATE_FIELDS = (
    "config",
    "criteria",
    "choices",
    "multi_choice",
    "model",
    "pass_threshold",
    "choice_scores",
    "output_type_normalized",
    "eval_type",
    "template_type",
    "error_localizer_enabled",
    "evaluator_id",
)

_COMPOSITE_FIELDS = (
    "aggregation_enabled",
    "aggregation_function",
    "composite_child_axis",
)


def resolved_config_hash(config: CustomEvalConfig) -> str:
    payload: dict[str, Any] = {
        field: getattr(config, field) for field in _CONFIG_FIELDS
    }
    payload["kb"] = str(config.kb_id_id) if config.kb_id_id else None
    payload["template"] = _template_component(config.eval_template)
    live_pin = getattr(config, "live_pinned_version", None)
    pinned = live_pin() if callable(live_pin) else None
    if isinstance(pinned, EvalTemplateVersion):
        from evaluations.engine.instance import with_version_config

        # Versions are immutable, so the id fingerprints the pinned prompt,
        # model and config. The template is hashed as the pin runs it, so an
        # edit to a row setting the pin replaces leaves the hash alone. Only
        # when a pin runs, so an unpinned config (or one whose pin no longer
        # applies) keeps its hash.
        payload["template"] = _template_component(
            with_version_config(config.eval_template, pinned)
        )
        payload["pinned_version"] = str(pinned.id)
    return _sha256_canonical(payload)


# Key of ``EvalTask.evals_details``. Per eval config id: the hash the last
# refresh of the built-in templates gave it, then the hashes it replaced.
_REFRESHED_HASHES = "refreshed_hashes"
# Task responses carry the field, so the list stays short.
_MAX_REFRESHED_HASHES = 6


def _refreshed_hashes(details: Any) -> dict[str, list[str]]:
    """The records in a task's ``evals_details``. API clients can write that
    field, so a value of another shape is no record rather than an error."""
    records = details.get(_REFRESHED_HASHES) if isinstance(details, dict) else None
    if not isinstance(records, dict):
        return {}
    return {
        config_id: known
        for config_id, known in records.items()
        if isinstance(known, list) and all(isinstance(item, str) for item in known)
    }


def with_refreshed_hash(
    details: dict[str, Any], config_id: UUID, *, new: str, old: str
) -> dict[str, Any]:
    """A task's ``evals_details`` after a refresh changed an eval's hash."""
    records = _refreshed_hashes(details)
    known = records.get(str(config_id), [])
    # An edit since the last refresh ends the chain: results from before it
    # are out of date.
    replaced = known if known[:1] == [old] else [old]
    return {
        **details,
        _REFRESHED_HASHES: {
            **records,
            str(config_id): [new, *replaced][:_MAX_REFRESHED_HASHES],
        },
    }


def kept_result_hashes(task: EvalTask, hashes: dict[UUID, str]) -> dict[UUID, set[str]]:
    """Per eval config, the hashes under which a finished result still stands.

    The current one and, while a refresh of the built-in templates is the last
    change to the eval, those it replaced: an upgrade is nobody's edit, so it
    must not re-run, and bill again, results the customer has paid for. An edit
    gives the eval another hash, which ends that.
    """
    records = _refreshed_hashes(getattr(task, "evals_details", None))
    kept = {}
    for config_id, current in hashes.items():
        known = records.get(str(config_id), [])
        kept[config_id] = set(known) if known[:1] == [current] else {current}
    return kept


def _sha256_canonical(obj: Any) -> str:
    serialized = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode()).hexdigest()


def _template_component(
    template: EvalTemplate, stack: tuple[UUID, ...] = ()
) -> dict[str, Any]:
    if template.id in stack:
        return {"cycle": str(template.id)}
    component: dict[str, Any] = {
        field: getattr(template, field) for field in _TEMPLATE_FIELDS
    }
    if template.template_type == "composite":
        for field in _COMPOSITE_FIELDS:
            component[field] = getattr(template, field)
        component["children"] = _children_component(template, (*stack, template.id))
    return component


def _children_component(
    template: EvalTemplate, stack: tuple[UUID, ...]
) -> list[dict[str, Any]]:
    links = (
        CompositeEvalChild.objects.filter(parent=template, deleted=False)
        .select_related("child")
        .order_by("order")
    )
    return [
        {
            "order": link.order,
            "weight": link.weight,
            "config": link.config,
            "child": _child_content(link, stack),
        }
        for link in links
    ]


def _child_content(link: CompositeEvalChild, stack: tuple[UUID, ...]) -> dict[str, Any]:
    if link.pinned_version_id:
        # Versions are immutable, so the id is a complete fingerprint of the pin.
        return {"pinned_version": str(link.pinned_version_id)}
    return _template_component(link.child, stack)
