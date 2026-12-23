import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";

import { WITHOUT_SECOND_COPY, secondCopyProblem } from "../../lib/switchover";
import { CONFLICT_COPY, isConflict, isRetryable } from "./actionCopy";

export default function ActionError({
  error,
  kind,
  withSecondCopy,
  onRetry,
  onRefresh,
}) {
  if (!error) return null;
  const problem = withSecondCopy ? secondCopyProblem(error) : null;
  if (problem)
    return (
      <Alert
        severity={problem.waiting ? "info" : "error"}
        variant="outlined"
        data-testid="action-error"
        action={
          problem.refresh ? (
            <Button color="inherit" size="small" onClick={onRefresh}>
              Refresh
            </Button>
          ) : null
        }
      >
        {problem.message}
      </Alert>
    );
  const conflict = isConflict(error, kind);
  return (
    <Alert
      severity="error"
      variant="outlined"
      data-testid="action-error"
      action={
        conflict ? (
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
        // The server can refuse a second copy with the same code.
        `${CONFLICT_COPY}${withSecondCopy ? `. If this comes back, ${WITHOUT_SECOND_COPY}.` : ""}`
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
  onRetry: PropTypes.func,
  onRefresh: PropTypes.func,
};
