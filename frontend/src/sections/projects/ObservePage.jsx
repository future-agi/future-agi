import React, {
  useMemo,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { LoadingScreen } from "src/components/loading-screen";
import { Box, Paper, useTheme, Alert, Button } from "@mui/material";
import { Outlet, useLocation, useNavigate, useParams } from "react-router";

import { useObserveHeader } from "../project/context/ObserveHeaderContext";
import { useUrlState } from "src/routes/hooks/use-url-state";

import ObserveHeader from "./ObserveHeader";
import {
  ObserveTabBar,
  ViewConfigModal,
  TabContextMenu,
} from "src/components/observe-tabs";
import { useTabStore, useTabStoreShallow } from "./LLMTracing/tabStore";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { ProjectDetailTracesContext } from "src/api/project/projectDetailTracesContext";
import { useQueryClient } from "@tanstack/react-query";
import {
  useGetSavedViews,
  useGetSavedView,
  savedViewsKey,
  classifySavedViewError,
  removeSavedViewFromCache,
} from "src/api/project/saved-views";
import ReplayDrawer from "./ReplayDrawer/ReplayDrawer";
import {
  resetReplaySessionsStore,
  resetSessionsGridStore,
} from "./SessionsView/ReplaySessions/store";
import { resetTraceGridStore, useLLMTracingStore } from "./LLMTracing/states";
import { resetTabStore } from "./LLMTracing/tabStore";
import { withLiveGridApi } from "src/utils/gridApi";
import { startObserveTabTimer } from "./LLMTracing/observeActionTimers";
import ResourceUnavailable from "src/sections/common/ResourceUnavailable/ResourceUnavailable";
import { getResourceUnavailableKind } from "src/sections/common/ResourceUnavailable/resourceUnavailableKind";
import { paths } from "src/routes/paths";
import TabErrorBoundary from "src/components/tab-error-boundary";
import { useIsObserveViewer } from "./utils/observeAccess";

// Map observe tab keys to route + URL params
const TAB_TO_ROUTE = {
  traces: { route: "llm-tracing", params: { selectedTab: "trace" } },
  sessions: { route: "sessions", params: {} },
  users: { route: "users", params: {} },
  query: { route: "query", params: {} },
  "score-analytics": { route: "score-analytics", params: {} },
  downloads: { route: "downloads", params: {} },
  insights: { route: "insights", params: {} },
};

const ObservePage = React.memo(() => {
  const { headerConfig, setActiveViewConfig } = useObserveHeader();
  const theme = useTheme();
  const location = useLocation();
  const navigate = useNavigate();
  const { observeId } = useParams();
  const isViewer = useIsObserveViewer();
  const currentRouteSegment = useMemo(() => {
    const segments = location.pathname.split("/").filter(Boolean);
    return segments[segments.length - 1] || "llm-tracing";
  }, [location.pathname]);
  const isTracingRoute =
    location.pathname.includes("/llm-tracing") ||
    (Boolean(observeId) && currentRouteSegment === observeId);
  const { data: projectDetail, error: projectDetailError } =
    useGetProjectDetails(observeId, true, false, {
      includeHasVoiceCalls: isTracingRoute,
    });
  const { data: savedViewsData } = useGetSavedViews(observeId);
  const queryClient = useQueryClient();

  // Tab store state for modals and context menu
  const {
    createModalOpen,
    editModalView,
    contextMenuAnchor,
    openEditModal,
    closeCreateModal,
    closeContextMenu,
    startRenaming,
  } = useTabStoreShallow((s) => ({
    createModalOpen: s.createModalOpen,
    editModalView: s.editModalView,
    contextMenuAnchor: s.contextMenuAnchor,
    openEditModal: s.openEditModal,
    closeCreateModal: s.closeCreateModal,
    closeContextMenu: s.closeContextMenu,
    startRenaming: s.startRenaming,
  }));

  // Active tab for the new tab system
  const [activeTab, setActiveTab] = useUrlState("tab", "traces");
  const linkedViewId = new URLSearchParams(location.search)
    .get("tab")
    ?.replace(/^view-/, "");
  const isNamedLink = new URLSearchParams(location.search)
    .get("tab")
    ?.startsWith("view-");
  const viewDetail = useGetSavedView(
    observeId,
    isNamedLink ? linkedViewId : null,
  );
  const [unavailableId, setUnavailableId] = useState(null);
  const unavailable =
    isNamedLink &&
    (unavailableId === linkedViewId ||
      (viewDetail.isError &&
        classifySavedViewError(viewDetail.error).kind ===
          "unavailable_record"));
  useEffect(() => {
    if (unavailable && unavailableId !== linkedViewId) {
      setUnavailableId(linkedViewId);
      lastHydratedTabRef.current = null;
      setHydratedTab(null);
      removeSavedViewFromCache(queryClient, linkedViewId);
      setActiveViewConfig(null);
      resetTabStore();
    }
  }, [
    unavailable,
    unavailableId,
    linkedViewId,
    queryClient,
    setActiveViewConfig,
  ]);

  // Derive active tab from URL on initial load / route changes
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const tab = params.get("tab");
    // Saved-view tabs own the `tab` key — don't overwrite with the route
    // default. Without this guard, a click on a sessions/users saved view
    // would land on the route, this effect would fire, and `tab=view-<id>`
    // would be replaced by `tab=sessions` (or `tab=users`), wiping the
    // active-view-id needed by Save view.
    if (tab && tab.startsWith("view-")) return;
    if (currentRouteSegment === "query") {
      setActiveTab("query");
    } else if (currentRouteSegment === "score-analytics") {
      setActiveTab("score-analytics");
    } else if (currentRouteSegment === "downloads") {
      setActiveTab("downloads");
    } else if (currentRouteSegment === "sessions") {
      setActiveTab("sessions");
    } else if (currentRouteSegment === "users") {
      setActiveTab("users");
    } else if (currentRouteSegment === "insights") {
      setActiveTab("insights");
    } else if (currentRouteSegment === "llm-tracing") {
      const selectedTab = params.get("selectedTab");
      if (selectedTab === "spans") {
        setActiveTab("spans");
      } else if (!tab || tab === "traces") {
        setActiveTab("traces");
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentRouteSegment]);

  // Hydrate activeViewConfig on hard-refresh / direct URL load. handleTabChange
  // sets it on click, but a page reload re-mounts with no in-memory state —
  // children read activeViewConfig for extraFilters, visibleColumns, etc.,
  // and without this all of those fall back to defaults until the user clicks
  // the tab again. Re-runs only when the URL tab key or the saved-views list
  // changes; the value for `tab=view-<id>` is stable across saved-views
  // refetches so we don't churn the apply effect on every mutation invalidate.
  const lastHydratedTabRef = useRef(null);
  const [hydratedTab, setHydratedTab] = useState(null);
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const tab = params.get("tab");
    if (!tab || !tab.startsWith("view-")) {
      lastHydratedTabRef.current = null;
      setHydratedTab(null);
      return;
    }
    if (lastHydratedTabRef.current === tab) return;
    const view = viewDetail.data;
    if (viewDetail.isPending || viewDetail.isError) return;
    if (!view?.config) return;
    if (view.id != null && String(view.id) !== linkedViewId) return;
    lastHydratedTabRef.current = tab;
    setHydratedTab(tab);
    setActiveViewConfig(view.config);
    const route =
      view.tab_type === "users" || view.tab_type === "user_detail"
        ? "users"
        : view.tab_type === "sessions"
          ? "sessions"
          : "llm-tracing";
    const selected = view.tab_type === "spans" ? "spans" : "trace";
    if (
      currentRouteSegment !== route ||
      (route === "llm-tracing" && params.get("selectedTab") !== selected)
    ) {
      const canonical = new URLSearchParams({ tab });
      if (route === "llm-tracing") canonical.set("selectedTab", selected);
      navigate(`/dashboard/observe/${observeId}/${route}?${canonical}`, {
        replace: true,
      });
    }
  }, [
    location.search,
    linkedViewId,
    viewDetail.data,
    viewDetail.isPending,
    viewDetail.isError,
    setActiveViewConfig,
    currentRouteSegment,
    navigate,
    observeId,
  ]);

  // Handle tab change from ObserveTabBar
  const handleTabChange = useCallback(
    (tabKey) => {
      // setActiveTab is redundant here: navigate() below updates the URL and
      // useUrlState's external-sync effect will update the state. Skipping
      // the explicit call saves one setSearchParams round and the
      // corresponding re-render cascade.

      // Set activeViewConfig from saved view data. Read from queryClient
      // directly rather than the `savedViewsData` closure, which can be stale
      // immediately after an optimistic cache write.
      let activeConfig = null;
      let viewTabType = "traces";
      if (tabKey.startsWith("view-")) {
        const viewId = tabKey.replace("view-", "");
        const cached = queryClient.getQueryData(savedViewsKey(observeId));
        const customViews = cached?.custom_views ?? [];
        const view = customViews.find((v) => v.id === viewId);
        activeConfig = view?.config || null;
        viewTabType = view?.tab_type ?? "traces";
      }

      let navTo = null;
      if (tabKey.startsWith("view-")) {
        const isUsersView =
          viewTabType === "users" || viewTabType === "user_detail";
        const isSessionsView = viewTabType === "sessions";
        let routeSegment = "llm-tracing";
        if (isUsersView) routeSegment = "users";
        else if (isSessionsView) routeSegment = "sessions";
        const basePath = `/dashboard/observe/${observeId}/${routeSegment}`;

        const params = new URLSearchParams();
        params.set("tab", tabKey);

        if (isUsersView) {
          // Users views keep their date in display.dateFilter (UsersView
          // getConfig; migration 0078 moved the legacy filters.dateFilter
          // there). Seed it with the tab so the list does not render, and
          // query, the default date between the switch and applyConfig.
          const userDateFilter =
            activeConfig?.display?.dateFilter ??
            activeConfig?.filters?.dateFilter;
          if (userDateFilter) {
            params.set("userDateFilter", JSON.stringify(userDateFilter));
          }
        } else if (isSessionsView) {
          // Sessions uses sessionFilter / sessionDateFilter URL keys.
          if (activeConfig?.filters) {
            params.set("sessionFilter", JSON.stringify(activeConfig.filters));
          }
          if (activeConfig?.display?.dateFilter) {
            params.set(
              "sessionDateFilter",
              JSON.stringify(activeConfig.display.dateFilter),
            );
          }
        } else {
          // Trace / Span views — pick URL keys that match LLMTracingView's
          // useLLMTracingFilters registrations.
          const isSpans = viewTabType === "spans";
          const selectedTabValue = isSpans ? "spans" : "trace";
          const primaryFilterKey = isSpans
            ? "primarySpanFilter"
            : "primaryTraceFilter";
          const primaryDateKey = isSpans
            ? "primarySpanDateFilter"
            : "primaryTraceDateFilter";
          const compareFilterKey = isSpans
            ? "compareSpansFilter"
            : "compareTraceFilter";
          const compareDateKey = isSpans
            ? "compareSpansDateFilter"
            : "compareTraceDateFilter";

          params.set("selectedTab", selectedTabValue);
          if (activeConfig?.filters) {
            params.set(primaryFilterKey, JSON.stringify(activeConfig.filters));
          }
          if (activeConfig?.display?.dateFilter) {
            params.set(
              primaryDateKey,
              JSON.stringify(activeConfig.display.dateFilter),
            );
          }
          if (activeConfig?.compare_filters) {
            params.set(
              compareFilterKey,
              JSON.stringify(activeConfig.compare_filters),
            );
          }
          if (activeConfig?.compare_date_filter) {
            params.set(
              compareDateKey,
              JSON.stringify(activeConfig.compare_date_filter),
            );
          }
        }

        navTo = `${basePath}?${params.toString()}`;
      } else {
        const config = TAB_TO_ROUTE[tabKey];
        if (config) {
          const basePath = `/dashboard/observe/${observeId}/${config.route}`;
          const params = new URLSearchParams();
          params.set("tab", tabKey);
          Object.entries(config.params).forEach(([k, v]) => params.set(k, v));
          navTo = `${basePath}?${params.toString()}`;
        }
      }

      // Set config + navigate together so React batches them into one render — a
      // deferred config set left the URL naming a view while config was null.
      if (navTo && tabKey !== activeTab) {
        if (tabKey.startsWith("view-")) {
          startObserveTabTimer("saved_view", viewTabType);
        } else {
          startObserveTabTimer(tabKey);
        }
      }
      setActiveViewConfig(activeConfig);
      if (navTo) navigate(navTo, { replace: true });
    },
    [observeId, navigate, queryClient, setActiveViewConfig, activeTab],
  );

  // Memoized styles
  const containerStyles = useMemo(
    () => ({
      display: "flex",
      flexDirection: "column",
      height: "100vh",
      backgroundColor: "background.paper",
    }),
    [],
  );

  const headerPaperStyles = useMemo(
    () => ({
      paddingX: theme.spacing(2),
      paddingTop: theme.spacing(2),
      borderRadius: 0,
      boxShadow: "none",
      backgroundColor: "background.paper",
      flexShrink: 0,
    }),
    [theme],
  );

  const tabsPaperStyles = useMemo(
    () => ({
      paddingX: theme.spacing(2),
      paddingTop: theme.spacing(0.5),
      paddingBottom: theme.spacing(0.5),
      boxShadow: "none",
      backgroundColor: "background.paper",
      flexShrink: 0,
    }),
    [theme],
  );

  const contentStyles = useMemo(
    () => ({
      flex: 1,
      overflow: "auto",
      backgroundColor: "background.paper",
    }),
    [],
  );

  useEffect(() => {
    return () => {
      resetReplaySessionsStore();
      resetSessionsGridStore();
      resetTraceGridStore();
      const tracing = useLLMTracingStore.getState();
      tracing.resetStates();
      tracing.initUrlState_traceDetailDrawerOpen();
      tracing.initUrlState_spanDetailDrawerOpen();
      resetTabStore();
      setActiveViewConfig(null);
      withLiveGridApi(headerConfig?.gridApi, (api) => api.deselectAll?.());
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [observeId]);

  if (!observeId) {
    return (
      <Box sx={{ p: 3, backgroundColor: "background.paper" }}>
        <Alert severity="error">
          Invalid observe ID. Please check the URL and try again.
        </Alert>
      </Box>
    );
  }

  // The legacy 400 can also mean a transient failure. Keep cached content in
  // that case, but honor a definitive refusal even after a successful load.
  const projectUnavailableKind = getResourceUnavailableKind(
    projectDetailError,
    {
      acceptLegacy400: !projectDetail,
    },
  );
  if (projectUnavailableKind) {
    return (
      <Box sx={containerStyles}>
        <ResourceUnavailable
          kind={projectUnavailableKind}
          resourceLabel="project"
          backTo={paths.dashboard.observe}
          backLabel="Back to Observe"
        />
      </Box>
    );
  }

  return (
    <Box sx={containerStyles}>
      {/* Header Section */}
      <Paper sx={headerPaperStyles}>
        <ProjectDetailTracesContext.Provider value={isTracingRoute}>
          <ObserveHeader
            text={headerConfig.text}
            filterTrace={headerConfig.filterTrace}
            filterSpan={headerConfig.filterSpan}
            selectedTab={headerConfig.selectedTab}
            filterSession={headerConfig.filterSession}
            filterUsers={headerConfig.filterUsers}
            searchUsers={headerConfig.searchUsers}
            sortUsers={headerConfig.sortUsers}
            refreshData={headerConfig.refreshData}
            resetFilters={headerConfig.resetFilters}
          />
        </ProjectDetailTracesContext.Provider>
      </Paper>

      {/* Tabs Section */}
      <Paper sx={tabsPaperStyles}>
        <ObserveTabBar
          projectId={observeId}
          activeTab={activeTab}
          onTabChange={handleTabChange}
          projectSource={projectDetail?.source}
          projectName={projectDetail?.name}
          // The Ask page (Instant eval) has no list config to save as a view.
          canSaveView={currentRouteSegment !== "ask" && !isViewer}
          canManageViews={!isViewer}
        />
      </Paper>

      {/* Filter chips slot — FilterChips portals here */}
      <Box
        id="observe-filter-chips-slot"
        sx={{ px: 2, flexShrink: 0, bgcolor: "background.paper" }}
      />

      {/* Content Section */}
      <Box sx={contentStyles}>
        {isNamedLink && (unavailable || viewDetail.isError) ? (
          <Box role="alert" sx={{ p: 6, textAlign: "center" }}>
            <Box sx={{ fontWeight: 600, mb: 1 }}>
              {unavailable
                ? "This view is unavailable"
                : "Could not load this view"}
            </Box>
            <Box sx={{ color: "text.secondary", mb: 2 }}>
              {unavailable
                ? "It may have been deleted, made private, or belong to a different project."
                : "Please retry. Your connection may be unavailable."}
            </Box>
            <Button
              onClick={() => {
                setUnavailableId(null);
                viewDetail.refetch();
              }}
            >
              Retry
            </Button>
            <Button
              variant="contained"
              onClick={() => handleTabChange("traces")}
            >
              Go to traces
            </Button>
          </Box>
        ) : isNamedLink &&
          (!viewDetail.data || hydratedTab !== `view-${linkedViewId}`) ? (
          <LoadingScreen
            variant="orbit"
            sx={{ minHeight: "60vh", backgroundColor: "background.paper" }}
          />
        ) : (
          <TabErrorBoundary resetKey={currentRouteSegment}>
            <ProjectDetailTracesContext.Provider value={isTracingRoute}>
              <Outlet />
            </ProjectDetailTracesContext.Provider>
          </TabErrorBoundary>
        )}
      </Box>
      <ReplayDrawer
        gridApi={headerConfig?.gridApi}
        activeRoute={currentRouteSegment}
        projectDetail={projectDetail}
      />

      {/* View config modal (create / edit) */}
      <ViewConfigModal
        open={createModalOpen}
        onClose={closeCreateModal}
        mode={editModalView ? "edit" : "create"}
        initialValues={editModalView}
        projectName={projectDetail?.name}
        isActiveView={activeTab === `view-${editModalView?.id}`}
        projectId={observeId}
        onSuccess={(newView) => {
          if (newView?.id) {
            if (newView.config !== undefined) {
              setActiveViewConfig(newView.config);
            }
            handleTabChange(`view-${newView.id}`);
          }
        }}
      />

      {/* Tab context menu (right-click on custom view tabs) */}
      {contextMenuAnchor && !isViewer && (
        <TabContextMenu
          anchorPosition={contextMenuAnchor}
          view={
            savedViewsData?.custom_views?.find(
              (v) => v.id === contextMenuAnchor.viewId,
            ) ?? null
          }
          projectId={observeId}
          projectName={projectDetail?.name}
          activeTab={activeTab}
          isDirty={useTabStore.getState().isDirty}
          onClose={closeContextMenu}
          onEdit={openEditModal}
          onRename={startRenaming}
          onTabChange={handleTabChange}
        />
      )}
    </Box>
  );
});

ObservePage.displayName = "ObservePage";

export default ObservePage;
