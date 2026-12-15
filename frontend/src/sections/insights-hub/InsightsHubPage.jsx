import React, { useEffect } from "react";
import {
  Navigate,
  Outlet,
  useLocation,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import ErrorState from "src/components/error-state";
import TabErrorBoundary from "src/components/tab-error-boundary";
import { useGetProjectDetails } from "src/api/project/project-detail";
import ResourceUnavailable from "src/sections/common/ResourceUnavailable/ResourceUnavailable";
import { getResourceUnavailableKind } from "src/sections/common/ResourceUnavailable/resourceUnavailableKind";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import HubFrame from "./HubFrame";
import { forgetProject, rememberProject } from "./hubContext";
import {
  HUB_TABS,
  defaultHubTab,
  hubPath,
  hubTabsFor,
  isHubTab,
} from "./insightsHubLinks";

// /dashboard/insights/:observeId/{ask,reports}: one project's hub. It owns
// the project check that ObservePage does for the Observe pages, so a bad or
// deleted project in a link never mounts Ask or Reports.
//
// ?state=loading|error previews those states. There is no "empty" preview
// here: one project's hub has no empty state (the pick pages have one). A
// page below a tab (reports/why/:explanationId) previews its own states, so
// the hub leaves ?state= to it.

const Loader = () => (
  <LoadingScreen
    variant="orbit"
    sx={{ minHeight: "60vh", backgroundColor: "background.paper" }}
  />
);

export default function InsightsHubPage() {
  const { observeId } = useParams();
  const { pathname, search } = useLocation();
  const [searchParams] = useSearchParams();
  const { currentWorkspaceId } = useWorkspace();
  const {
    data: project,
    error,
    isError,
    refetch,
  } = useGetProjectDetails(observeId, Boolean(observeId));

  // The legacy 400 can also mean a transient failure: keep cached content
  // then, but honour a definitive refusal even after a successful load.
  const unavailable = getResourceUnavailableKind(error, {
    acceptLegacy400: !project,
  });
  // The tab is the segment after the project, also on a page below a tab,
  // whose tab stays underlined.
  const [, segment, ...below] = pathname
    .slice(paths.dashboard.insightsHub.root.length + 1)
    .replace(/\/$/, "")
    .split("/");
  const requestedTab = isHubTab(segment) ? segment : null;
  const subPage = Boolean(requestedTab) && below.length > 0;
  const preview = subPage ? null : searchParams.get("state");
  const source = project?.source;
  const tabs = hubTabsFor(source);

  useEffect(() => {
    if (project && !unavailable) rememberProject(currentWorkspaceId, observeId);
  }, [project, unavailable, currentWorkspaceId, observeId]);
  useEffect(() => {
    if (unavailable) forgetProject(currentWorkspaceId, observeId);
  }, [unavailable, currentWorkspaceId, observeId]);

  const frame = (activeTab, content, trackView = false) => (
    <HubFrame
      projectId={observeId}
      activeTab={activeTab}
      tabs={tabs}
      trackView={trackView}
      subPage={subPage}
    >
      {content}
    </HubFrame>
  );
  const shownTab = requestedTab ?? HUB_TABS.REPORTS;

  if (preview === "loading") return frame(shownTab, <Loader />);
  if (preview === "error") {
    return frame(
      shownTab,
      <ErrorState title="Could not load this project" onRetry={refetch} />,
    );
  }
  if (unavailable) {
    return frame(
      shownTab,
      <ResourceUnavailable
        kind={unavailable}
        resourceLabel="project"
        backTo={hubPath(null, shownTab)}
        backLabel="Back to Insights"
      />,
    );
  }
  if (isError && !project) {
    return frame(
      shownTab,
      <ErrorState title="Could not load this project" onRetry={refetch} />,
    );
  }
  if (!project) return frame(shownTab, <Loader />);

  // A link with no tab, or to a tab this project does not have (Reports on
  // a voice project), opens the project's default tab with its query string.
  if (!requestedTab || !tabs.includes(requestedTab)) {
    return (
      <Navigate
        to={{ pathname: hubPath(observeId, defaultHubTab(source)), search }}
        replace
      />
    );
  }

  // The picker can change the project in place, with its details cached, so
  // the boundary resets on a project change as well as a tab change (or a
  // move between a tab and a page below it).
  return frame(
    requestedTab,
    <TabErrorBoundary
      resetKey={[observeId, requestedTab, ...below].join(":")}
      logMessage="Insights hub tab render failed"
    >
      <Outlet />
    </TabErrorBoundary>,
    true,
  );
}
