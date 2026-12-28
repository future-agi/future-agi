import React from "react";
import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { LAST_DAYS } from "./whatChanged";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import Iconify from "src/components/iconify";

// Only an accessible Observe project with Reports can resolve a Why link.
// Shared issues never mount this component. The normal Observe page already
// reads the same cached project detail.
function ProjectLink({ projectId, origin, children }) {
  const access = useFeatureAllowed(CAPABILITY.INSIGHTS);
  const granted = access.allowed && !access.isError && !access.isLoading;
  const project = useGetProjectDetails(projectId, Boolean(granted));
  if (
    !granted ||
    !project.data ||
    project.isError ||
    String(project.data.id) !== projectId ||
    project.data.source === "simulator"
  )
    return null;
  if (children) return children;

  const scope =
    origin === "error-feed"
      ? `All project changes of the ${LAST_DAYS}, beyond this issue.`
      : `All project changes of the ${LAST_DAYS}. View filters do not apply.`;
  return (
    <Tooltip title={scope} describeChild>
      <Button
        component={RouterLink}
        to={paths.dashboard.insightsHub.whyList(projectId)}
        state={{ from: origin, sourceProjectId: projectId }}
        color="inherit"
        size="small"
        aria-description={scope}
        startIcon={<Iconify icon="solar:graph-up-linear" width={14} />}
        sx={{ whiteSpace: "nowrap", flexShrink: 0 }}
      >
        Project changes
      </Button>
    </Tooltip>
  );
}

ProjectLink.propTypes = {
  projectId: PropTypes.string.isRequired,
  origin: PropTypes.oneOf(["observe", "error-feed", "observe-graph"])
    .isRequired,
  children: PropTypes.node,
};

export default function ProjectChangesLink(props) {
  const { enabled } = useWhyExplainerFlag();
  const hub = useInsightsHubEnabled();
  return hub && enabled && props.projectId ? <ProjectLink {...props} /> : null;
}

ProjectChangesLink.propTypes = ProjectLink.propTypes;
