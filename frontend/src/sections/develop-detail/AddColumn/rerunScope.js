export const RERUN_OPERATION_BODY = "RerunOperationRequest";
export const EDIT_RUN_PROMPT_BODY = "EditRunPromptColumn";

export const RERUN_EVERY_ROW_LINE = "Save re-runs every row.";

/**
 * Edit request definitions whose live backend contract accepts a `scope` field.
 * Kept empty on dev until RerunOperationRequestSerializer / EditRunPromptColumn
 * declare `scope`, so editing an existing column never sends an unknown field
 * that triggers HTTP 400 (internal-ref).
 */
export const SUPPORTED_RERUN_SCOPE_DEFINITIONS = Object.freeze([
  RERUN_OPERATION_BODY,
  EDIT_RUN_PROMPT_BODY,
]);

/** Return true only when the server contract for `definition` accepts `scope`. */
export const rerunScopeSupported = (
  definition = RERUN_OPERATION_BODY,
  supportedDefinitions = SUPPORTED_RERUN_SCOPE_DEFINITIONS,
) => supportedDefinitions.includes(definition);

/** Attach the selected scope only to edit requests whose contract supports it. */
export function withRerunScope(
  body,
  scope,
  definition = RERUN_OPERATION_BODY,
  supportedDefinitions = SUPPORTED_RERUN_SCOPE_DEFINITIONS,
) {
  if (!scope || !rerunScopeSupported(definition, supportedDefinitions)) {
    return body;
  }
  return { ...body, scope };
}
