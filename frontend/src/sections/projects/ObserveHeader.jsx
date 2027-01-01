import React, {
  useState,
  useEffect,
  useMemo,
  useRef,
  useCallback,
} from "react";
import { flushSync } from "react-dom";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Typography,
  useTheme,
  CircularProgress,
  Popover,
  MenuItem,
} from "@mui/material";
import { useNavigate, useParams, useLocation } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
// palette import removed — no longer used
import { useUrlState } from "src/routes/hooks/use-url-state";
import { getStorage, setStorage } from "src/hooks/use-local-storage";
import { ShareDialog } from "src/components/share-dialog";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { useDebounce } from "src/hooks/use-debounce";

import {
  useProjectSwitcherPage,
  PROJECT_SWITCHER_LIMIT,
  DOC_LINKS,
} from "./LLMTracing/common";
import {
  resetTraceGridStore,
  resetSpanGridStore,
  useLLMTracingStore,
} from "./LLMTracing/states";
import TagEditor from "src/sections/project/TagEditor";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import ConfigureProject from "../project-detail/ConfigureProject";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import ProjectChangesLink from "src/sections/topics/why/ProjectChangesLink";
import { topicParamOf } from "src/sections/topics/explore/topicFilterStore";
import ProjectAgentLink from "./ProjectAgentLink";
import { ObserveIconButton } from "./SharedComponents";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { PROJECT_SOURCE } from "src/utils/constants";
import {
  canRunPassiveListRefresh,
  FOCUS_LIST_REFRESH_MIN_GAP_MS,
  markPassiveListRefresh,
  OBSERVE_LIST_REFRESH_EVENT,
  OBSERVE_PAGE_CHANGED_EVENT,
  PASSIVE_LIST_REFRESH_INTERVAL_MS,
} from "./observeEvents";
import lazyWithRetry from "src/utils/lazyWithRetry";

// The rule form brings the filter panels with it; people who may only read
// the workspace never load it (the server refuses them the rules too).
const ProjectAutomationRules = lazyWithRetry(
  () => import("./project-automation-rules"),
);

const parseUrlFilterArray = (raw) => {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
};

export const normalizeObserveExportFilters = (filters) =>
  (Array.isArray(filters) ? filters : [])
    .filter((item) => item && typeof item === "object")
    .map(({ id: _id, registryId, _meta, col_type: _colType, ...rest }) => ({
      ...rest,
      ...(registryId && !rest.property_id ? { property_id: registryId } : {}),
    }));

const ObserveHeader = ({
  text,
  filterTrace,
  filterSpan,
  selectedTab,
  filterSession,
  refreshData,
  resetFilters,
}) => {
  const { headerConfig, getViewConfig, setActiveViewConfig } =
    useObserveHeader() || {};
  const [openConfigDialog, setOpenConfigDialog] = useState(false);
  const queryClient = useQueryClient();
  const [openShareUrl, setOpenShareUrl] = useState(false);
  const [lastUpdated, setLastUpdated] = useState(null);
  const [isAggregationRefreshing, setIsAggregationRefreshing] = useState(false);
  const [isExportingCsv, setIsExportingCsv] = useState(false);
  const aggregationRefreshSourcesRef = useRef(new Set());
  const currentPageRef = useRef(1);
  const lastInteractionAtRef = useRef(0);
  const [autoRefresh, _setAutoRefresh] = useState(
    () => getStorage("autoRefresh") ?? false,
  );
  const setAutoRefresh = useCallback((value) => {
    _setAutoRefresh(value);
    setStorage("autoRefresh", value);
  }, []);
  const [excludeSimulationCalls, setExcludeSimulationCalls] = useUrlState(
    "remove_simulation_calls",
    false,
  );
  const { observeId } = useParams();
  const { canEdit } = useObserveProjectPermissions();

  // The page around the header reads the project; this only looks on.
  const {
    data: projectDetail,
    isPending: isProjectDetailPending,
    isPlaceholderData: projectDetailIsPlaceholder,
  } = useGetProjectDetails(observeId, false);
  const [projectDropdownOpen, setProjectDropdownOpen] = useState(false);
  const [searchText, setSearchText] = useState("");

  const navigate = useNavigate();
  const location = useLocation();
  const theme = useTheme();
  const projectDropdownRef = useRef(null);

  const debouncedSearchText = useDebounce(searchText.trim(), 300);

  const currentPath = location.pathname;
  const isLLMTracingTab = currentPath.includes("/llm-tracing");
  const isSessionsTab = currentPath.includes("/sessions");
  const isUsersTab = currentPath.includes("/users");
  const activeObserveTab =
    selectedTab ??
    headerConfig?.selectedTab ??
    new URLSearchParams(location.search || "").get("selectedTab") ??
    "trace";
  const isConfirmedNonSimulatorProject =
    Boolean(projectDetail) &&
    !projectDetailIsPlaceholder &&
    projectDetail.source !== PROJECT_SOURCE.SIMULATOR;
  const passiveTraceRefreshEnabled =
    isLLMTracingTab &&
    isConfirmedNonSimulatorProject &&
    (activeObserveTab === "trace" || activeObserveTab === "traces");

  const handleBack = () => {
    if (window.history.length > 2) {
      navigate(-1);
    } else {
      const currentPath = window.location.pathname;

      if (currentPath.includes("/users/")) {
        const parentPath = currentPath.split("/users/")[0] + "/users";
        navigate(parentPath);
      } else {
        navigate("/dashboard/observe");
      }
    }
  };

  useEffect(() => {
    let intervalId;
    const dispatchPassiveRefresh = (reason) => {
      if (currentPageRef.current > 1) return;
      if (
        typeof document !== "undefined" &&
        document.visibilityState === "hidden"
      ) {
        return;
      }
      if (
        reason === "interval" &&
        lastInteractionAtRef.current > 0 &&
        Date.now() - lastInteractionAtRef.current <
          PASSIVE_LIST_REFRESH_INTERVAL_MS
      ) {
        return;
      }
      if (
        reason !== "interval" &&
        !canRunPassiveListRefresh(FOCUS_LIST_REFRESH_MIN_GAP_MS)
      ) {
        return;
      }
      markPassiveListRefresh();
      window.dispatchEvent(
        new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
          detail: { observeId, passive: true, target: "trace", reason },
        }),
      );
    };

    if (autoRefresh) {
      const dispatchAutoRefresh = () => {
        if (
          typeof document !== "undefined" &&
          document.visibilityState === "hidden"
        ) {
          return;
        }
        // Keep the current rows painted while their same-query replacement is
        // fetched. Calling the parent refresh callback directly skips each
        // grid's preserve-rows path and makes the whole table flash black.
        // Auto refresh never touches exact aggregations. They recompute on an
        // explicit Reload, and (for the Observe system-metric charts and the
        // Agent Graph) in the background when a visit is served an old
        // snapshot of a still-open window; see read_or_schedule_exact_snapshot.
        window.dispatchEvent(
          new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
            detail: { observeId },
          }),
        );
      };
      intervalId = setInterval(dispatchAutoRefresh, 10000);
      const handleVisibilityChange = () => {
        if (document.visibilityState === "visible") {
          if (intervalId) {
            clearInterval(intervalId);
          }
          dispatchAutoRefresh();
          intervalId = setInterval(dispatchAutoRefresh, 10000);
        }
      };
      document.addEventListener("visibilitychange", handleVisibilityChange);
      return () => {
        if (intervalId) {
          clearInterval(intervalId);
        }
        document.removeEventListener(
          "visibilitychange",
          handleVisibilityChange,
        );
      };
    }

    // Passive trace freshness applies only to non-simulator Trace lists.
    // Simulator voice calls, Users, Sessions, and Spans must not receive
    // unsolicited background refreshes when auto-refresh is off.
    if (!passiveTraceRefreshEnabled) {
      return undefined;
    }

    const markUserInteraction = () => {
      lastInteractionAtRef.current = Date.now();
    };
    // Even when 10s polling is off, keep page 1 fresh for newly ingested traces
    // on a lower-frequency passive cadence (when idle) and when the tab regains focus.
    intervalId = setInterval(
      () => dispatchPassiveRefresh("interval"),
      PASSIVE_LIST_REFRESH_INTERVAL_MS,
    );
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        dispatchPassiveRefresh("visibility");
      }
    };
    const handleWindowFocus = () => dispatchPassiveRefresh("focus");
    window.addEventListener("pointerdown", markUserInteraction, {
      passive: true,
    });
    window.addEventListener("keydown", markUserInteraction, { passive: true });
    document.addEventListener("visibilitychange", handleVisibilityChange);
    window.addEventListener("focus", handleWindowFocus);
    return () => {
      if (intervalId) {
        clearInterval(intervalId);
      }
      window.removeEventListener("pointerdown", markUserInteraction);
      window.removeEventListener("keydown", markUserInteraction);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      window.removeEventListener("focus", handleWindowFocus);
    };
  }, [autoRefresh, observeId, passiveTraceRefreshEnabled]);

  useEffect(() => {
    const handlePageChanged = (event) => {
      const nextPage = Number(event?.detail?.page);
      if (Number.isFinite(nextPage) && nextPage >= 1) {
        currentPageRef.current = nextPage;
      }
      if (nextPage > 1) setAutoRefresh(false);
    };
    window.addEventListener(OBSERVE_PAGE_CHANGED_EVENT, handlePageChanged);
    return () =>
      window.removeEventListener(OBSERVE_PAGE_CHANGED_EVENT, handlePageChanged);
  }, [setAutoRefresh]);

  useEffect(() => {
    currentPageRef.current = 1;
    setLastUpdated(null);
    aggregationRefreshSourcesRef.current.clear();
    setIsAggregationRefreshing(false);
  }, [currentPath, observeId]);

  useEffect(() => {
    const handleAggregationCompleted = (event) => {
      if (String(event?.detail?.observeId || "") !== String(observeId || "")) {
        return;
      }
      const raw = event?.detail?.queryCompletedAt;
      const completedAt = raw ? new Date(raw) : null;
      if (!completedAt || Number.isNaN(completedAt.getTime())) return;
      setLastUpdated((current) =>
        !current || completedAt > current ? completedAt : current,
      );
    };
    window.addEventListener(
      "observe-aggregation-completed",
      handleAggregationCompleted,
    );
    return () =>
      window.removeEventListener(
        "observe-aggregation-completed",
        handleAggregationCompleted,
      );
  }, [observeId]);

  useEffect(() => {
    const handleAggregationRefreshState = (event) => {
      if (String(event?.detail?.observeId || "") !== String(observeId || "")) {
        return;
      }
      const sourceId = event?.detail?.sourceId;
      if (!sourceId) return;
      const sources = aggregationRefreshSourcesRef.current;
      if (event.detail.refreshing) sources.add(sourceId);
      else sources.delete(sourceId);
      setIsAggregationRefreshing(sources.size > 0);
    };
    window.addEventListener(
      "observe-aggregation-refresh-state",
      handleAggregationRefreshState,
    );
    return () =>
      window.removeEventListener(
        "observe-aggregation-refresh-state",
        handleAggregationRefreshState,
      );
  }, [observeId]);

  const reloadLabel = isAggregationRefreshing
    ? "Reload rows (charts are refreshing)"
    : "Reload data";

  const {
    data: switcherPage,
    isLoading: isLoadingProjects,
    isPlaceholderData: isSwitcherPlaceholder,
  } = useProjectSwitcherPage(debouncedSearchText, projectDropdownOpen);

  const projectOptions = useMemo(
    () =>
      switcherPage?.projects?.map(({ id, name }) => ({
        label: name,
        value: id,
      })) || [],
    [switcherPage],
  );

  const hasMoreProjects = Boolean(switcherPage?.has_more);
  const isSearchingProjects =
    isLoadingProjects ||
    isSwitcherPlaceholder ||
    searchText.trim() !== debouncedSearchText;

  const currentProject = useMemo(
    () =>
      projectDetail?.name
        ? { label: projectDetail.name, value: observeId }
        : undefined,
    [projectDetail?.name, observeId],
  );

  const handleProjectSelect = () => {
    // Always open config dialog if we have a project ID
    if (observeId) {
      setOpenConfigDialog(true);
    }
  };

  const handleProjectChange = (project) => {
    // Clear any cross-project selection state so the new project starts
    // with a clean bulk-actions bar (stale toggledNodes/selectAll carry
    // over IDs from the previous project otherwise). Also ask the grids
    // to clear their own AG Grid selection — the zustand reset alone
    // doesn't touch AG Grid's internal server-side selection model.
    resetTraceGridStore();
    resetSpanGridStore();
    useLLMTracingStore.getState().resetStates();
    window.dispatchEvent(new CustomEvent("observe-reset-selection"));

    // Get current tab from the URL to preserve it when switching projects
    const pathSegments = location.pathname.split("/");
    let targetPath = "";

    if (pathSegments.includes("users")) {
      // Check if userId exists after "users"
      const usersIndex = pathSegments.indexOf("users");
      const hasUserId =
        pathSegments[usersIndex + 1] &&
        !pathSegments[usersIndex + 1].includes("?");

      if (hasUserId) {
        // If on userdetails → redirect to users list
        targetPath = `/dashboard/observe/${project.value}/users`;
      } else {
        // If on users list → stay on users
        targetPath = `/dashboard/observe/${project.value}/users`;
      }
    } else {
      const currentTab = pathSegments[pathSegments.length - 1];
      targetPath = `/dashboard/observe/${project.value}/${currentTab}`;
    }

    // Reset filters before navigating if resetFilters callback is provided
    // (e.g., for LLM Tracing tab), then clear any active saved view after
    // navigating so the new project starts on its default tab without
    // inheriting the previous project's view filters, columns, or view id.
    if (resetFilters) {
      flushSync(() => resetFilters());
    }
    navigate(targetPath);
    setActiveViewConfig?.(null);
    setProjectDropdownOpen(false);
    setSearchText("");
  };

  const handleDropdownClose = () => {
    setProjectDropdownOpen(false);
    setSearchText("");
  };

  const handleDocLink = () => {
    if (isLLMTracingTab) return DOC_LINKS.llmTracing;
    if (isSessionsTab) return DOC_LINKS.sessions;
    if (isUsersTab) return DOC_LINKS.users;

    return DOC_LINKS.llmTracing;
  };

  const handleBoundedCsvExport = useCallback(async () => {
    if (!observeId || isExportingCsv) return;
    const isSessionsExport = text === "Sessions";
    const searchParams = new URLSearchParams(
      location.search || window.location.search,
    );
    const activeTab =
      selectedTab ??
      headerConfig?.selectedTab ??
      searchParams.get("selectedTab") ??
      "trace";
    // A voice project lists its calls, whichever of Trace and Spans is pressed.
    const isSpansExport =
      !isSessionsExport &&
      (activeTab === "spans" || activeTab === "span") &&
      projectDetail?.source !== PROJECT_SOURCE.SIMULATOR;
    const endpoint = isSessionsExport
      ? endpoints.project.projectSessionListExport
      : isSpansExport
        ? endpoints.project.getSpansForObserveExport
        : endpoints.project.getTraceForObserveExport;
    if (!endpoint) return;

    const localFilters = isSessionsExport
      ? filterSession ?? headerConfig?.filterSession
      : isSpansExport
        ? filterSpan ?? headerConfig?.filterSpan
        : filterTrace ?? headerConfig?.filterTrace;
    // The Spans tab hands over every filter of its list, so nothing is added.
    const hasListFilters = isSpansExport && Array.isArray(localFilters);

    let combinedFilters = Array.isArray(localFilters) ? [...localFilters] : [];
    const viewConfig =
      !hasListFilters && typeof getViewConfig === "function"
        ? getViewConfig()
        : null;
    if (
      combinedFilters.length === 0 &&
      Array.isArray(viewConfig?.filters) &&
      viewConfig.filters.length > 0
    ) {
      combinedFilters = [...viewConfig.filters];
    }
    if (combinedFilters.length === 0 && !hasListFilters) {
      const urlKeys = isSessionsExport
        ? ["sessionFilter", "filters"]
        : isSpansExport
          ? ["primarySpanFilter", "filters"]
          : ["primaryTraceFilter", "filters"];
      for (const key of urlKeys) {
        const parsed = parseUrlFilterArray(searchParams.get(key));
        if (parsed.length > 0) {
          combinedFilters = parsed;
          break;
        }
      }
    }

    const normalizedFilters = normalizeObserveExportFilters(combinedFilters);
    const params = { project_id: observeId };
    if (normalizedFilters.length > 0) {
      params.filters = JSON.stringify(normalizedFilters);
    }
    // The Sessions and Trace lists are narrowed to the URL's topic; Spans is not.
    const topic = isSpansExport
      ? null
      : topicParamOf(location.search || window.location.search);
    if (topic) {
      params.topic = topic;
    }

    setIsExportingCsv(true);
    try {
      const response = await axios.get(endpoint, {
        params,
        responseType: "text",
      });
      const csvText =
        typeof response?.data === "string"
          ? response.data
          : String(response?.data ?? "");
      const projectSlug =
        String(currentProject?.label || projectDetail?.name || observeId)
          .trim()
          .replace(/[^a-zA-Z0-9._-]+/g, "_")
          .replace(/^_+|_+$/g, "") || "project";
      const fileSlug = isSessionsExport
        ? "sessions"
        : isSpansExport
          ? "spans"
          : "traces";
      const blob = new Blob([csvText], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.setAttribute("download", `${projectSlug}_${fileSlug}.csv`);
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);

      const isTruncated = /^#/m.test(csvText);
      enqueueSnackbar(
        isTruncated
          ? "Exported bounded CSV (row limit reached; narrow filters for remaining rows)"
          : "Exported CSV (bounded to current export row limit)",
        { variant: isTruncated ? "info" : "success" },
      );
    } catch {
      enqueueSnackbar("CSV export failed. Narrow filters or retry.", {
        variant: "error",
      });
    } finally {
      setIsExportingCsv(false);
    }
  }, [
    currentProject?.label,
    filterSession,
    filterSpan,
    filterTrace,
    getViewConfig,
    headerConfig?.filterSession,
    headerConfig?.filterSpan,
    headerConfig?.filterTrace,
    headerConfig?.selectedTab,
    isExportingCsv,
    location.search,
    observeId,
    projectDetail?.name,
    projectDetail?.source,
    selectedTab,
    text,
  ]);

  return (
    <Box display="flex" flexDirection="column" width="100%">
      <Box
        display="flex"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        rowGap={1}
        columnGap={1.5}
        sx={{ minHeight: 38 }}
      >
        {/* ── Left: Back + Project dropdown + Tag icon ── */}
        <Box
          display="flex"
          alignItems="center"
          gap={1.5}
          flexWrap={isLLMTracingTab || canEdit ? "wrap" : undefined}
        >
          {/* Back button */}
          <Button
            variant="outlined"
            size="small"
            onClick={handleBack}
            startIcon={
              <Iconify icon="solar:alt-arrow-left-linear" width={14} />
            }
            /* Never squeezed by the row: the icon and label stay inside its border. */
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          >
            Back
          </Button>

          {/* Project dropdown */}
          <Button
            ref={projectDropdownRef}
            variant="outlined"
            size="small"
            sx={{ minWidth: 200, justifyContent: "space-between" }}
            onClick={() => setProjectDropdownOpen(true)}
            endIcon={
              isLoadingProjects ? (
                <CircularProgress size={16} />
              ) : (
                <Iconify icon="solar:alt-arrow-down-linear" />
              )
            }
          >
            <Typography variant="body2" noWrap>
              {currentProject?.label ||
                (observeId && isProjectDetailPending
                  ? "Loading…"
                  : "Select a project")}
            </Typography>
          </Button>

          {/* Project Dropdown Popover */}
          <Popover
            open={projectDropdownOpen}
            anchorEl={projectDropdownRef.current}
            onClose={handleDropdownClose}
            anchorOrigin={{
              vertical: "bottom",
              horizontal: "left",
            }}
            transformOrigin={{
              vertical: "top",
              horizontal: "left",
            }}
            PaperProps={{
              sx: {
                minWidth: projectDropdownRef.current?.clientWidth || 227,
                maxWidth: 400,
              },
            }}
          >
            <Box>
              <FormSearchField
                placeholder="Search projects..."
                size="small"
                searchQuery={searchText}
                onChange={(e) => setSearchText(e.target.value)}
                fullWidth
                autoFocus
                sx={{
                  margin: theme.spacing(1),
                  width: `calc(100% - ${theme.spacing(2)})`,
                }}
                InputProps={{}}
              />
              <Typography
                sx={{
                  paddingX: theme.spacing(1),
                  paddingBottom: theme.spacing(0.5),
                  fontSize: 11,
                  fontWeight: 600,
                  color: "text.disabled",
                }}
              >
                All Projects
              </Typography>
              <Box sx={{ maxHeight: "220px", overflowY: "auto" }}>
                {isSearchingProjects ? (
                  <Box
                    sx={{
                      padding: 2,
                      textAlign: "center",
                      display: "flex",
                      flexDirection: "column",
                      alignItems: "center",
                      gap: 1,
                    }}
                  >
                    <CircularProgress size={20} />
                    <Typography variant="body2" color="text.secondary">
                      Loading projects...
                    </Typography>
                  </Box>
                ) : projectOptions.length === 0 ? (
                  <Box sx={{ padding: 2, textAlign: "center" }}>
                    <Typography variant="body2" color="text.secondary">
                      {debouncedSearchText
                        ? "No projects found"
                        : "No projects available"}
                    </Typography>
                  </Box>
                ) : (
                  <>
                    {projectOptions.map((option) => (
                      <MenuItem
                        key={option.value}
                        onClick={() => handleProjectChange(option)}
                        selected={option.value === observeId}
                        sx={{
                          backgroundColor:
                            option.value === observeId
                              ? "action.selected"
                              : "transparent",
                          "&:hover": {
                            backgroundColor: "action.hover",
                          },
                        }}
                      >
                        <Typography variant="body2" noWrap>
                          {option.label}
                        </Typography>
                      </MenuItem>
                    ))}
                    {hasMoreProjects && (
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{
                          display: "block",
                          px: 1.5,
                          py: 0.75,
                        }}
                      >
                        {debouncedSearchText
                          ? `Showing the first ${PROJECT_SWITCHER_LIMIT} matches. Refine your search.`
                          : `Showing the first ${PROJECT_SWITCHER_LIMIT} projects. Type to search.`}
                      </Typography>
                    )}
                  </>
                )}
              </Box>
            </Box>
          </Popover>
          {/* Tag editor */}
          {/* Keyed by project: a switch mounts a fresh editor (no open
              picker or saved state carried over to the next project).
              Its button is as wide as its box: one of its own keeps it from
              taking a whole line where the header may wrap. */}
          {observeId && (
            <Box sx={{ minWidth: 0 }}>
              <TagEditor
                key={observeId}
                projectId={observeId}
                projectName={currentProject?.label}
                readOnly={!canEdit}
              />
            </Box>
          )}
          {/* Linked agent in header */}
          {observeId && projectDetail && (
            <ProjectAgentLink
              key={`agent-link-${observeId}`}
              projectId={observeId}
              projectName={projectDetail.name || currentProject?.label}
              linkedAgent={projectDetail.linked_agent ?? null}
            />
          )}
          {observeId && projectDetail && canEdit && (
            <React.Suspense fallback={null}>
              <ProjectAutomationRules
                key={`automation-rules-${observeId}`}
                projectId={observeId}
              />
            </React.Suspense>
          )}

          {isLLMTracingTab && observeId && projectDetail && (
            <ProjectChangesLink projectId={observeId} origin="observe" />
          )}
          {/* Show simulation calls toggle — moved to Display panel */}
        </Box>

        {/* ── Right: Last updated + Auto refresh + Action buttons ── */}
        {/* Wraps under the left group on narrow screens instead of running off the edge. */}
        <Box display="flex" alignItems="center" gap={1} ml="auto">
          {/* Last updated timestamp */}
          {lastUpdated && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                opacity: 0.8,
              }}
            >
              <Iconify
                icon="solar:clock-circle-linear"
                width={13}
                sx={{ color: "text.secondary" }}
              />
              <Typography
                sx={{
                  fontSize: 11,
                  color: "text.secondary",
                  fontFamily: "'IBM Plex Sans', sans-serif",
                  whiteSpace: "nowrap",
                }}
              >
                Last updated on{" "}
                {lastUpdated.toLocaleDateString("en-GB", {
                  day: "2-digit",
                  month: "2-digit",
                  year: "numeric",
                })}
                ,{" "}
                {lastUpdated
                  .toLocaleTimeString("en-US", {
                    hour: "2-digit",
                    minute: "2-digit",
                    hour12: true,
                  })
                  .toLowerCase()}
              </Typography>
            </Box>
          )}

          {/* Auto refresh toggle — bordered pill */}
          <CustomTooltip
            show
            title={
              autoRefresh
                ? "Disabling Auto-refresh will need manual refresh"
                : "Enabling Auto-refresh updates the data every 10 seconds"
            }
            arrow
            size="small"
            type="black"
          >
            <ButtonBase
              role="switch"
              aria-checked={autoRefresh}
              onClick={() => setAutoRefresh(!autoRefresh)}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                height: 28,
                px: 1.5,
                bgcolor: "background.neutral",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
              }}
            >
              <Typography
                component="span"
                sx={{
                  fontSize: 11,
                  fontWeight: 500,
                  fontFamily: "'IBM Plex Sans', sans-serif",
                  color: "text.primary",
                  whiteSpace: "nowrap",
                }}
              >
                Auto refresh (10s)
              </Typography>
              <Box
                component="span"
                sx={{
                  width: 27,
                  height: 15,
                  borderRadius: "75px",
                  bgcolor: autoRefresh ? "primary.main" : "divider",
                  position: "relative",
                  transition: "background-color 150ms",
                }}
              >
                <Box
                  component="span"
                  sx={{
                    width: 12,
                    height: 12,
                    borderRadius: "50%",
                    bgcolor: "background.paper",
                    position: "absolute",
                    top: 1.5,
                    left: autoRefresh ? 13.5 : 1.5,
                    transition: "left 150ms",
                  }}
                />
              </Box>
            </ButtonBase>
          </CustomTooltip>

          {/* Action buttons — bordered icon squares */}
          <Box display="flex" alignItems="center" gap={1}>
            {/* Reload */}
            <CustomTooltip
              show
              title={reloadLabel}
              arrow
              size="small"
              type="black"
            >
              <ObserveIconButton
                size="small"
                aria-label={reloadLabel}
                onClick={() => {
                  // Use refreshData from LLMTracingView if available
                  const refreshHandled =
                    refreshData?.(
                      isAggregationRefreshing
                        ? { includeAggregations: false, listOnly: true }
                        : { includeAggregations: false },
                    ) === true;
                  // Keep row/project data fresh. Aggregations listen for the
                  // explicit event below and send the exact refresh themselves.
                  queryClient.invalidateQueries({
                    queryKey: ["observe-projects"],
                  });
                  // While an exact aggregation refreshes (often a visit's
                  // background revalidation), Reload stays available for the
                  // rows: it sends the list-only event, and the charts keep
                  // polling the refresh already under way.
                  if (!refreshHandled) {
                    window.dispatchEvent(
                      new CustomEvent(
                        isAggregationRefreshing
                          ? OBSERVE_LIST_REFRESH_EVENT
                          : "observe-refresh",
                        { detail: { observeId } },
                      ),
                    );
                  }
                }}
              >
                {isAggregationRefreshing ? (
                  <CircularProgress size={14} />
                ) : (
                  <Iconify icon="solar:refresh-linear" width={14} />
                )}
              </ObserveIconButton>
            </CustomTooltip>

            {/* Bounded workspace-scoped CSV export honoring active filters (terminal comment row discloses truncation).
                The Trace tab has its own full export. Keep this bounded action
                for voice calls and for the non-voice Spans tab. */}
            {(text === "Sessions" ||
              (text === "LLM Tracing" &&
                (projectDetail?.source === PROJECT_SOURCE.SIMULATOR ||
                  activeObserveTab === "spans" ||
                  activeObserveTab === "span"))) && (
              <CustomTooltip
                show
                title={
                  isExportingCsv
                    ? "Exporting CSV…"
                    : "Export CSV (bounded page; respects active filters)"
                }
                arrow
                size="small"
                type="black"
              >
                <span>
                  <ObserveIconButton
                    size="small"
                    aria-label="Export CSV (bounded)"
                    disabled={isExportingCsv || !observeId}
                    onClick={handleBoundedCsvExport}
                  >
                    {isExportingCsv ? (
                      <CircularProgress size={14} />
                    ) : (
                      <Iconify
                        icon="solar:download-minimalistic-linear"
                        width={14}
                      />
                    )}
                  </ObserveIconButton>
                </span>
              </CustomTooltip>
            )}

            {/* View Docs */}
            <CustomTooltip
              show
              title="View Docs"
              arrow
              size="small"
              type="black"
            >
              <ObserveIconButton
                size="small"
                onClick={() =>
                  window.open(handleDocLink(), "_blank", "noopener,noreferrer")
                }
              >
                <Iconify icon="solar:document-text-linear" width={14} />
              </ObserveIconButton>
            </CustomTooltip>

            {/* Settings/Configure */}
            <CustomTooltip
              show
              title="Settings"
              arrow
              size="small"
              type="black"
            >
              <ObserveIconButton size="small" onClick={handleProjectSelect}>
                <Iconify icon="solar:settings-linear" width={14} />
              </ObserveIconButton>
            </CustomTooltip>

            {/* Share */}
            {canEdit && (
              <CustomTooltip show title="Share" arrow size="small" type="black">
                <ObserveIconButton
                  size="small"
                  aria-label="Share project"
                  onClick={() => setOpenShareUrl(true)}
                >
                  <Iconify icon="solar:share-linear" width={14} />
                </ObserveIconButton>
              </CustomTooltip>
            )}
          </Box>
        </Box>
      </Box>

      {/* Share Dialog */}
      <ShareDialog
        open={openShareUrl}
        onClose={() => setOpenShareUrl(false)}
        resourceType="project"
        resourceId={observeId}
      />

      {/* Configure Dialog */}
      <ConfigureProject
        open={openConfigDialog}
        id={observeId}
        module={"observe"}
        onClose={() => {
          queryClient.invalidateQueries({ queryKey: ["project-list"] });
          setOpenConfigDialog(false);
        }}
        // A settings save re-reads the loaded rows in place; it is not a
        // Reload, so it keeps the page and sends no forced chart read.
        refreshGrid={() => refreshData?.({ inPlace: true })}
      />
    </Box>
  );
};

ObserveHeader.propTypes = {
  text: PropTypes.string,
  filterTrace: PropTypes.array,
  filterSpan: PropTypes.array,
  selectedTab: PropTypes.string,
  filterSession: PropTypes.array,
  refreshData: PropTypes.func,
  resetFilters: PropTypes.func,
};

export default ObserveHeader;
