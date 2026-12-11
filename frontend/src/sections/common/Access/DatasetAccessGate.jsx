import React from "react";
import PropTypes from "prop-types";
import { Alert, Box, CircularProgress, Stack, Typography } from "@mui/material";
import useDatasetAccess from "./useDatasetAccess";

/**
 * Permission gate for dataset views and actions.
 *
 * Consumes `useDatasetAccess` and renders an explicit "unavailable" state when
 * dataset permissions cannot be resolved, instead of silently returning null.
 */
export default function DatasetAccessGate({
  datasetId,
  permission = "view",
  fallback = null,
  children,
}) {
  const { can, status, reason } = useDatasetAccess(datasetId);

  if (status === "loading") {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ py: 1.5 }}
        data-testid="dataset-access-gate-loading"
      >
        <CircularProgress size={16} />
        <Typography variant="body2" color="text.secondary">
          Checking permissions...
        </Typography>
      </Stack>
    );
  }

  if (status === "unavailable") {
    return (
      <Box data-testid="dataset-access-gate-unavailable">
        <Alert severity="info" role="status">
          {reason(permission)}
        </Alert>
      </Box>
    );
  }

  if (!can[permission]) {
    if (fallback) {
      return fallback;
    }
    return (
      <Alert
        severity="warning"
        role="alert"
        data-testid="dataset-access-gate-denied"
      >
        {reason(permission)}
      </Alert>
    );
  }

  return children;
}

DatasetAccessGate.propTypes = {
  datasetId: PropTypes.string,
  permission: PropTypes.oneOf(["view", "download", "edit", "run", "manage"]),
  fallback: PropTypes.node,
  children: PropTypes.node,
};
