import React, { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Button, Tooltip } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { WEEKLY_REVIEW, addTopicsWidget } from "./dashboardWidgetApi";

// "+ Add to dashboard" (org.js:205, explore.js:393-394): adds a Topics view
// to the workspace's Dashboards › Weekly AI review (E43), where it is drawn
// with the same Topics read.

export default function AddToDashboardButton({
  view,
  projectId = null,
  params = {},
  title = null,
}) {
  const navigate = useNavigate();
  const [pending, setPending] = useState(false);
  const add = async () => {
    if (pending) return;
    setPending(true);
    try {
      const added = await addTopicsWidget({ view, projectId, params });
      const where = `Dashboards › ${added?.dashboard_name || WEEKLY_REVIEW}`;
      enqueueSnackbar(
        title ? `Added to ${where}: “${title}”` : `Added to ${where}`,
        {
          variant: "success",
          action: added?.url
            ? () => (
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => navigate(added.url)}
                >
                  Open Dashboards
                </Button>
              )
            : undefined,
        },
      );
    } catch (error) {
      enqueueSnackbar(
        actionErrorMessage(error, {
          fallback: "Couldn't add this view to a dashboard.",
        }),
        { variant: "error" },
      );
    } finally {
      setPending(false);
    }
  };
  return (
    <Tooltip arrow title={`Adds this view to Dashboards › ${WEEKLY_REVIEW}`}>
      <span>
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          disabled={pending}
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
