import { isVersioningDisabled } from "src/api/simulate-environments/versions";
import {
  LIVE_RUN_PLAN_COPY,
  RUN_SUBMIT_OUTCOME,
} from "./liveRunPlan.constants";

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

export const isRunNotCreatedError = (error) =>
  error?.statusCode === 503 &&
  error?.code === RUN_SUBMIT_OUTCOME.RUN_NOT_CREATED;

export const formatRunNotCreatedMessage = (error) => {
  const detail = typeof error?.detail === "string" ? error.detail.trim() : "";
  if (!detail) return LIVE_RUN_PLAN_COPY.submitNotCreatedDefault;
  const withPrefix = /^no run created/i.test(detail)
    ? detail
    : `${LIVE_RUN_PLAN_COPY.submitNotCreatedPrefix}: ${detail}`;
  return /nothing was charged/i.test(withPrefix)
    ? withPrefix
    : `${withPrefix} ${LIVE_RUN_PLAN_COPY.submitNotCreatedNoCharge}`;
};

export const isRunSubmitUnconfirmed = (response) =>
  response?.code === RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED;
