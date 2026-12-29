import { Link } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { parseRefusal } from "src/utils/refusal";

export const EVAL_RUN_FALLBACK = "Failed to run evaluation. Please retry.";
export const CODE_SANDBOX_TOKEN_UNSET =
  "The code sandbox is not ready: its API token is not set.";
export const CODE_SANDBOX_TOKEN_SHORT =
  "The code sandbox is not ready: its API token is under 32 characters.";
// The SANDBOX_NOT_READY refusal names the token cause in these same words
// (model_hub/views/separate_evals.py SANDBOX_NOT_READY_STEPS), so the setup
// checks link follows a refusal as well as the legacy message.
const CODE_SANDBOX_TOKEN_CAUSES = [
  CODE_SANDBOX_TOKEN_UNSET,
  CODE_SANDBOX_TOKEN_SHORT,
];
export const SETUP_CHECKS_LINK_TEXT = "Open setup checks";

// The backend's EXECUTOR_TOKEN_UNSET_MESSAGE (agentic_eval/core_evals/
// fi_utils/sandbox.py) opens with these words. The eval playground answers
// 400 with it as `message` and no code of its own, so the words are the key.
const TOKEN_UNSET_OPENING = "The code executor has no CODE_EXECUTOR_API_TOKEN";
// Setup refusals are written in full by the server and run past the default
// 240 characters; the internal-detail filters still apply.
const EVAL_RUN_MESSAGE_MAX_LENGTH = 600;

const serverMessage = (error) =>
  [
    error?.response?.data?.message,
    error?.response?.data?.detail,
    error?.message,
    error?.detail,
    error?.error,
    error?.result,
  ].find((text) => typeof text === "string" && text.trim()) || "";

/**
 * The words for a failed eval run: the cause when the server names it, the
 * generic retry line only when it gives nothing usable. A code sandbox
 * without its API token reads as a setup problem with the server's fix.
 */
export function getEvalRunErrorMessage(error, fallback = EVAL_RUN_FALLBACK) {
  // A refusal (the error envelope: a code sandbox that is not ready, code the
  // sandbox blocks) reads as its cause then its next step, read from the
  // envelope before any wording keyed on the legacy message.
  if (parseRefusal(error)) {
    return getSafeActionErrorMessage(error, fallback, {
      maxLength: EVAL_RUN_MESSAGE_MAX_LENGTH,
    });
  }
  const message = serverMessage(error).trim();
  if (
    message.startsWith(TOKEN_UNSET_OPENING) &&
    message.length <= EVAL_RUN_MESSAGE_MAX_LENGTH &&
    !/[\r\n]/.test(message)
  ) {
    const fix = message.match(/\.\s+(Set\b.*)$/)?.[1];
    return fix
      ? `${CODE_SANDBOX_TOKEN_UNSET} ${fix}`
      : CODE_SANDBOX_TOKEN_UNSET;
  }
  // The interceptor flattens a refusal's body onto the error, where its
  // `message` is not read by the safe-message filter; hand it over as the
  // result so the same status and content checks decide.
  const checked =
    error && typeof error === "object" && !error.result && message
      ? { ...error, result: message }
      : error;
  return getSafeActionErrorMessage(checked, fallback, {
    maxLength: EVAL_RUN_MESSAGE_MAX_LENGTH,
  });
}

export const isEvalSetupErrorMessage = (message) =>
  typeof message === "string" &&
  CODE_SANDBOX_TOKEN_CAUSES.some((cause) => message.startsWith(cause));

// The message as text, with a link to the setup checks when it is a setup
// problem a retry cannot fix.
export function EvalRunErrorText({ message }) {
  const text = typeof message === "string" ? message : JSON.stringify(message);
  if (!isEvalSetupErrorMessage(text)) return text;
  return (
    <>
      {text}{" "}
      <Link
        component={RouterLink}
        href={paths.ossSetup}
        color="inherit"
        underline="always"
      >
        {SETUP_CHECKS_LINK_TEXT}
      </Link>
    </>
  );
}

EvalRunErrorText.propTypes = {
  message: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
};
