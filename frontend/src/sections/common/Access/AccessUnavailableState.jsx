import React from "react";
import PropTypes from "prop-types";
import { Alert, Typography } from "@mui/material";

/**
 * Explicit unavailable permission state notice wired for `#8841`'s dataset
 * access UI so callers render an honest unavailable Alert instead of `null`.
 */
export default function AccessUnavailableAlert({
  title = "Access controls unavailable",
  description = "Dataset permissions could not be loaded for this instance. Actions remain restricted until access state is available.",
  testId = "access-section-unavailable",
}) {
  return (
    <Alert severity="warning" data-testid={testId} sx={{ mt: 2 }}>
      <Typography variant="s2" fontWeight="fontWeightSemiBold" component="div">
        {title}
      </Typography>
      <Typography variant="s3" color="text.secondary" component="div">
        {description}
      </Typography>
    </Alert>
  );
}

AccessUnavailableAlert.propTypes = {
  title: PropTypes.string,
  description: PropTypes.string,
  testId: PropTypes.string,
};
