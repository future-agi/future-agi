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
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { paths } from "src/routes/paths";
import HubFrame from "./HubFrame";
import {
  carriedFrom,
  createLiveCohorts,
} from "../topics/explore/live/liveCohort";
import { forgetProject, rememberProject } from "./hubContext";
import { useTopicsTabFlag } from "src/sections/topics/topicsTabFlag";
import {
  defaultHubTab,
  hubPath,
  hubTabsFor,
  isHubTab,
} from "./insightsHubLinks";

// /dashboard/insights/:observeId/{topics,ask,reports}: one project's hub. It
// owns the project check that ObservePage does for the Observe pages, so a
// bad or deleted project in a link never mounts a tab.
//
// ?state=loading|error previews those states. ?state=empty reaches the tab,
// which previews its own first-visit state. A page below a tab (a topic page,
// reports/why/:explanationId) previews its own states once the project and
// tab checks below pass, so the hub leaves ?state= to it.

const Loader = () => (
  <LoadingScreen
    variant="orbit"
    sx={{ minHeight: "60vh", backgroundColor: "background.paper" }}
  />
);

export default function InsightsHubPage() {
  const { observeId } = useParams();
  const { pathname, search, state } = useLocation();
  const [searchParams] = useSearchParams();
  // The tab is the segment after the project, also on a page below a tab (a
  // topic under Topics, an explanation under Reports), whose tab stays
  // underlined.
  const [, segment, ...below] = pathname
    .slice(paths.dashboard.insightsHub.root.length + 1)
    .replace(/\/$/, "")
    .split("/");
  const subPage = isHubTab(segment) && below.length > 0;
  const preview = subPage ? null : searchParams.get("state");
  const { currentWorkspaceId } = useWorkspace();
  const { user } = useSafeAuthContext();
  // What the page showed last render: a switch to another project carries
  // its Topics filters along (in memory), and Topics keeps those the new
  // project has.
  const shown = React.useRef(null);
  const liveCohorts = React.useMemo(() => {
    const scope = {
      projectId: observeId,
      workspaceId: currentWorkspaceId,
      userId: user?.id,
    };
    return createLiveCohorts(
      observeId,
      currentWorkspaceId,
      user?.id,
      carriedFrom(shown.current, scope),
    );
  }, [observeId, currentWorkspaceId, user?.id]);
  const cohort = searchParams.get("cohort");
  useEffect(() => {
    shown.current = {
      projectId: observeId,
      workspaceId: currentWorkspaceId,
      userId: user?.id,
      store: liveCohorts,
      cohort,
    };
  });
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
  const requestedTab = isHubTab(segment) ? segment : null;
  const source = project?.source;
  const { enabled: topics, ready: topicsKnown } = useTopicsTabFlag();
  const tabs = hubTabsFor(source, topics);

  useEffect(() => {
    if (project && !unavailable) rememberProject(currentWorkspaceId, observeId);
  }, [project, unavailable, currentWorkspaceId, observeId]);
  useEffect(() => {
    if (unavailable) forgetProject(currentWorkspaceId, observeId);
  }, [unavailable, currentWorkspaceId, observeId]);

  // A tab that can show counts as a view and may show the first-visit strip.
  const frame = (activeTab, content, trackView = false) => (
    <HubFrame
      projectId={observeId}
      projectSource={source}
      activeTab={activeTab}
      tabs={tabs}
      trackView={trackView}
      firstVisitStrip={trackView}
    >
      {content}
    </HubFrame>
  );
  // While the project loads (or fails), the frame shows the requested tab if
  // the tab row has it, so one tab is always highlighted.
  const shownTab =
    requestedTab && tabs.includes(requestedTab)
      ? requestedTab
      : defaultHubTab(source, topics);

  if (!topicsKnown && (!requestedTab || requestedTab === "topics"))
    return <Loader />;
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

  // A link with no tab, or to a tab the hub does not show (Topics with its
  // flag off), opens the project's default tab with its query string.
  if (!requestedTab || !tabs.includes(requestedTab)) {
    return (
      <Navigate
        to={{
          pathname: hubPath(observeId, defaultHubTab(source, topics)),
          search,
        }}
        replace
      />
    );
  }

  // The picker can change the project in place, with its details cached, so
  // the boundary resets on a project change as well as a tab change (or a
  // move between a tab and a page below it).
  // The prototype highlights the entry tab on an investigation.
  const origin =
    below[0] === "why" && tabs.includes(state?.from)
      ? state.from
      : requestedTab;
  return frame(
    origin,
    <TabErrorBoundary
      resetKey={[observeId, requestedTab, ...below].join(":")}
      logMessage="Insights hub tab render failed"
    >
      {/* A page below a tab names the project from here. */}
      <Outlet context={{ project, liveCohorts }} />
    </TabErrorBoundary>,
    true,
  );
}
