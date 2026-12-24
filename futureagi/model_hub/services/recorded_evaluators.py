"""What a recorded run keeps of an evaluator: its saved version, or a fingerprint.

A recorded run pins every evaluator it scores with. An evaluator with a saved
version is pinned by that version. Built-in evaluators are seeded without one,
and every organization shares them, so no version row is ever written for them:
they are pinned by a fingerprint of the definition they run with.
"""

from copy import deepcopy
from uuid import UUID, uuid5

from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.services.eval_version_definition import definition_sha256
from model_hub.services.experiment_run_writes import _digest

_DEFINITION_NAMESPACE = UUID("6f0b5a4e-5d0c-4b57-9a35-1f6f3a7e2c10")

#: Pin field naming what ``evaluator_version_id`` identifies. Absent: a saved
#: version row. DEFINITION: the template's own definition, no row to look up.
DEFINITION_SOURCE = "definition_source"
DEFINITION = "template"


def template_definition(template):
    """The template's current definition as an unsaved version.

    Its id is a fingerprint: the same definition always has the same id, a
    changed one another. Never save it.
    """
    version = EvalTemplateVersion(  # type: ignore[misc]  # unsaved: it has no number
        eval_template=template,
        version_number=None,
        prompt_messages=[],
        config_snapshot=deepcopy(template.config or {}),
        criteria=template.criteria or "",
        model=template.model or "",
        output_type_normalized=template.output_type_normalized,
        pass_threshold=template.pass_threshold,
        choice_scores=deepcopy(template.choice_scores),
        error_localizer_enabled=template.error_localizer_enabled,
        eval_tags=list(template.eval_tags or []),
        choices=deepcopy(template.choices),
        multi_choice=template.multi_choice,
    )
    fingerprint = _digest(
        {
            "definition": definition_sha256(version),
            "choices": version.choices,
            "multi_choice": version.multi_choice,
        }
    )
    version.id = uuid5(_DEFINITION_NAMESPACE, f"{template.pk}:{fingerprint}")
    return version


def is_definition(version):
    """Whether ``version`` came from ``template_definition``: it has no row."""
    return version is not None and version.version_number is None


def pins_definition(pin):
    """Whether a run's saved pin names a definition, not a saved version."""
    return pin.get(DEFINITION_SOURCE) == DEFINITION


def recorded_definition(template, pin):
    """The unsaved version of a definition pin, under the id the run recorded.

    A built-in evaluator may have been updated since; the pin's
    ``definition_hash`` says so where that matters (an unfinished run).
    """
    version = template_definition(template)
    version.id = UUID(str(pin["evaluator_version_id"]))
    return version


def recorded_version(metric, organization_id, workspace_id):
    """The version a new run of this evaluator is recorded under.

    The saved version that runs, when this organization and workspace may use
    it; else the definition the evaluator runs with. A version the evaluator
    itself names is never swapped for another: the caller refuses it.
    """
    version = EvalTemplateVersion.objects.resolve_for_metric(metric)
    if version is not None and (
        version.pk == metric.pinned_version_id
        or (
            version.organization_id in (None, organization_id)
            and version.workspace_id in (None, workspace_id)
        )
    ):
        return version
    return template_definition(metric.template)


def keeps_results_in_cells(metric):
    """Whether no recorded run can hold what this evaluator answers.

    A composite evaluator is scored by its own engine, which writes the result
    cells. A recorded score is a number: an evaluator that answers with labels or
    text and has no score for them (Tone) would show as not scored.
    """
    from evaluations.engine.instance import choice_score_override
    from model_hub.utils.eval_version_choices import version_choice_config

    template = metric.template
    if template.template_type == "composite":
        return True
    # Only the evaluator's own live pin runs as a version, as in the runner.
    pinned = metric.pinned_version if metric.pinned_version_id else None
    if pinned is not None and pinned.deleted:
        pinned = None
    config = {
        **(template.config or {}),
        **((pinned.config_snapshot or {}) if pinned is not None else {}),
    }
    return config.get("output") in ("choices", "reason") and not (
        choice_score_override(metric.config)
        or version_choice_config(template, pinned)["choice_scores"]
        or template.choice_scores
    )
