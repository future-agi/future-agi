/**
 * Determine whether an evaluation template's definition (instructions / code)
 * is read-only. Respects both system ownership and explicit `permissions.allow_edit === false`
 * consistently across Evals detail and Tasks/EvalPicker configuration drawers.
 */
export function isEvalTemplateReadOnly(...candidates) {
  return candidates.some(
    (item) =>
      item?.owner === "system" ||
      item?.permissions?.allow_edit === false ||
      item?.permissions?.allowEdit === false,
  );
}

/**
 * Extract saved static code evaluation parameters (e.g. `min_words`, `max_words`)
 * from a configured task evaluation item so live preview test runs forward them.
 */
export function extractTaskEvalCodeParams(evalItem) {
  const raw =
    evalItem?.params ||
    evalItem?.config?.params ||
    evalItem?.config?.run_config?.params;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  return Object.keys(raw).length > 0 ? raw : undefined;
}
