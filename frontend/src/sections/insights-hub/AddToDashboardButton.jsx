import React from "react";
import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { WEEKLY_REVIEW } from "./dashboardWidgetApi";
import useAddTopicsWidget from "./useAddTopicsWidget";

// "+ Add to dashboard" (org.js:205, explore.js:393-394): adds a Topics view
// to the workspace's Dashboards › Weekly AI review (E43), where it is drawn
// with the same Topics read.

export default function AddToDashboardButton({
  view,
  projectId = null,
  params = {},
  title = null,
}) {
  const { add, pending, canAdd, reason } = useAddTopicsWidget({
    view,
    projectId,
    params,
    title,
  });
  return (
    <Tooltip
      arrow
      title={
        canAdd ? `Adds this view to Dashboards › ${WEEKLY_REVIEW}` : reason
      }
    >
      <span>
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          disabled={pending || !canAdd}
          onClick={add}
          startIcon={<Iconify icon="solar:add-square-linear" width={13} />}
        >
          Add to dashboard
        </Button>
      </span>
    </Tooltip>
  );
}

AddToDashboardButton.propTypes = {
  // E43's view: "org_overview", "map" or "explore:<view>".
  view: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  params: PropTypes.object,
  // The view's title, named in the message ("What moved this week").
  title: PropTypes.string,
};
