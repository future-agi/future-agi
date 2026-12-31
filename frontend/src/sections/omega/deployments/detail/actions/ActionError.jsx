import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";

import useReauthNote from "src/sections/omega/shared/reauth/useReauthNote";

import { secondCopyProblem } from "../../lib/switchover";
import { CONFLICT_COPY, isConflict, isRetryable } from "./actionCopy";

export default function ActionError({
  error,
  kind,
  withSecondCopy,
  canSwitchOff,
  resent = false,
  onRetry,
  onRefresh,
}) {
  const looks = resent && Boolean(onRefresh);
  const note = useReauthNote(
    error,
    looks ? "Refresh to see where it is." : "Press Try again to send it.",
  );
  if (!error) return null;
  const problem = withSecondCopy
    ? secondCopyProblem(error, canSwitchOff)
    : null;
  if (note) {
    let next = null;
    if (looks)
      next = (
        <Button color="inherit" size="small" onClick={onRefresh}>
          Refresh
        </Button>
      );
    else if (onRetry)
      next = (
        <Button color="inherit" size="small" onClick={onRetry}>
          Try again
        </Button>
      );
    const isFirst = problem && note.action && !resent;
    return (
      <Alert
        severity="error"
        variant="outlined"
        data-testid="action-error"
        action={note.action ?? next}
      >
        {resent &&
          "An earlier request got no answer, so the change may be under way. "}
        {isFirst ? problem.message : note.text}
      </Alert>
    );
  }
  if (problem)
    return (
      <Alert
        severity={problem.waiting ? "info" : "error"}
        variant="outlined"
        data-testid="action-error"
        action={
          problem.refresh && onRefresh ? (
            <Button color="inherit" size="small" onClick={onRefresh}>
              Refresh
            </Button>
          ) : problem.retry ? (
            <Button color="inherit" size="small" onClick={onRetry}>
              Try again
            </Button>
          ) : null
        }
      >
        {problem.message}
      </Alert>
    );
  const conflict = isConflict(error, kind);
  // Something else runs: the deployment read again shows what, and how far.
  const refresh = onRefresh && (conflict || error.code === "deployment_busy");
  return (
    <Alert
      severity="error"
      variant="outlined"
      data-testid="action-error"
      action={
        refresh ? (
          <Button color="inherit" size="small" onClick={onRefresh}>
            Refresh
          </Button>
        ) : isRetryable(error) ? (
          <Button color="inherit" size="small" onClick={onRetry}>
            Try again
          </Button>
        ) : null
      }
    >
      {conflict ? (
        CONFLICT_COPY
      ) : (
        <>
          {error.title && <strong>{error.title}</strong>}
          {error.title && " "}
          {error.message}
        </>
      )}
    </Alert>
  );
}

ActionError.propTypes = {
  error: PropTypes.object,
  kind: PropTypes.string,
  /** The request asked for a second copy during the switch. */
  withSecondCopy: PropTypes.bool,
  /** The choice of a second copy is on screen. */
  canSwitchOff: PropTypes.bool,
  /** An earlier send of this change got no answer. */
  resent: PropTypes.bool,
  onRetry: PropTypes.func,
  /** Without it no Refresh is offered. */
  onRefresh: PropTypes.func,
};
