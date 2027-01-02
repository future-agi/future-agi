import copy
import json
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.db import transaction

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tfc.middleware.workspace_context import restored_workspace_context

COMPOSITE = "composite"

SAVE_ADDED_MODEL_KEY = "config.model_added_by_save"

# How a version was checked against reviewers before it was saved. They describe
# that one version: the live definition never holds them, or the next save would
# claim the same check.
VERSION_CHECK_KEYS: tuple[str, ...] = ("aligned_on", "checked_on")
_MAX_CHECK_BYTES = 65536


def version_check_records(template: EvalTemplate, snapshot: Any) -> dict[str, dict]:
    """The check records made for this save, or ValueError for one that is no record.

    An editor that starts from a saved version sends that version's whole snapshot
    back: a record a version already holds is that version's, not this save's.
    """
    records: dict[str, dict] = {}
    for key in VERSION_CHECK_KEYS:
        record = snapshot.get(key) if isinstance(snapshot, dict) else None
        if record is None:
            continue
        if (
            not isinstance(record, dict)
            or len(json.dumps(record, default=str).encode()) > _MAX_CHECK_BYTES
        ):
            raise ValueError(f"{key} must be an object of at most 64 KB.")
        if EvalTemplateVersion.all_objects.filter(
            eval_template=template, **{f"config_snapshot__{key}": record}
        ).exists():
            continue
        records[key] = copy.deepcopy(record)
    return records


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


_MISSING: Any = object()
_NON_CHOICE_CONFIG_OUTPUTS: frozenset[str] = frozenset({"Pass/Fail", "score"})
_LEGACY_MODEL_NAME_MAP: dict[str, str] = {
    "small": "turing_small",
    "large": "turing_large",
    "flash": "turing_flash",
}


def normalize_legacy_model_name(model: str) -> str:
    return _LEGACY_MODEL_NAME_MAP.get(model, model)


def _is_non_choice_output(cfg: dict[str, Any]) -> bool:
    output = cfg.get("output")
    return isinstance(output, str) and output in _NON_CHOICE_CONFIG_OUTPUTS


def _finite_float(raw: Any) -> float | None:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except OverflowError:
        return None
    return val if math.isfinite(val) else None


def _multi_choice_from_config(cfg: dict[str, Any]) -> Any:
    raw = cfg.get("multi_choice")
    if isinstance(raw, bool):
        return raw
    if cfg.get("eval_type_id") == "DeterministicEvaluator":
        return _MISSING
    if _is_non_choice_output(cfg) and not (
        isinstance(cfg.get("choice_scores"), dict) and cfg["choice_scores"]
    ):
        return False
    return _MISSING


def _pass_threshold_from_config(cfg: dict[str, Any]) -> Any:
    val = _finite_float(cfg.get("pass_threshold"))
    if val is not None and 0.0 <= val <= 1.0:
        return val
    return _MISSING


def _choice_scores_from_config(cfg: dict[str, Any]) -> Any:
    if "choice_scores" in cfg:
        raw = cfg["choice_scores"]
        if raw is None:
            return None
        if isinstance(raw, dict) and raw:
            parsed: dict[str, float] = {}
            for k, v in raw.items():
                if not isinstance(k, str) or not k.strip():
                    return _MISSING
                score = _finite_float(v)
                if score is None:
                    return _MISSING
                parsed[k] = score
            return parsed
        return _MISSING
    if _is_non_choice_output(cfg):
        return None
    return _MISSING


def _choices_from_config(cfg: dict[str, Any]) -> Any:
    raw = cfg.get("choices")
    return raw if isinstance(raw, (list, dict)) and raw else _MISSING


def _error_localizer_from_config(cfg: dict[str, Any]) -> Any:
    raw = cfg.get("error_localizer_enabled")
    return raw if isinstance(raw, bool) else _MISSING


def _model_from_config(cfg: dict[str, Any]) -> str:
    raw = cfg.get("model")
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped or len(stripped) > 255:
        return ""
    return stripped


@dataclass(frozen=True)
class SnapshotField:
    """Snapshot column to restore from version → template. Future fields
    add one entry to ``VERSION_SNAPSHOT_FIELDS`` below; no apply/capture
    rewrite needed."""

    name: str
    transform: Callable[[Any], Any] | None = None
    from_config: Callable[[dict[str, Any]], Any] | None = None


VERSION_SNAPSHOT_FIELDS: tuple[SnapshotField, ...] = (
    SnapshotField("output_type_normalized"),
    SnapshotField("pass_threshold", from_config=_pass_threshold_from_config),
    SnapshotField(
        "choice_scores",
        transform=copy.deepcopy,
        from_config=_choice_scores_from_config,
    ),
    SnapshotField(
        "error_localizer_enabled",
        from_config=_error_localizer_from_config,
    ),
    SnapshotField("eval_tags", transform=list),
    SnapshotField(
        "choices",
        transform=copy.deepcopy,
        from_config=_choices_from_config,
    ),
    SnapshotField(
        "multi_choice",
        from_config=_multi_choice_from_config,
    ),
)

_NULLABLE_SNAPSHOT_FIELDS: frozenset[str] = frozenset(
    snap.name
    for snap in VERSION_SNAPSHOT_FIELDS
    if getattr(EvalTemplate._meta.get_field(snap.name), "null", False)
)

SNAPSHOT_FIELD_BY_NAME: dict[str, SnapshotField] = {
    snap.name: snap for snap in VERSION_SNAPSHOT_FIELDS
}


def resolve_version_model(version, *, normalize_legacy: bool = False) -> str:
    """Return the version's model: column first, then ``config_snapshot['model']``."""
    version_model = getattr(version, "model", None)
    if isinstance(version_model, str) and version_model:
        resolved = version_model
    else:
        cfg = getattr(version, "config_snapshot", None)
        resolved = _model_from_config(cfg) if isinstance(cfg, dict) else ""
    if normalize_legacy and resolved:
        return normalize_legacy_model_name(resolved)
    return resolved


def recover_version_field_from_config(version, field_name: str) -> tuple[bool, Any]:
    """Try to recover ``field_name`` from ``version.config_snapshot`` alone.

    Returns ``(True, value)`` when ``config_snapshot`` carries a valid value
    (including explicit ``None`` clears) and ``(False, None)`` otherwise.
    """
    snap = SNAPSHOT_FIELD_BY_NAME[field_name]
    if snap.from_config is None:
        return False, None
    cfg = getattr(version, "config_snapshot", None)
    if not isinstance(cfg, dict):
        return False, None
    value = snap.from_config(cfg)
    if value is _MISSING:
        return False, None
    if value is not None and snap.transform is not None:
        value = snap.transform(value)
    return True, value


def _resolve_snapshot_field_or_missing(version, snap: SnapshotField) -> Any:
    value = getattr(version, snap.name, None)
    if value is not None:
        return snap.transform(value) if snap.transform is not None else value
    found, recovered = recover_version_field_from_config(version, snap.name)
    return recovered if found else _MISSING


def resolve_version_snapshot_field(version, field_name: str) -> Any:
    value = _resolve_snapshot_field_or_missing(
        version, SNAPSHOT_FIELD_BY_NAME[field_name]
    )
    return None if value is _MISSING else value


def resolved_snapshot_values(version) -> dict[str, Any]:
    """Return resolved values for all ``VERSION_SNAPSHOT_FIELDS`` entries."""
    return {
        snap.name: resolve_version_snapshot_field(version, snap.name)
        for snap in VERSION_SNAPSHOT_FIELDS
    }


def apply_version_to_template(template, version) -> list[str]:
    """Copy a version's snapshot fields onto the live EvalTemplate.

    Shared by SetDefaultVersionView (activating a version),
    RestoreVersionView (after creating a mirror version), and
    ``template_as_of_version`` (on an unsaveable copy). ``config`` and
    ``criteria`` are always overwritten; ``model`` and each
    ``VERSION_SNAPSHOT_FIELDS`` entry prefer the version's snapshot column
    and fall back to validated mirrored values in ``config_snapshot`` when
    empty or NULL. When ``build_from_version_enabled()`` is true and neither
    the column nor ``config_snapshot`` carries a value, empty ``model``
    (``""``) and ``None`` on nullable ``VERSION_SNAPSHOT_FIELDS`` columns
    overwrite the template as the version's own values, while non-nullable
    snapshot columns (``error_localizer_enabled``, ``eval_tags``) continue
    skipping missing values. When ``build_from_version_enabled()`` is false,
    still-missing fields keep the template's current values. Returns the
    list of changed field names for ``template.save(update_fields=...)``.
    """
    from evaluations.engine.version_switch import build_from_version_enabled

    empty_counts_as_own = build_from_version_enabled()

    fields_to_update = ["config", "criteria", "updated_at"]
    config = getattr(version, "config_snapshot", None) or {}
    if isinstance(config, dict) and any(key in config for key in VERSION_CHECK_KEYS):
        config = {k: v for k, v in config.items() if k not in VERSION_CHECK_KEYS}
    template.config = config
    template.criteria = getattr(version, "criteria", None) or ""

    version_model = resolve_version_model(version)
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
        value = _resolve_snapshot_field_or_missing(version, snap)
        if value is _MISSING:
            if not (empty_counts_as_own and snap.name in _NULLABLE_SNAPSHOT_FIELDS):
                continue
            value = None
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

    row_cfg_raw = getattr(row, "config", None)
    row_cfg = row_cfg_raw if isinstance(row_cfg_raw, dict) else None
    v_cfg_raw = (
        getattr(version, "config_snapshot", None) if version is not None else None
    )
    v_cfg = v_cfg_raw if isinstance(v_cfg_raw, dict) else None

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
        elif field == "criteria":
            if (row_val or "") != (as_of_val or ""):
                diffs.append(field)
        elif field == "model":
            if version is not None and not row_val and row_cfg is not None:
                recovered_model = _model_from_config(row_cfg)
                version_model = getattr(version, "model", None) or ""
                if recovered_model and (
                    not version_model
                    or normalize_legacy_model_name(version_model)
                    == normalize_legacy_model_name(recovered_model)
                ):
                    row_val = recovered_model
            if normalize_legacy_model_name(
                row_val or ""
            ) != normalize_legacy_model_name(as_of_val or ""):
                diffs.append(field)
        else:
            snap = SNAPSHOT_FIELD_BY_NAME.get(field)
            if (
                version is not None
                and snap is not None
                and snap.from_config is not None
                and row_cfg is not None
            ):
                version_col = getattr(version, field, None)
                if row_val is None:
                    recovered_row = snap.from_config(row_cfg)
                    if recovered_row is not _MISSING and (
                        version_col is None or version_col == recovered_row
                    ):
                        row_val = recovered_row
                elif (
                    field == "multi_choice"
                    and v_cfg is not None
                    and field not in row_cfg
                    and field not in v_cfg
                ):
                    recovered_row = snap.from_config(row_cfg)
                    if recovered_row is not _MISSING and (
                        version_col is None or version_col == recovered_row
                    ):
                        row_val = recovered_row
            if field == "choices":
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


def built_in_first_version(template: EvalTemplate) -> EvalTemplateVersion | None:
    """The live version of a built-in evaluator, saved from its row when it has none.

    Built-in evaluators are seeded as templates; one that was never opened or run
    has no version, and a recorded run needs one to pin. Returns None for a
    template this does not apply to (a customer's own, a composite, a deleted
    one): a missing version there is a configuration error, never made up.
    """
    if (
        template.deleted
        or template.owner != OwnerChoices.SYSTEM.value
        or template.organization_id is not None
        or template.workspace_id is not None
        or template.template_type == COMPOSITE
    ):
        return None
    version: EvalTemplateVersion | None = EvalTemplateVersion.objects.get_default(
        template
    )
    if version is not None:
        return version
    # Built-in evaluators and their versions are global: the request's workspace
    # must not be stamped on this one, and is bound again afterwards.
    with restored_workspace_context(workspace=None, organization=None, user=None):
        try:
            return save_row_as_first_version(template)
        except ValueError:
            # Another request saved it while this one waited for the row lock.
            version = EvalTemplateVersion.objects.get_default(template)
            return version
