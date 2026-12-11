import React from "react";
import PropTypes from "prop-types";
import { Alert, Box, CircularProgress, Stack, Typography } from "@mui/material";
import useDatasetAccess from "./useDatasetAccess";

export default function AccessSection({ datasetId }) {
  const { can, status, view, ask } = useDatasetAccess(datasetId);

  if (status === "loading") {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ py: 2 }}
        data-testid="access-section-loading"
      >
        <CircularProgress size={16} />
        <Typography variant="body2" color="text.secondary">
          Loading dataset access permissions...
        </Typography>
      </Stack>
    );
  }

  if (status === "unavailable") {
    return (
      <Alert
        severity="info"
        role="status"
        data-testid="access-section-unavailable"
      >
        Dataset access permissions are unavailable in this environment.
      </Alert>
    );
  }

  return (
    <Box data-testid="access-section-ready">
      <Stack spacing={1.5}>
        <Typography variant="subtitle1" color="text.primary">
          Dataset Access
        </Typography>
        <Typography variant="body2" color="text.secondary">
          {can.manage
            ? "You can manage access for this dataset."
            : can.view
              ? "You have read access to this dataset."
              : "You do not have permission to view this dataset."}
        </Typography>
        {!can.manage && ask.length > 0 && (
          <Typography variant="caption" color="text.secondary">
            Contact an administrator to request additional access.
          </Typography>
        )}
        {Array.isArray(view?.grants) && (
          <Typography variant="caption" color="text.secondary">
            {view.grants.length} active grant(s)
          </Typography>
        )}
      </Stack>
    </Box>
  );
}

AccessSection.propTypes = {
  datasetId: PropTypes.string,
};
