import React from "react";
import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";
import { useInsightsHubEnabled } from "./insightsHubFlag";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

const OPEN_TOPICS_TIP = "Open Insights › Topics for this project";

/**
 * "Open Topics" on an Observe page that works as it always has (Users,
 * Query): this project's Topics in the Insights hub, shown only while the hub
 * and Topics are on.
 */
export default function OpenTopicsButton({ projectId }) {
  const hub = useInsightsHubEnabled();
  const topics = useTopicsTabEnabled();
  if (!projectId || !hub || !topics) return null;
  return (
    <Tooltip arrow describeChild title={OPEN_TOPICS_TIP}>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        component={RouterLink}
        to={hubPath(projectId, HUB_TABS.TOPICS)}
        startIcon={<Iconify icon="solar:widget-4-linear" width={14} />}
        sx={{ flexShrink: 0 }}
      >
        Open Topics
      </Button>
    </Tooltip>
  );
}

OpenTopicsButton.propTypes = { projectId: PropTypes.string };
