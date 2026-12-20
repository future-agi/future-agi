// The codes trace detail sends (agentic_eval/core_evals/fi_utils/
// code_sandbox_cause.py) when the code sandbox could not run the eval: not
// reachable, no API token or one it refuses, or no jail on this host.
export const CODE_SANDBOX_ERROR_CODES = new Set([
  "EXECUTOR_UNREACHABLE",
  "API_TOKEN_UNSET",
  "API_TOKEN_SHORT",
  "API_TOKEN_REFUSED",
  "SANDBOX_UNAVAILABLE",
  "NODE_UNAVAILABLE",
]);
export const CODE_SANDBOX_NOT_RUNNING =
  "Code evaluations need the code sandbox, which is not running on this install.";
export const CODE_SANDBOX_SETUP_LINK_TEXT = "Open Setup checks";
export const EVAL_ERROR_NO_REASON =
  "This evaluation failed without giving a reason.";

export const isCodeSandboxError = (ev) =>
  CODE_SANDBOX_ERROR_CODES.has(ev?.error_code);

const firstText = (...values) =>
  values.find((value) => typeof value === "string" && value.trim()) || null;

/** The words an errored eval row shows for its failure. */
export function evalErrorText(ev) {
  return (
    firstText(ev?.error_message, ev?.explanation, ev?.eval_explanation) ||
    EVAL_ERROR_NO_REASON
  );
}
