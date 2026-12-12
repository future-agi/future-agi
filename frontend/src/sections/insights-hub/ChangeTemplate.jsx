import React from "react";
import { ButtonBase } from "@mui/material";
import { Link } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useFeatureAllowed, CAPABILITY } from "src/hooks/useCapabilities";
import { useWhyExplainerFlag } from "src/sections/topics/why/whyExplainerFlag";
import { useInsightsHub } from "./hubContext";

export default function ChangeTemplate() {
  const { inHub, hasReports, projectId } = useInsightsHub();
  const flag = useWhyExplainerFlag();
  const permission = useFeatureAllowed(CAPABILITY.INSIGHTS);
  if (
    !inHub ||
    !hasReports ||
    !projectId ||
    !flag.enabled ||
    !permission.allowed
  )
    return null;
  return (
    <ButtonBase
      component={Link}
      to={paths.dashboard.insightsHub.whyList(projectId) + "?new=1"}
      sx={{
        display: "flex",
        gap: 1.25,
        width: "100%",
        justifyContent: "flex-start",
        py: 1,
        px: 1,
        fontSize: 13,
        borderRadius: 1,
        color: "text.primary",
        "&:hover,&:focus-visible": { bgcolor: "action.hover" },
      }}
    >
      <Iconify
        icon="solar:graph-up-linear"
        width={16}
        sx={{ color: "text.secondary" }}
      />{" "}
      Why did a number change?
    </ButtonBase>
  );
}
