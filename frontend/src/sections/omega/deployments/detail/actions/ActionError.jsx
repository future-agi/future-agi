import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";

import { CONFLICT_COPY, isConflict, isRetryable } from "./actionCopy";

export default function ActionError({ error, kind, onRetry, onRefresh }) {
  if (!error) return null;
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
  onRetry: PropTypes.func,
  onRefresh: PropTypes.func,
};
