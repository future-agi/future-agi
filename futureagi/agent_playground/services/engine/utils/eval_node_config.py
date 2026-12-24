"""Eval node config: validation, eval template resolution and output shaping."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID

from agent_playground.models.port import Port
from agent_playground.services.engine.utils.json_path import (
    parse_variable,
    resolve_variable,
)
from agent_playground.templates.eval_node import (
    EVALUATOR_KEY_PATTERN,
    MAX_EVALUATORS,
    PASSTHROUGH_PORT,
)

if TYPE_CHECKING:
    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

MAX_REF_CHARS: Final = cast(int, Port._meta.get_field("display_name").max_length)
EVALUATOR_KEY_RE: Final = re.compile(EVALUATOR_KEY_PATTERN)
OUTPUT_PORT_SCHEMA: Final[dict[str, Any]] = {"type": "object"}
_PASS_TOKENS: Final = frozenset({"passed", "pass"})
_FAIL_TOKENS: Final = frozenset({"failed", "fail"})


@dataclass(frozen=True)
class ResolvedEvaluator:
    """An evaluator whose template and version the organisation can use."""

    spec: dict[str, Any]  # the dict inside node.config, not a copy
    template: EvalTemplate
    version: EvalTemplateVersion | None


def uuid_or_none(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _evaluator_specs(config: Any) -> list[dict[str, Any]]:
    evaluators = config.get("evaluators") if isinstance(config, dict) else None
    if not isinstance(evaluators, list):
        return []
    return [spec for spec in evaluators if isinstance(spec, dict)]


def _ref_error(ref: Any) -> str | None:
    """Why a mapping value is not a usable reference, or None."""
    if not isinstance(ref, str):
        return "must be a string"
    if len(ref) > MAX_REF_CHARS:
        return f"must be at most {MAX_REF_CHARS} characters"
    if ref != ref.strip() or "{" in ref or "}" in ref:
        return "must be a bare reference such as 'Node.port', without braces"
    parsed = parse_variable(ref)
    if parsed.is_dot_notation and not (
        parsed.parent_node_name and parsed.output_port_name
    ):
        return "must name a node and a port, such as 'Node.port'"
    return None


def config_errors(config: Any, *, strict: bool) -> list[str]:
    """Shape errors; strict also requires at least one evaluator."""
    from model_hub.utils.scoring import validate_pass_threshold

    if not isinstance(config, dict):
        return ["config must be an object"]
    evaluators = config.get("evaluators", [])
    if not isinstance(evaluators, list):
        return ["evaluators must be a list"]
    errors: list[str] = []
    if len(evaluators) > MAX_EVALUATORS:
        errors.append(f"evaluators: at most {MAX_EVALUATORS} are allowed")
    if strict and not evaluators:
        errors.append("evaluators: add at least one evaluator")
    keys: set[str] = set()
    plain_refs: set[str] = set()
    for index, spec in enumerate(evaluators):
        where = f"evaluators[{index}]"
        if not isinstance(spec, dict):
            errors.append(f"{where}: must be an object")
            continue
        key = spec.get("key")
        if not isinstance(key, str) or not EVALUATOR_KEY_RE.fullmatch(key):
            errors.append(f"{where}.key: must match ^{EVALUATOR_KEY_PATTERN}$")
        elif key == PASSTHROUGH_PORT:
            errors.append(f"{where}.key: '{PASSTHROUGH_PORT}' is reserved")
        elif key in keys:
            errors.append(f"{where}.key: duplicate '{key}'")
        else:
            keys.add(key)
        template_id = spec.get("eval_template_id")
        if not isinstance(template_id, str) or uuid_or_none(template_id) is None:
            errors.append(f"{where}.eval_template_id: must be an id")
        version_number = spec.get("version_number")
        if version_number is not None and (
            isinstance(version_number, bool)
            or not isinstance(version_number, int)
            or version_number < 1
        ):
            errors.append(f"{where}.version_number: must be a positive integer")
        mapping = spec.get("mapping")
        if mapping is None:
            mapping = {}
        if not isinstance(mapping, dict):
            errors.append(f"{where}.mapping: must be an object")
        else:
            for name, ref in mapping.items():
                if not name:
                    errors.append(f"{where}.mapping: keys must be non-empty")
                    continue
                if ref is None or ref == "":
                    continue
                problem = _ref_error(ref)
                if problem:
                    errors.append(f"{where}.mapping.{name}: {problem}")
                elif not parse_variable(ref).is_dot_notation:
                    plain_refs.add(ref)
        model = spec.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            errors.append(f"{where}.model: must be a non-empty string")
        params = spec.get("params")
        if params is not None and not isinstance(params, dict):
            errors.append(f"{where}.params: must be an object")
        threshold = spec.get("pass_threshold")
        if threshold is not None:
            problems = (
                ["pass_threshold must be a number"]
                if isinstance(threshold, bool)
                else validate_pass_threshold(threshold)
            )
            errors.extend(f"{where}.{problem}" for problem in problems)
    for ref in sorted(plain_refs & (keys | {PASSTHROUGH_PORT})):
        errors.append(f"mapping value '{ref}' clashes with an output port name")
    return errors


def input_refs(config: Any) -> list[str]:
    """Distinct non-empty mapping references, in config order."""
    refs: list[str] = []
    for spec in _evaluator_specs(config):
        mapping = spec.get("mapping")
        if not isinstance(mapping, dict):
            continue
        for ref in mapping.values():
            if isinstance(ref, str) and ref and ref not in refs:
                refs.append(ref)
    return refs


def output_ports(config: Any) -> list[str]:
    """Evaluator keys in config order, then the passthrough port."""
    keys = [
        spec["key"]
        for spec in _evaluator_specs(config)
        if isinstance(spec.get("key"), str)
    ]
    return [*keys, PASSTHROUGH_PORT]


def _visible_version(
    template: EvalTemplate, version_number: int | None, organization_id: UUID | None
) -> EvalTemplateVersion | None:
    """The pinned version, or the default when unpinned, visible to the organisation."""
    from model_hub.models.evals_metric import EvalTemplateVersion

    version: EvalTemplateVersion | None
    if version_number is not None:
        version = (
            EvalTemplateVersion.objects.visible_to(template, organization_id)
            .filter(version_number=version_number)
            .first()
        )
    else:
        version = EvalTemplateVersion.objects.get_default(
            template, organization=organization_id
        )
    return version


def _template_errors(
    spec: dict[str, Any], template: EvalTemplate, *, strict: bool
) -> list[str]:
    from model_hub.utils.eval_input_validation import (
        _declared_keys,
        _normalize_key_set,
    )
    from model_hub.utils.function_eval_params import (
        get_function_params_schema,
        normalize_function_params,
    )

    template_config = template.config or {}
    mapping = spec.get("mapping") or {}
    declared = _declared_keys(template_config)
    errors = [
        f"mapping key '{name}' is not an input of this eval"
        for name in mapping
        if name not in declared
    ]
    if strict:
        errors.extend(
            f"required input '{name}' is not mapped"
            for name in sorted(_normalize_key_set(template_config.get("required_keys")))
            if not mapping.get(name)
        )
    params = spec.get("params") or {}
    schema = get_function_params_schema(template_config)
    if params and not schema:
        errors.append("params: this eval takes no params")
    elif schema:
        unknown = sorted(set(params) - set(schema))
        if unknown:
            errors.append(f"params: unknown {', '.join(unknown)}")
        elif strict:
            try:
                normalize_function_params(template_config, params)
            except ValueError as exc:
                errors.append(f"params: {exc}")
    return errors


def resolve_evaluators(
    config: Any,
    organization_id: UUID | None,
    workspace_id: UUID | None,
    *,
    strict: bool,
) -> tuple[list[ResolvedEvaluator], list[str]]:
    """Check config and resolve each evaluator's template and version.

    Unknown and other-organisation templates get the same message.
    """
    from model_hub.services.eval_template_scope import scoped_eval_template

    errors = config_errors(config, strict=strict)
    if errors:
        return [], errors
    resolved: list[ResolvedEvaluator] = []
    for index, spec in enumerate(config.get("evaluators", [])):
        # Path-shaped, so the builder shows it on the evaluator's row.
        where = f"evaluators[{index}]"
        template = scoped_eval_template(
            organization_id, spec["eval_template_id"], workspace_id
        )
        if template is None:
            errors.append(f"{where}: eval template not found")
            continue
        if template.template_type != "single":
            errors.append(f"{where}: composite evals are not supported")
            continue
        version_number = spec.get("version_number")
        version = _visible_version(template, version_number, organization_id)
        if version_number is not None and version is None:
            errors.append(f"{where}: version {version_number} not found")
            continue
        template_errors = _template_errors(spec, template, strict=strict)
        if template_errors:
            errors.extend(f"{where}: {error}" for error in template_errors)
            continue
        resolved.append(
            ResolvedEvaluator(spec=spec, template=template, version=version)
        )
    return resolved, errors


def evaluator_inputs(spec: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    """The evaluator's mapped variables, resolved from the node inputs."""
    return {
        name: resolve_variable(ref, inputs)
        for name, ref in (spec.get("mapping") or {}).items()
        if ref
    }


def eval_config(spec: dict[str, Any]) -> dict[str, Any] | None:
    """Engine runtime config: only params and pass_threshold reach run_eval."""
    config: dict[str, Any] = {}
    if spec.get("params"):
        config["params"] = spec["params"]
    if spec.get("pass_threshold") is not None:
        config["pass_threshold"] = spec["pass_threshold"]
    return config or None


def node_output(value: Any, template: Any) -> Any:
    """bool for a Pass/Fail verdict, an object for categories, else number or text."""
    if value is None or isinstance(value, bool):
        return value
    template_config = template.config or {}
    kind = template_config.get("output", "score")
    if template.choice_scores and kind != "Pass/Fail":
        kind = "choices"  # as format_eval_value does
    if (
        kind == "Pass/Fail"
        and template_config.get("eval_type_id") != "DeterministicEvaluator"
        and isinstance(value, str)
        and value.strip().lower() in _PASS_TOKENS | _FAIL_TOKENS
    ):
        return value.strip().lower() in _PASS_TOKENS
    if kind in ("Pass/Fail", "choices"):
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            return {"choices": value}
        return {"choice": value}
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return value
        return number if math.isfinite(number) else value
    return value


def port_value(
    value: Any,
    reason: Any,
    template: Any,
    version: Any,
    runtime_config: dict[str, Any] | None,
) -> dict[str, Any]:
    """The {output, reason, passed} payload written to an evaluator port."""
    from evaluations.engine.instance import resolve_pass_threshold
    from model_hub.utils.scoring import determine_pass_fail, score_eval_output

    output = node_output(value, template)
    passed: bool | None
    if isinstance(output, bool):
        passed = output
    else:
        score = score_eval_output(value, template, default_score=None)
        passed = (
            None
            if score is None
            else determine_pass_fail(
                score, resolve_pass_threshold(template, runtime_config, version)
            )
        )
    return {"output": output, "reason": reason, "passed": passed}
