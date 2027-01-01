import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { pillText, pillTip, useChangesSummary } from "./whyEntry";

// "2 changes" beside Topics' live status: the two weeks' changes that moved a
// number, with a warning dot, and in its tooltip how many were detected. It
// opens What changed. Nothing while the count is not known, or when no change
// moved a number.

export default function ChangesPill({ projectId }) {
  const { summary } = useChangesSummary(projectId);
  const text = pillText(summary);
  if (!text) return null;
  return (
    <Tooltip title={pillTip(summary)} arrow describeChild>
      <Button
        component={RouterLink}
        to={paths.dashboard.insightsHub.whyList(projectId)}
        state={{ from: "topics" }}
        size="small"
        variant="outlined"
        color="inherit"
        data-testid="why-changes-pill"
        startIcon={
          <Box
            component="span"
            aria-hidden
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: "status.warning.solid",
            }}
          />
        }
        endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={11} />}
        sx={{
          color: "text.secondary",
          whiteSpace: "nowrap",
          "& .MuiButton-startIcon": { mr: 0.75 },
          "& .MuiButton-endIcon": { ml: 0.5 },
        }}
      >
        {text}
      </Button>
    </Tooltip>
  );
}

ChangesPill.propTypes = {
  projectId: PropTypes.string,
};
