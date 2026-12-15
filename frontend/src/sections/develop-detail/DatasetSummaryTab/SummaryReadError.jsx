import React from "react";
import PropTypes from "prop-types";
import { Alert, Button } from "@mui/material";

export default function SummaryReadError({ label, error, onRetry }) {
  const status = error?.response?.status ?? error?.statusCode;
  return (
    <Alert
      severity="error"
      role="alert"
      action={
        onRetry ? (
          <Button color="inherit" size="small" onClick={() => onRetry()}>
            Retry
          </Button>
        ) : undefined
      }
    >
      {status === 409
        ? `${label} summary evidence is unavailable for this version.`
        : `Unable to load ${label.toLowerCase()} summary evidence.`}
    </Alert>
  );
}

SummaryReadError.propTypes = {
  label: PropTypes.string.isRequired,
  error: PropTypes.object,
  onRetry: PropTypes.func,
};
