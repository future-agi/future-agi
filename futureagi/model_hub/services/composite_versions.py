"""Composite evaluator version snapshots and restore operations."""

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion


class CompositeVersionNotRestorable(ValueError):
    """str(exc) is the message shown to the user."""


def _validate_child_matches_axis(child_template, axis: str) -> None:
    """
    Raise ValueError if the child eval does not fit the composite's axis.

    Axis semantics:
      - pass_fail: child normalizes to a pass/fail boolean
      - percentage: child normalizes to a 0-1 float
      - choices: child has labelled choice scores
      - code: child is a code eval (eval_type == "code")

    A composite locks all children to one axis so aggregation numbers are
    interpretable (min as safety gate, pass_rate, weighted_avg etc.).
    """
    if not axis:
        return  # axis not set → legacy composite, skip enforcement

    cname = getattr(child_template, "name", "?")
    eval_type = getattr(child_template, "eval_type", "llm")
    output_norm = getattr(child_template, "output_type_normalized", None)
    choice_scores = getattr(child_template, "choice_scores", None)

    # Older / code-created templates may not have output_type_normalized set.
    # Derive it from config["output"] as a fallback so the axis check doesn't
    # incorrectly reject a Pass/Fail code eval.
    if not output_norm:
        _config_output = (getattr(child_template, "config", None) or {}).get(
            "output", ""
        )
        _output_map = {
            "Pass/Fail": "pass_fail",
            "score": "percentage",
            "choices": "choices",
        }
        output_norm = _output_map.get(_config_output)

    if axis == "code":
        if eval_type != "code":
            raise ValueError(
                f"Child '{cname}' is not a code eval. "
                f"This composite only accepts Code evals."
            )
        return

    if axis == "choices":
        if not choice_scores or not isinstance(choice_scores, dict):
            raise ValueError(
                f"Child '{cname}' does not have labelled choice scores. "
                f"This composite only accepts Choices evals."
            )
        return

    if axis == "pass_fail":
        if output_norm != "pass_fail":
            raise ValueError(
                f"Child '{cname}' is not a Pass/Fail eval. "
                f"This composite only accepts Pass/Fail evals."
            )
        return

    if axis == "percentage":
        if output_norm != "percentage":
            raise ValueError(
                f"Child '{cname}' is not a Score eval. "
                f"This composite only accepts Score evals."
            )
        return

    raise ValueError(f"Unknown composite child axis: {axis}")


def _resolve_child_pinned_versions(child_ids, child_pinned_versions):
    """Resolve child_id -> EvalTemplateVersion for composite child pins."""
    if child_pinned_versions is None:
        return None
    if not isinstance(child_pinned_versions, dict):
        raise ValueError(
            "child_pinned_versions must be an object mapping child_template_id "
            "to version_id."
        )

    from model_hub.models.evals_metric import EvalTemplateVersion

    allowed_child_ids = {str(child_id) for child_id in child_ids}
    normalized = {
        str(child_id): (str(version_id) if version_id else None)
        for child_id, version_id in child_pinned_versions.items()
    }
    unknown_child_ids = sorted(set(normalized) - allowed_child_ids)
    if unknown_child_ids:
        raise ValueError(
            "child_pinned_versions contains child ids that are not in "
            f"child_template_ids: {', '.join(unknown_child_ids)}"
        )

    resolved = {}
    for child_id, version_id in normalized.items():
        if not version_id:
            resolved[child_id] = None
            continue
        try:
            resolved[child_id] = EvalTemplateVersion.objects.get(
                id=version_id,
                eval_template_id=child_id,
                deleted=False,
            )
        except EvalTemplateVersion.DoesNotExist as exc:
            raise ValueError(
                f"Pinned version {version_id} is invalid for child template {child_id}."
            ) from exc
    return resolved


def composite_version_snapshot(parent, links) -> dict:
    raise NotImplementedError


def find_composite_children(
    child_ids, *, organization, user_child_scope
) -> dict[str, EvalTemplate]:
    raise NotImplementedError


def set_composite_default(parent, version, *, organization, user_child_scope) -> None:
    raise NotImplementedError


def restore_composite_as_new_version(
    parent, source_version, *, organization, user_child_scope, user
) -> EvalTemplateVersion:
    raise NotImplementedError
