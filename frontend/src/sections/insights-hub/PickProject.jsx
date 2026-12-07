import React from "react";
import PropTypes from "prop-types";
import {
  Navigate,
  Link as RouterLink,
  useSearchParams,
} from "react-router-dom";
import { Button } from "@mui/material";
import { LoadingScreen } from "src/components/loading-screen";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import { paths } from "src/routes/paths";
import HubFrame from "./HubFrame";
import { HUB_TABS, hubTabsFor } from "./insightsHubLinks";
import { useTopicsTabEnabled } from "./topicsTabFlag";

// /dashboard/insights/{topics,ask,reports}: a tab with no project yet. The
// header's project picker opens the tab for the chosen project.
//
// ?state=loading|error|empty previews those states.
const PREVIEW_STATES = ["loading", "error", "empty"];

// Which page this is: loading, error, empty, or "pick" once projects load.
function usePickState() {
  const [searchParams] = useSearchParams();
  const preview = PREVIEW_STATES.includes(searchParams.get("state"))
    ? searchParams.get("state")
    : null;
  const projects = useObserveProjectList();

  let state = "pick";
  if (preview === "loading" || (!preview && projects.isLoading)) {
    state = "loading";
  } else if (preview === "error" || (!preview && projects.isError)) {
    state = "error";
  } else if (preview === "empty" || !projects.data?.length) {
    state = "empty";
  }
  return { state, projects };
}

function Content({ state, projects }) {
  if (state === "loading") {
    return (
      <LoadingScreen
        variant="orbit"
        sx={{ minHeight: "60vh", backgroundColor: "background.paper" }}
      />
    );
  }
  if (state === "error") {
    return (
      <ErrorState
        title="Could not load projects"
        onRetry={() => projects.refetch()}
      />
    );
  }
  if (state === "empty") {
    return (
      <EmptyState
        icon="solar:widget-linear"
        title="No projects yet"
        description="Send traces to an Observe project first."
        action={
          <Button
            component={RouterLink}
            to={paths.dashboard.observe}
            variant="contained"
            color="primary"
            size="small"
          >
            Go to Observe
          </Button>
        }
      />
    );
  }
  return <EmptyState icon="solar:widget-linear" title="Pick a project" />;
}

Content.propTypes = {
  state: PropTypes.oneOf(["loading", "error", "empty", "pick"]).isRequired,
  projects: PropTypes.shape({ refetch: PropTypes.func }).isRequired,
};

function PickFrame({ tab, topics }) {
  const { state, projects } = usePickState();
  // The first-visit strip waits for the list to load, and skips a workspace
  // with no projects.
  return (
    <HubFrame
      projectId={null}
      activeTab={tab}
      tabs={hubTabsFor(null, topics)}
      firstVisitStrip={state === "pick"}
    >
      <Content state={state} projects={projects} />
    </HubFrame>
  );
}

PickFrame.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  topics: PropTypes.bool.isRequired,
};

export default function PickProject({ tab }) {
  const topics = useTopicsTabEnabled();
  // With Topics off, its pick page is the hub's landing.
  if (tab === HUB_TABS.TOPICS && !topics) {
    return <Navigate to={paths.dashboard.insightsHub.root} replace />;
  }
  return <PickFrame tab={tab} topics={topics} />;
}

PickProject.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
};
