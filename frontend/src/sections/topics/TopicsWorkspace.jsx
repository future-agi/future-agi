import React, { useEffect, useMemo, useState, useRef } from "react";
import { Helmet } from "react-helmet-async";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useParams,
  Outlet,
} from "react-router-dom";
import {
  Autocomplete,
  Box,
  ButtonBase,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  useMediaQuery,
} from "@mui/material";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { LoadingScreen } from "src/components/loading-screen";
import ErrorState from "src/components/error-state";
import EmptyState from "src/components/empty-state";
import PageHeader from "src/components/page-header";
import Iconify from "src/components/iconify";
import TabErrorBoundary from "src/components/tab-error-boundary";
import ResourceUnavailable from "src/sections/common/ResourceUnavailable/ResourceUnavailable";
import { getResourceUnavailableKind } from "src/sections/common/ResourceUnavailable/resourceUnavailableKind";
import { paths } from "src/routes/paths";
import { INSIGHTS_REPLAY_BLOCK_PROPS } from "src/utils/insights-telemetry";
import InsightsReplayScope from "src/components/insights-replay-scope";
import {
  FalconIcon,
  useOpenFalconAI,
} from "src/sections/falcon-ai/components/FalconAIFab";
import { createLiveCohorts } from "./explore/live/liveCohort";
import { TopicsContext, forgetProject, rememberProject } from "./topicsContext";
import { useTopicsExploreEnabled } from "./topicsExploreFlag";
import { useWhyExplainerFlag } from "./why/whyExplainerFlag";

function ProjectPicker() {
  const { observeId } = useParams();
  const projects = useObserveProjectList();
  const navigate = useNavigate();
  const options = projects.data ?? [];
  return (
    <Autocomplete
      size="small"
      options={options}
      value={options.find((p) => p.value === observeId) ?? null}
      disableClearable
      autoHighlight
      disabled={projects.isLoading}
      isOptionEqualToValue={(a, b) => a.value === b.value}
      getOptionLabel={(p) => p.label}
      noOptionsText={
        projects.isError ? "Could not load projects" : "No matching project"
      }
      renderOption={({ key, ...props }, p) => (
        <li {...props} key={p.value}>
          {p.label}
        </li>
      )}
      onChange={(_, p) => {
        if (p && p.value !== observeId)
          navigate(paths.dashboard.topics.overview(p.value));
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          placeholder="Select project"
          inputProps={{ ...params.inputProps, "aria-label": "Project" }}
        />
      )}
      sx={{
        width: { xs: "min(48vw,210px)", sm: 224 },
        "& .MuiInputBase-root": { minHeight: 30 },
      }}
    />
  );
}

function TopicsNavigation() {
  const { observeId, lens } = useParams();
  const { pathname, search } = useLocation();
  const { enabled: changes } = useWhyExplainerFlag();
  const explore = useTopicsExploreEnabled();
  const overview = paths.dashboard.topics.overview(observeId);
  const list = paths.dashboard.topics.whyList(observeId);
  const params = new URLSearchParams(search);
  const onChanges = pathname === list || pathname.startsWith(list + "/");
  const onMap = explore && !onChanges && params.get("view") === "map";
  // Keep scope in memory for this project only. No filter values go into
  // an investigation link or across a project or workspace switch.
  const lastScope = useRef("");
  useEffect(() => {
    if (pathname === overview) lastScope.current = search;
  }, [pathname, overview, search]);
  const scope = new URLSearchParams(
    pathname === overview ? search : lastScope.current,
  );
  if (lens && !lastScope.current) {
    scope.set("lens", lens);
    for (const k of [
      "source",
      "cohort",
      "measure",
      "start",
      "end",
      "compare",
      "basic",
    ])
      if (params.has(k)) scope.set(k, params.get(k));
  }
  if (scope.get("view") === "map") scope.delete("view");
  const tabs = [
    [
      "Overview",
      "solar:widget-4-linear",
      !onMap && !onChanges,
      overview + (scope.size ? "?" + scope : ""),
    ],
  ];
  if (explore) {
    scope.set("view", "map");
    scope.delete("split");
    tabs.push(["Map", "solar:map-linear", onMap, overview + "?" + scope]);
  }
  if (changes) tabs.push(["Changes", "solar:graph-up-linear", onChanges, list]);
  return (
    <Stack
      direction="row"
      component="nav"
      aria-label="Topics views"
      sx={{ flex: 1, minWidth: 0, overflowX: "auto", gap: { xs: 0, sm: 1 } }}
    >
      {tabs.map(([label, icon, active, to]) => (
        <ButtonBase
          key={label}
          component={RouterLink}
          to={to}
          aria-current={active ? "page" : undefined}
          sx={{
            height: 36,
            gap: 0.75,
            px: { xs: 0.75, sm: 1.25 },
            flexShrink: 0,
            fontSize: 13,
            fontWeight: active ? 600 : 500,
            borderBottom: "2px solid",
            borderColor: active ? "primary.main" : "transparent",
            color: active ? "text.primary" : "text.secondary",
            "&:hover": { bgcolor: "action.hover" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: -2,
            },
          }}
        >
          <Iconify icon={icon} width={16} />
          {label}
        </ButtonBase>
      ))}
    </Stack>
  );
}

export default function TopicsWorkspace() {
  const { observeId } = useParams();
  const { currentWorkspaceId } = useWorkspace();
  const { user } = useSafeAuthContext();
  const { pathname, search } = useLocation();
  const scope = [currentWorkspaceId, user?.id, observeId].join(":");
  const desktop = useMediaQuery("(min-width:1040px)");
  const openAssistant = useOpenFalconAI();
  const [scopeActions, setScopeActions] = useState(null);
  const [sourceActions, setSourceActions] = useState(null);
  const context = useMemo(
    () => ({
      inTopics: true,
      projectId: observeId,
      scopeActions,
      sourceActions,
    }),
    [observeId, scopeActions, sourceActions],
  );
  const liveCohorts = useMemo(
    () => createLiveCohorts(observeId, currentWorkspaceId, user?.id),
    [observeId, currentWorkspaceId, user?.id],
  );
  const {
    data: project,
    isError,
    error,
    refetch,
  } = useGetProjectDetails(observeId, Boolean(observeId));
  const unavailable = getResourceUnavailableKind(error, {
    acceptLegacy400: !project,
  });
  const voice = project?.source === "simulator";
  useEffect(() => {
    if (unavailable || voice) forgetProject(currentWorkspaceId, observeId);
    else if (project) rememberProject(currentWorkspaceId, observeId);
  }, [project, voice, unavailable, currentWorkspaceId, observeId]);
  let body;
  if (unavailable)
    body = (
      <ResourceUnavailable
        kind={unavailable}
        resourceLabel="project"
        backTo={paths.dashboard.topics.root}
        backLabel="Back to Topics"
      />
    );
  else if (isError && !project)
    body = <ErrorState title="Could not load this project" onRetry={refetch} />;
  else if (!project)
    body = <LoadingScreen variant="orbit" sx={{ minHeight: "60vh" }} />;
  else if (voice)
    body = (
      <EmptyState
        variant="no-results"
        title="Choose a tracing project to explore topics"
      />
    );
  else
    body = (
      <TabErrorBoundary
        key={scope}
        resetKey={pathname + search}
        logMessage="Topics view failed"
      >
        <Outlet context={{ project, liveCohorts }} />
      </TabErrorBoundary>
    );
  return (
    <TopicsContext.Provider value={context}>
      <Helmet>
        <title>Topics</title>
      </Helmet>
      <InsightsReplayScope>
        <Stack
          {...INSIGHTS_REPLAY_BLOCK_PROPS}
          sx={{ height: "100vh", bgcolor: "background.paper", minWidth: 0 }}
        >
          <Box sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, flexShrink: 0 }}>
            <PageHeader
              title="Topics"
              info="Explore requests, outcomes and changes across conversations."
              sx={{ alignItems: "center" }}
              actions={
                <>
                  <ProjectPicker />
                  {desktop && (
                    <Stack
                      ref={setScopeActions}
                      direction="row"
                      alignItems="center"
                      gap={1}
                    />
                  )}
                </>
              }
            />
            <Stack
              direction="row"
              alignItems="center"
              sx={{ borderBottom: 1, borderColor: "divider", mb: 1 }}
            >
              <TopicsNavigation key={scope} />
              {desktop && (
                <Stack
                  ref={setSourceActions}
                  direction="row"
                  gap={1}
                  alignItems="center"
                />
              )}
              <Tooltip title="Falcon AI (⌘K)">
                <IconButton
                  size="small"
                  aria-label="Ask Falcon AI"
                  onClick={openAssistant}
                >
                  <FalconIcon sx={{ fontSize: 18 }} />
                </IconButton>
              </Tooltip>
            </Stack>
          </Box>
          <Box key={pathname} sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
            {body}
          </Box>
        </Stack>
      </InsightsReplayScope>
    </TopicsContext.Provider>
  );
}
