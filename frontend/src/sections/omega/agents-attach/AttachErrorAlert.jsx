import React from "react";
import PropTypes from "prop-types";
import { Alert, Button, Link, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";

import { attachErrorCopy } from "./attachErrors";

/**
 * Error banner for an agents-attach write failure: refusal cause and next,
 * optional record link (environment_taken / environment_derived), and Try
 * again (reusing the same Idempotency-Key for transient errors, or starting
 * fresh after an idempotency conflict).
 */
export default function AttachErrorAlert({
  error,
  fallbackCause = "Not saved",
  agents,
  projectId,
  targetAgentId,
  deploymentId,
  onRetry,
  onFreshRetry,
  pending = false,
  sx,
}) {
  const copy = attachErrorCopy(error, {
    fallbackCause,
    agents,
    projectId,
    targetAgentId,
    deploymentId,
  });
  if (!copy) return null;

  const retryAction =
    copy.retryMode === "same"
      ? onRetry
      : copy.retryMode === "fresh"
        ? onFreshRetry
        : null;

  return (
    <Alert
      severity="error"
      variant="outlined"
      role="alert"
      sx={sx}
      action={
        retryAction ? (
          <Button
            color="inherit"
            size="small"
            onClick={retryAction}
            disabled={pending}
          >
            Try again
          </Button>
        ) : null
      }
    >
      <Typography variant="body2" fontWeight={600}>
        {copy.cause}
      </Typography>
      {copy.next && <Typography variant="body2">{copy.next}</Typography>}
      {copy.link && (
        <Link component={RouterLink} to={copy.link.to} variant="body2">
          {copy.link.label}
        </Link>
      )}
    </Alert>
  );
}

AttachErrorAlert.propTypes = {
  error: PropTypes.object,
  fallbackCause: PropTypes.string,
  agents: PropTypes.array,
  projectId: PropTypes.string,
  targetAgentId: PropTypes.string,
  deploymentId: PropTypes.string,
  onRetry: PropTypes.func,
  onFreshRetry: PropTypes.func,
  pending: PropTypes.bool,
  sx: PropTypes.object,
};
