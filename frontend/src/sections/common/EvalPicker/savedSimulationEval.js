import { templatePassThreshold } from "./evalPickerConfigUtils";
import { serializeEvalConfig } from "./serializeEvalConfig";

const savedPassThreshold = (row) =>
  row.config?.run_config?.pass_threshold ?? row.config?.pass_threshold;

const savedVersionPin = (row) =>
  row.config?.run_config?.version_pin ?? row.config?.version_pin;

const keepsSavedVersion = (selection, row) => {
  const versionPin = savedVersionPin(row);
  return versionPin
    ? selection.versionPin === versionPin
    : selection.versionId === row.config?.run_config?.pinned_version_id;
};

// `id` stays the template id, the picker loads the template by it, and
// `userEvalId` keys the picker per eval, so two evals of one template don't
// share a mounted form. An eval the environment was built with keeps its
// model and error localizer on the row itself, and requirement updates store
// `pass_threshold` at top-level `config.pass_threshold`, while the picker
// only reads them from `run_config`, so they are seeded there; anything
// already saved in `run_config` wins.
export function initialEvalFromRow(row) {
  if (!row) return null;
  const templateId = row.template_id || row.templateId;
  const passThreshold = savedPassThreshold(row);
  const versionPin = savedVersionPin(row);
  return {
    id: templateId,
    userEvalId: row.id,
    template_id: templateId,
    name: row.name,
    mapping: row.mapping || {},
    config: row.config || {},
    run_config: {
      ...(row.model && { model: row.model }),
      ...(typeof row.error_localizer === "boolean" && {
        error_localizer_enabled: row.error_localizer,
      }),
      ...(row.config?.run_config || {}),
      ...(passThreshold != null && { pass_threshold: passThreshold }),
      ...(versionPin && { version_pin: versionPin }),
    },
  };
}

export function serializeEvalEdit(selection, row) {
  const payload = serializeEvalConfig(selection);
  const { config } = payload;
  const thresholdUntouched = selection.versionId
    ? keepsSavedVersion(selection, row) && !selection.isDirty
    : selection.pass_threshold ===
      templatePassThreshold(selection.evalTemplate);
  if (savedPassThreshold(row) == null && thresholdUntouched) {
    delete config.pass_threshold;
    delete config.run_config.pass_threshold;
  }
  if (selection.versionId || selection.pinned_version_id === null) {
    if (row.config?.version_pin) config.version_pin ??= null;
    for (const key of ["version_pin", "pinned_version_id"]) {
      if (row.config?.run_config?.[key]) config.run_config[key] ??= null;
    }
  }
  return payload;
}
