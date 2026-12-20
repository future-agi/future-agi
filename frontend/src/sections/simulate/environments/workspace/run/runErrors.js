import { isVersioningDisabled } from "src/api/simulate-environments/versions";
import {
  formatCreditLimit,
  parseCredits,
} from "src/api/simulate-environments/runCost";

const RUN_LIMIT_ERRORS = new Set([
  "run_limit_over_policy",
  "run_limit_unpriced",
  "run_limit_unavailable",
]);

const INLINE_ERRORS = new Set([
  "version_not_pickable",
  "version_not_runnable",
  "scenario_ungradable",
  "production_only",
  "scenario_selection_unknown",
  "idempotency_key_reused",
  "pair_validating",
  "pair_failed",
  // Every selected case held back: the server names each reason, read in place.
  "all_cases_blocked",
  "split_needs_locked_version",
  "split_scenario_outside",
  "split_not_for_coding_agent",
  "split_empty",
  "split_changed",
  ...RUN_LIMIT_ERRORS,
]);

const isClientError = (error) => {
  const status = error?.statusCode;
  return status >= 400 && status < 500;
};

// The server's message when it refused the seed, else null.
export const seedRefusal = (error) =>
  isClientError(error) && error?.attr === "seed"
    ? error.details.seed.join(" ")
    : null;

// The server's refusal when it rejected the run credit limit, else null.
export const runLimitRefusal = (error) => {
  if (!isClientError(error) || !RUN_LIMIT_ERRORS.has(error?.error)) return null;
  if (error.message) return error.message;
  if (error.detail) return error.detail;
  if (error.error === "run_limit_over_policy") {
    return parseCredits(error.max_allowed) != null
      ? `Cannot exceed the workspace maximum of ${formatCreditLimit(error.max_allowed)} credits per run.`
      : "Exceeds the workspace maximum credits per run.";
  }
  if (error.error === "run_limit_unpriced") {
    return "No price is set for this simulation, so a credit limit cannot be enforced.";
  }
  return "Run credit limits are only available with cloud billing.";
};

// A run refusal the run dialog explains in place, or null.
export const inlineRunError = (error) =>
  isClientError(error) &&
  (INLINE_ERRORS.has(error?.error) || seedRefusal(error))
    ? error
    : null;

// A run plan the server refused for these picks, or null. Versioning switched
// off is not a refusal: the run then uses the current versions.
export const planRefusal = (error) =>
  isClientError(error) && !isVersioningDisabled(error) ? error : null;
