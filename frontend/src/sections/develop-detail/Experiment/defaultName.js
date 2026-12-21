// The default experiment name: "<dataset> · 22 Nov". The server suggestion
// (ExperimentNameSuggestionView) builds the same shape; keep the two in step.
// It is for today, so it carries no year. The dataset name is kept whole: the
// name is saved as it is, so a long one is shortened on screen by the field
// (CSS ellipsis, full name in a tooltip), not in the value. Only a dataset
// name past the 255-character experiment name limit is cut, plainly, so the
// default can be saved.

/** Dev's experiment name limit, in characters (ExperimentNameField). */
export const EXPERIMENT_NAME_LIMIT = 255;
const MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");

export function defaultExperimentName(
  datasetName,
  now = Date.now(),
  suffix = "",
) {
  const d = new Date(now);
  const tail = ` · ${d.getDate()} ${MONTHS[d.getMonth()]}${suffix}`;
  const ds = String(datasetName ?? "").trim() || "New experiment";
  // Characters as the server counts them (code points, not UTF-16 units).
  const chars = Array.from(ds);
  const room = EXPERIMENT_NAME_LIMIT - Array.from(tail).length;
  const kept =
    chars.length > room ? chars.slice(0, room).join("").trimEnd() : ds;
  return `${kept}${tail}`;
}
