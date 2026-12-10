import copy
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.db import transaction

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

COMPOSITE = "composite"

SAVE_ADDED_MODEL_KEY = "config.model_added_by_save"

GRADED_FIELDS: tuple[str, ...] = (
    "config",
    "criteria",
    "model",
    "choices",
    "choice_scores",
    "multi_choice",
    "pass_threshold",
    "owner",
    "eval_type",
    "output_type_normalized",
)

FIELDS_HELD_BY_THE_VERSION: dict[str, str] = {
    "config": "config_snapshot",
    "criteria": "criteria",
    "model": "model",
    "choices": "choices snapshot column",
    "multi_choice": "multi_choice snapshot column",
    "choice_scores": "choice_scores snapshot column",
    "pass_threshold": "pass_threshold snapshot column",
    "output_type_normalized": "output_type_normalized snapshot column",
    "error_localizer_enabled": "error_localizer_enabled snapshot column",
    "eval_tags": "eval_tags snapshot column",
    "eval_type": "realigned from config_snapshot['eval_type_id']",
}

FIELDS_NOT_HELD_BY_THE_VERSION: dict[str, str] = {
    "owner": (
        "read from the row on purpose: selects a branch when building "
        "an evaluator, unchanged before and after switching to versions"
    ),
    "name": (
        "read from the row on purpose: selects an input preprocessor by "
        "exact name; a rename changes that for every version at once"
    ),
    "id": "identity and bookkeeping",
    "created_at": "identity and bookkeeping",
    "updated_at": "identity and bookkeeping",
    "deleted": "identity and bookkeeping",
    "deleted_at": "identity and bookkeeping",
    "organization": "identity and bookkeeping",
    "workspace": "identity and bookkeeping",
    "description": "shown to people, never read when grading",
    "visible_ui": "who sees or edits the template, not what grades",
    "allow_edit": "who sees or edits the template, not what grades",
    "allow_copy": "who sees or edits the template, not what grades",
    "eval_id": "legacy identifier, not read when grading",
    "evaluator_id": "legacy identifier, not read when grading",
    "proxy_agi": "legacy flag, not read when grading",
    "template_type": (
        "composite setting; as-of-a-version is not defined for a composite"
    ),
    "aggregation_enabled": (
        "composite setting; a composite version holds its children and weights"
    ),
    "aggregation_function": (
        "composite setting; a composite version holds its children and weights"
    ),
    "composite_child_axis": (
        "composite setting; a composite version holds its children and weights"
    ),
}


class TemplateCopyNotSaveable(Exception):
    """Raised when code tries to save or delete a template-as-of-version copy."""


class ForeignTemplatePinError(ValueError):
    """Raised when a pinned version belongs to a different eval template."""


def validate_pinned_version_template(version, template_id) -> None:
    """Raise ForeignTemplatePinError if ``version`` belongs to another template."""
    if version is None or template_id is None:
        return
    pin_template_id = getattr(version, "eval_template_id", None)
    if not isinstance(pin_template_id, (uuid.UUID, int, str)) or not isinstance(
        template_id, (uuid.UUID, int, str)
    ):
        return
    if str(pin_template_id) != str(template_id):
        raise ForeignTemplatePinError(
            f"Pinned version {getattr(version, 'id', None)} "
            f"(v{getattr(version, 'version_number', None)}) belongs to "
            f"template {pin_template_id}, not template {template_id}."
        )


def _refuse_write(*args, **kwargs):
    raise TemplateCopyNotSaveable(
        "a template as of a version is a copy and is never saved"
    )


@dataclass(frozen=True)
class SnapshotField:
    """Snapshot column to restore from version → template. Future fields
    add one entry to ``VERSION_SNAPSHOT_FIELDS`` below; no apply/capture
    rewrite needed."""

    name: str
    transform: Callable[[Any], Any] | None = None


VERSION_SNAPSHOT_FIELDS: tuple[SnapshotField, ...] = (
    SnapshotField("output_type_normalized"),
    SnapshotField("pass_threshold"),
    SnapshotField("choice_scores"),
    SnapshotField("error_localizer_enabled"),
    SnapshotField("eval_tags", transform=list),
    SnapshotField("choices", transform=copy.deepcopy),
    SnapshotField("multi_choice"),
)

_NULLABLE_SNAPSHOT_FIELDS: frozenset[str] = frozenset(
    snap.name
    for snap in VERSION_SNAPSHOT_FIELDS
    if getattr(EvalTemplate._meta.get_field(snap.name), "null", False)
)


def apply_version_to_template(template, version) -> list[str]:
    """Copy a version's snapshot fields onto the live EvalTemplate.

    Shared by SetDefaultVersionView (activating a version),
    RestoreVersionView (after creating a mirror version), and
    ``template_as_of_version`` (on an unsaveable copy). ``config`` and
    ``criteria`` are always overwritten. When ``build_from_version_enabled()``
    is true, empty ``model`` (``""``) and ``None`` on nullable
    ``VERSION_SNAPSHOT_FIELDS`` columns overwrite the template as the
    version's own values, while non-nullable snapshot columns
    (``error_localizer_enabled``, ``eval_tags``) continue skipping ``None``.
    When ``build_from_version_enabled()`` is false, empty ``model`` and
    ``None`` snapshot fields keep the template's current values. Returns the
    list of changed field names for ``template.save(update_fields=...)``.
    """
    from evaluations.engine.version_switch import build_from_version_enabled

    empty_counts_as_own = build_from_version_enabled()

    fields_to_update = ["config", "criteria", "updated_at"]
    template.config = getattr(version, "config_snapshot", None) or {}
    template.criteria = getattr(version, "criteria", None) or ""

    version_model = getattr(version, "model", None)
    if version_model or empty_counts_as_own:
        template.model = version_model or ""
        fields_to_update.append("model")

    # Realign eval_type column with restored config so detail view (column)
    # and runtime (config) don't disagree across cross-type restores.
    _EVAL_TYPE_ID_TO_COL = {
        "AgentEvaluator": "agent",
        "CustomPromptEvaluator": "llm",
        "CustomCodeEval": "code",
    }
    restored_eval_type_id = (template.config or {}).get("eval_type_id")
    restored_eval_type = (
        _EVAL_TYPE_ID_TO_COL.get(restored_eval_type_id)
        if isinstance(restored_eval_type_id, str)
        else None
    )
    if (
        restored_eval_type
        and getattr(template, "eval_type", None) != restored_eval_type
    ):
        template.eval_type = restored_eval_type
        fields_to_update.append("eval_type")

    for snap in VERSION_SNAPSHOT_FIELDS:
        value = getattr(version, snap.name, None)
        if value is None:
            if not (empty_counts_as_own and snap.name in _NULLABLE_SNAPSHOT_FIELDS):
                continue
        elif snap.transform is not None:
            value = snap.transform(value)
        setattr(template, snap.name, value)
        fields_to_update.append(snap.name)

    return fields_to_update


def is_template_version_copy(template) -> bool:
    """Return whether ``template`` was produced by ``template_as_of_version``."""
    return getattr(template, "save", None) is _refuse_write


def template_model(template) -> str | None:
    """The model ``template`` itself names for a run.

    A version copy's config names it first, then its model field: the version's
    model field may be empty while its config names one.
    """
    if is_template_version_copy(template):
        config = getattr(template, "config", None) or {}
        config_model: str | None = config.get("model")
        if config_model:
            return config_model
    return getattr(template, "model", None)


def template_as_of_version(
    template: EvalTemplate,
    version: EvalTemplateVersion | None,
) -> EvalTemplate:
    """Return an unsaveable deep copy of ``template`` as of ``version``.

    When ``version`` is None or ``template`` is a composite, the copy keeps
    the row's own fields unchanged. Reads nothing from and writes nothing to
    the database.
    """
    as_of = copy.deepcopy(template)
    if version is not None and getattr(template, "template_type", None) != COMPOSITE:
        apply_version_to_template(as_of, version)
    as_of.config = copy.deepcopy(getattr(as_of, "config", None))
    if hasattr(as_of, "choices"):
        as_of.choices = copy.deepcopy(as_of.choices)
    if hasattr(as_of, "choice_scores"):
        as_of.choice_scores = copy.deepcopy(as_of.choice_scores)
    for write_method in ("save", "delete"):
        setattr(as_of, write_method, _refuse_write)
    return as_of


def differing_graded_fields(
    row: EvalTemplate,
    version: EvalTemplateVersion | None,
) -> list[str]:
    """Return graded field names where ``row`` differs from ``row`` as of ``version``."""
    as_of = template_as_of_version(row, version)
    diffs: list[str] = []
    save_added_model = False

    for field in GRADED_FIELDS:
        row_val = getattr(row, field)
        as_of_val = getattr(as_of, field)
        if field == "config":
            if (
                version is not None
                and isinstance(row_val, dict)
                and isinstance(as_of_val, dict)
                and "model" not in row_val
                and "model" in as_of_val
                and as_of_val["model"] == version.model
            ):
                save_added_model = True
                as_of_without_model = {
                    key: value for key, value in as_of_val.items() if key != "model"
                }
                if row_val != as_of_without_model:
                    diffs.append(field)
            elif row_val != as_of_val:
                diffs.append(field)
        elif field in ("criteria", "model"):
            if (row_val or "") != (as_of_val or ""):
                diffs.append(field)
        elif field == "choices":
            row_choices = [] if row_val is None else row_val
            as_of_choices = [] if as_of_val is None else as_of_val
            if row_choices != as_of_choices:
                diffs.append(field)
        elif row_val != as_of_val:
            diffs.append(field)

    if save_added_model:
        diffs.append(SAVE_ADDED_MODEL_KEY)

    return diffs


def counts_as_differing(names: list[str]) -> bool:
    """Return True if any difference other than Save's added model key is present."""
    return any(name != SAVE_ADDED_MODEL_KEY for name in names)


def save_row_as_first_version(
    template: EvalTemplate,
    *,
    user=None,
) -> EvalTemplateVersion:
    """Save a single template's current row as its first live version."""
    if template.template_type == COMPOSITE:
        raise ValueError("a composite's first version is not its row")
    with transaction.atomic():
        EvalTemplate.no_workspace_objects.select_for_update().filter(
            pk=template.pk
        ).first()
        if EvalTemplateVersion.objects.filter(
            eval_template=template, deleted=False
        ).exists():
            raise ValueError("template already has a live version")
        cfg = copy.deepcopy(template.config or {})
        version: EvalTemplateVersion = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            prompt_messages=cfg.get("messages") or [],
            config_snapshot=cfg,
            criteria=template.criteria or "",
            model=template.model or "",
            user=user,
            organization=template.organization,
            workspace=getattr(template, "workspace", None),
            make_default=True,
        )
        return version
