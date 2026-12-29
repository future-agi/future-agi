import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { WEEKLY_REVIEW, addTopicsWidget } from "./dashboardWidgetApi";

// Said on a disabled Add to dashboard: the server refuses Viewers the write.
export const VIEWER_CANT_ADD_TO_DASHBOARD =
  "Viewers can't add views to a dashboard.";

/**
 * Adds a Topics view to the workspace's Dashboards › Weekly AI review, with
 * its toasts. A Viewer can't add: `reason` says why.
 */
export default function useAddTopicsWidget({
  view,
  projectId = null,
  params = {},
  title = null,
}) {
  const navigate = useNavigate();
  const canAdd = useCanStartRuns();
  const [pending, setPending] = useState(false);
  const add = async () => {
    if (pending || !canAdd) return;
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
  return {
    add,
    pending,
    canAdd,
    reason: canAdd ? null : VIEWER_CANT_ADD_TO_DASHBOARD,
  };
}
