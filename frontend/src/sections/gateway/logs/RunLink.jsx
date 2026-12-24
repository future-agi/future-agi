import React from "react";
import PropTypes from "prop-types";
import { Box, Link } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";
import { isGatewayPageHidden } from "../shell/page-status";
import { GATEWAY_MONO } from "../utils/fonts";

/**
 * With `label` ("Open run") the link reads that, not the id: a raw id is not
 * content (1122 ruling, A6), so the caller puts it behind a Copy reference
 * action. While the runs pages are hidden a labelled link renders nothing.
 *
 * A run id linked to its run page. Extra props go to the MUI Link. While the
 * runs pages are hidden (shell/page-status.js) the id is plain text: a link
 * would only bounce back to the logs.
 */
export default function RunLink({ runId, label, sx, ...other }) {
  if (isGatewayPageHidden("runs")) {
    if (label) return null;
    return (
      <Box
        component="span"
        sx={{ fontFamily: GATEWAY_MONO, ...sx }}
        title={runId}
        data-testid="run-id"
      >
        {runId}
      </Box>
    );
  }
  return (
    <Link
      color="text.link"
      underline="hover"
      component={RouterLink}
      to={paths.dashboard.gateway.runDetail(runId)}
      // Inside a clickable table row, open the run, not the row's drawer.
      onClick={(event) => event.stopPropagation()}
      sx={{ fontFamily: GATEWAY_MONO, ...sx }}
      // A column may cut a long id: the full id is on hover. A labelled link
      // keeps the id off screen.
      title={label ? undefined : runId}
      {...other}
    >
      {label || runId}
    </Link>
  );
}

RunLink.propTypes = {
  runId: PropTypes.string.isRequired,

  label: PropTypes.node,

  sx: PropTypes.object,
};
