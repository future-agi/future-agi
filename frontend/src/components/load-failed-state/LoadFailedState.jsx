import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ErrorState from "src/components/error-state";

// What a page shows when the data it needs failed to load: say so, offer a
// retry, and show no default values in its place (a $0 or "Free plan" drawn
// from a failed request reads as a fact).
export default function LoadFailedState({
  title,
  detail = "The request failed. Try again in a moment.",
  onRetry,
  retrying = false,
  sx,
}) {
  return (
    <Box role="alert" data-testid="load-failed-state" sx={sx}>
      <ErrorState
        title={title}
        detail={retrying ? `${detail} Retrying…` : detail}
        onRetry={onRetry && !retrying ? () => onRetry() : undefined}
      />
    </Box>
  );
}

LoadFailedState.propTypes = {
  title: PropTypes.string.isRequired,
  detail: PropTypes.string,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
  sx: PropTypes.object,
};
