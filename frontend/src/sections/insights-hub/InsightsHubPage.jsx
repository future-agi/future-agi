import React, { useContext, useEffect } from "react";
import {
  Navigate,
  Outlet,
  useLocation,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { QueryClientContext } from "@tanstack/react-query";
import { LoadingScreen } from "src/components/loading-screen";
import ErrorState from "src/components/error-state";
import TabErrorBoundary from "src/components/tab-error-boundary";
import { useGetProjectDetails } from "src/api/project/project-detail";
import ResourceUnavailable from "src/sections/common/ResourceUnavailable/ResourceUnavailable";
import {
  RESOURCE_NOT_FOUND,
  getResourceUnavailableKind,
} from "src/sections/common/ResourceUnavailable/resourceUnavailableKind";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { paths } from "src/routes/paths";
import HubFrame from "./HubFrame";
import {
  carriedFrom,
  keepLiveCohorts,
  liveCohortsFor,
} from "../topics/explore/live/liveCohort";
import {
  forgetProject,
  readRememberedProject,
  rememberProject,
} from "./hubContext";
import { useTopicsTabFlag } from "src/sections/topics/topicsTabFlag";
import { useEarlyTopicRead } from "src/sections/topics/explore/topic/earlyTopicRead";
import { useEarlyMapRead } from "src/sections/topics/explore/live/earlyMapRead";
import { useEarlyOverviewRead } from "src/sections/topics/explore/live/earlyOverviewRead";
import { prefetchWhyLink } from "src/sections/topics/why/whyPrefetch";
import { useEarlyReportsRead } from "src/sections/projects/Insights/insightsPrefetch";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import {
  HUB_TABS,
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

// A project's id, as the server makes them.
const PROJECT_ID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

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
  // The tab is the segment after the project, also on a page below a tab (a
  // topic under Topics, an explanation under Reports), whose tab stays
  // underlined.
  const [, segment, ...below] = pathname
    .slice(paths.dashboard.insightsHub.root.length + 1)
    .replace(/\/$/, "")
    .split("/");
  const subPage = isHubTab(segment) && below.length > 0;
  const preview = subPage ? null : searchParams.get("state");
  // The early reads below are Insights data: they start only once the
  // organization is known to have Insights, never before that check (nor
  // without the licence), as the tabs' own gates read them.
  const insights = useFeatureAllowed(CAPABILITY.INSIGHTS);
  const { currentWorkspaceId } = useWorkspace();
  const {
    data: project,
    error,
    isError,
    refetch,
    // The page says itself when the project can't be read (its
    // unavailable page), so no app-wide toast repeats it.
  } = useGetProjectDetails(observeId, Boolean(observeId), false, {
    errorHandled: true,
  });
  // And only for a project that can be shown: once its check has passed,
  // or while it runs for the project this browser last opened here (a
  // returning link stays fast). A link to an unknown, deleted or someone
  // else's project waits for the check, so its unavailable page reads no
  // Topics, map or Reports data.
  const knownProject =
    !error &&
    (Boolean(project) ||
      readRememberedProject(currentWorkspaceId) === observeId);
  const licensed = insights.allowed && !insights.isLoading && knownProject;
  // A topic page (topics/<lens>/<id>) starts its read now, beside the
  // project's details, not once they and the page's code have loaded.
  const topicId =
    licensed && segment === HUB_TABS.TOPICS && below.length === 2
      ? below[1]
      : null;
  useEarlyTopicRead(
    observeId,
    topicId,
    searchParams,
    topicId ? below[0] : null,
  );
  // The full map (topics?view=map) starts its read now too.
  useEarlyMapRead(
    observeId,
    licensed && segment === HUB_TABS.TOPICS && below.length === 0,
    searchParams,
  );
  // And the Topics landing: its settings, list and cards.
  useEarlyOverviewRead(
    observeId,
    licensed && segment === HUB_TABS.TOPICS && below.length === 0,
    searchParams,
  );
  // And Reports: its list, open report and run.
  useEarlyReportsRead(
    observeId,
    licensed && segment === HUB_TABS.REPORTS && below.length === 0 && !preview,
    searchParams,
  );
  const { user } = useSafeAuthContext();
  // The app's cache, when there is one (a page rendered on its own may have
  // none).
  const queryClient = useContext(QueryClientContext);
  // A link to one explanation: its page's code and its read start beside
  // the project check below instead of after it. A preview of the page's
  // own states reads nothing.
  const pagePreview = subPage ? searchParams.get("state") : null;
  useEffect(() => {
    if (licensed && !pagePreview) prefetchWhyLink(queryClient, pathname);
  }, [queryClient, pathname, pagePreview, licensed]);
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
    return liveCohortsFor(
      observeId,
      currentWorkspaceId,
      user?.id,
      carriedFrom(shown.current, scope),
    );
  }, [observeId, currentWorkspaceId, user?.id]);
  // Left for another page and come back to, it has them still.
  useEffect(() => keepLiveCohorts(liveCohorts), [liveCohorts]);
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
  // The legacy 400 can also mean a transient failure: keep cached content
  // then, but honour a definitive refusal even after a successful load. A
  // 400 for an id that is no project id at all (a mistyped link) is final
  // too: no retry can find it.
  const malformedLink =
    !project &&
    Number(error?.statusCode ?? error?.response?.status) === 400 &&
    !PROJECT_ID.test(String(observeId ?? ""));
  const unavailable = malformedLink
    ? RESOURCE_NOT_FOUND
    : getResourceUnavailableKind(error, { acceptLegacy400: !project });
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
  // A project that can't be shown offers no Auto refresh.
  const frame = (activeTab, content, trackView = false, gone = false) => (
    <HubFrame
      projectId={observeId}
      projectSource={source}
      activeTab={activeTab}
      tabs={tabs}
      trackView={trackView}
      firstVisitStrip={trackView}
      autoRefresh={!gone}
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
  // Once the project has loaded, Ask and Reports preview their own loading
  // and error states (their rail's skeleton, their error panel); the hub's
  // stand in for Topics and while the project loads.
  const tabPreviews =
    Boolean(project) &&
    (requestedTab === HUB_TABS.ASK || requestedTab === HUB_TABS.REPORTS);
  if (preview === "loading" && !tabPreviews) return frame(shownTab, <Loader />);
  if (preview === "error" && !tabPreviews) {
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
        // Not "Back to Insights", which would read as the tab of that name.
        backLabel="Back to the Insights hub"
      />,
      false,
      true,
    );
  }
  if (isError && !project) {
    return frame(
      shownTab,
      <ErrorState title="Could not load this project" onRetry={refetch} />,
      false,
      true,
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
  // An explanation is a Reports page, so Reports stays underlined whichever
  // tab it was opened from (the design's "the tab underline is on
  // Insights"); where it came from shows only in its first crumb.
  return frame(
    requestedTab,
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
