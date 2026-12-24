export const RERUN_OPERATION_BODY = "RerunOperationRequest";
export const EXPRESSION_COLUMN_BODY = "ExpressionColumnRequest";
export const EDIT_RUN_PROMPT_BODY = "EditRunPromptColumn";

export const RERUN_EVERY_ROW_LINE = "Save re-runs every row.";

/**
 * Edit request definitions whose live backend contract accepts a `scope` field.
 * RerunOperationRequestSerializer declares `scope` ("all" | "failed" | "failed_only");
 * ExpressionColumnRequestSerializer declares `scope` ("all" | "changed" | "failed");
 * EditRunPromptColumnSerializer declares `scope` ("all" | "changed" | "failed").
 */
export const SUPPORTED_RERUN_SCOPE_DEFINITIONS = Object.freeze([
  RERUN_OPERATION_BODY,
  EXPRESSION_COLUMN_BODY,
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
