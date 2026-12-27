import React from "react";
import {
  Box,
  Typography,
  Chip,
  useTheme,
  Tabs,
  Tab,
  Skeleton,
} from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { useInfiniteQuery } from "@tanstack/react-query";
import { readQuery, endpoints } from "src/utils/axios";
import { useScrollEnd } from "src/hooks/use-scroll-end";

import SessionConversation from "./SessionConversation";
import { MAX_LOADED_TRACES } from "./sessionView";
import SessionEvalsList from "./SessionEvalsList";
import logger from "src/utils/logger";
import { format, parseISO } from "date-fns";
import SvgColor from "src/components/svg-color";
import Header from "./Header";
import Filters from "./Filters";
import { useParams } from "react-router";
import { Link as RouterLink } from "react-router-dom";
import { useTraceDrawerStore } from "./useTraceDrawerStore";
import { formatMs } from "src/utils/utils";
import InlineAnnotator from "src/components/InlineAnnotator";
import { CaptureCoverageNotice } from "src/components/traceDetail/TraceDetailPanel";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { formatCost } from "../LLMTracing/formatters";

function a11yProps(index) {
  return {
    id: `simple-tab-${index}`,
    "aria-controls": `simple-tabpanel-${index}`,
  };
}

// Rows across every loaded page of the session-query infinite data.
const countLoadedTraces = (data) =>
  data?.pages?.reduce(
    (count, page) => count + (page?.data?.result?.response?.length ?? 0),
    0,
  ) ?? 0;

const TracesDrawer = ({
  open,
  onClose,
  rowData,
  projectId: projectIdProp,
  userIdForUserMode,
  navigationContext,
  topic,
  onPrev,
  onNext,
  hasPrev,
  hasNext,
  notice = null,
  ariaLabel,
}) => {
  const theme = useTheme();
  const { projectId, observeId } = useParams();
  const projectIdToUse = projectIdProp || projectId || observeId;
  const sessionId = rowData?.session_id;
  const [currentSessionId, setCurrentSessionId] = React.useState(null);
  const [navigationDirection, setNavigationDirection] = React.useState(null);
  const [activeTab, setActiveTab] = React.useState(0);
  const { viewType, setViewType } = useTraceDrawerStore();

  const activeSessionId = currentSessionId || sessionId;
  const { currentWorkspaceId } = useWorkspace();
  const { canEdit } = useObserveProjectPermissions();
  const hasListContext = navigationContext !== undefined;
  const contextInScope =
    !hasListContext ||
    Boolean(
      currentWorkspaceId &&
        navigationContext?.workspace_id === currentWorkspaceId &&
        (navigationContext.project_id === null ||
          (typeof navigationContext.project_id === "string" &&
            navigationContext.project_id)) &&
        Array.isArray(navigationContext.filters) &&
        Array.isArray(navigationContext.sort_params),
    );

  const {
    data: queryData,
    isPlaceholderData,
    isLoading,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isFetching,
    isError,
    refetch,
  } = useInfiniteQuery({
    queryKey: [
      "traceSession",
      "capture-coverage-v1",
      activeSessionId,
      userIdForUserMode,
      currentWorkspaceId,
      navigationContext,
    ],
    queryFn: ({ pageParam }) => {
      if (!contextInScope) throw new Error("Session list workspace changed");
      return readQuery(endpoints.project.traceSessionQuery(activeSessionId), {
        params: {
          page_number: pageParam,
          page_size: 10,
          ...(userIdForUserMode ? { user_id: userIdForUserMode } : {}),
          ...(navigationContext !== undefined
            ? { navigation_context: JSON.stringify(navigationContext) }
            : {}),
        },
      });
    },
    getNextPageParam: (page, _, pageParams) => {
      return page.data?.result?.next ? pageParams + 1 : null;
    },
    initialPageParam: 0,
    enabled: Boolean(activeSessionId) && contextInScope,
    // Keep loaded session pages from re-fetching sequentially on every tab switch.
    refetchOnWindowFocus: false,
  });
  // Disabled queries can retain cached data; global keepPreviousData can also
  // supply another context's pages. Gate every consumer, not only the arrows.
  const _traceDetail =
    contextInScope && (!hasListContext || !isPlaceholderData)
      ? queryData
      : undefined;
  // Hidden or out-of-scope data never offers more pages or a load error.
  const canLoadMore = Boolean(_traceDetail) && Boolean(hasNextPage);
  const loadError = contextInScope && Boolean(isError);

  // "Load all traces": fetch the remaining pages up to MAX_LOADED_TRACES.
  // loadAllRun holds the id of the only run allowed to keep paging; the loop
  // checks it before every page, so bumping it stops an in-flight run after
  // its current page.
  const loadAllRun = React.useRef(0);
  // The run shown as loading and the session it pages; null when none runs.
  const [loadAllShown, setLoadAllShown] = React.useState(null);
  // Derived, so a close or a session change hides it at once, even before a
  // cancelled run's last page settles.
  const loadingAll =
    open && loadAllShown !== null && loadAllShown.sessionId === activeSessionId;
  const stopLoadAll = () => {
    loadAllRun.current += 1;
    setLoadAllShown(null);
  };
  // The parent can also close the drawer or swap the session without going
  // through handleClose or the arrows. Either change, or an unmount, cancels
  // the running loop. Only the ref changes here; no state is derived.
  React.useEffect(
    () => () => {
      loadAllRun.current += 1;
    },
    [open, activeSessionId],
  );
  const handleLoadAll = async () => {
    if (
      loadingAll ||
      !contextInScope ||
      (hasListContext && isPlaceholderData) ||
      countLoadedTraces(_traceDetail) >= MAX_LOADED_TRACES
    ) {
      return;
    }
    const run = loadAllRun.current + 1;
    loadAllRun.current = run;
    setLoadAllShown({ run, sessionId: activeSessionId });
    try {
      // cancelRefetch: false joins a page fetch that is already running.
      let result = await fetchNextPage({ cancelRefetch: false });
      while (
        run === loadAllRun.current &&
        !result?.isError &&
        result?.hasNextPage &&
        countLoadedTraces(result?.data) < MAX_LOADED_TRACES
      ) {
        result = await fetchNextPage({ cancelRefetch: false });
      }
    } finally {
      // Clear only this run's entry, even when it was cancelled, so a newer
      // run keeps its indicator and a stopped one never sticks.
      setLoadAllShown((shown) => (shown?.run === run ? null : shown));
    }
  };

  // useScrollEnd binds through a callback ref, so the listener follows the
  // node: the Evals box, a remounted SessionConversation, or a reopened
  // drawer. It always calls the latest callback, so it needs no deps.
  const scrollRef = useScrollEnd(() => {
    if (
      !contextInScope ||
      (hasListContext && isPlaceholderData) ||
      isFetchingNextPage ||
      isLoading ||
      loadingAll ||
      countLoadedTraces(_traceDetail) >= MAX_LOADED_TRACES
    ) {
      return;
    }
    fetchNextPage();
  });

  const sessionMetadata =
    _traceDetail?.pages[0]?.data?.result?.session_metadata;
  const captureCoverage =
    _traceDetail?.pages[0]?.data?.result?.capture_coverage;
  // Stable between renders, so the conversation's turn and search memos only
  // rebuild when a page actually arrives.
  const traces = React.useMemo(
    () =>
      _traceDetail?.pages?.reduce((acc, page) => {
        logger.debug({ page });
        return [...acc, ...page.data.result.response];
      }, []) || [],
    [_traceDetail],
  );

  // On an infinite query, refetch() only re-reads pages already loaded. When a
  // later page failed, retry that page; otherwise (nothing loaded, or no next
  // page to retry) refetch.
  const handleRetry = () => {
    if (traces.length > 0 && canLoadMore) {
      fetchNextPage({ cancelRefetch: false });
      return;
    }
    refetch();
  };

  const callerSteps = Boolean(onPrev || onNext);
  const hasNextTrace = callerSteps
    ? Boolean(onNext && hasNext)
    : Boolean(sessionMetadata?.next_session_id);
  const hasPrevTrace = callerSteps
    ? Boolean(onPrev && hasPrev)
    : Boolean(sessionMetadata?.previous_session_id);

  const handleTraceNavigation = (direction) => {
    if (callerSteps) {
      const canStep = direction === "next" ? hasNextTrace : hasPrevTrace;
      if (!canStep) return;
      stopLoadAll();
      (direction === "next" ? onNext : onPrev)?.();
      return;
    }

    const sessionIdKey =
      direction === "next" ? "next_session_id" : "previous_session_id";
    const targetId = sessionMetadata?.[sessionIdKey];

    if (targetId) {
      stopLoadAll();
      setNavigationDirection(direction);
      setCurrentSessionId(targetId);
    }
  };

  const handleClose = () => {
    stopLoadAll();
    onClose();
    setCurrentSessionId(null);
    setNavigationDirection(null);
    setActiveTab(0);
  };

  // Separate loading states
  const isInitialLoading = isLoading && !_traceDetail;
  const isNavigationLoading =
    isFetching && !isFetchingNextPage && !sessionMetadata;
  const isNextLoading = isNavigationLoading && navigationDirection === "next";
  const isPrevLoading = isNavigationLoading && navigationDirection === "prev";


  React.useEffect(() => {
    if (!isFetching && navigationDirection) {
      setNavigationDirection(null);
    }
  }, [isFetching, navigationDirection]);

  return (
    <SideDrawer
      size="lg"
      open={open}
      onClose={handleClose}
      BackdropProps={{ invisible: true }}
      sx={{
        width: "97.5vw",
        flexShrink: 0,
      }}
      PaperProps={{
        ...(ariaLabel && { "aria-label": ariaLabel }),
        sx: {
          width: "97.5vw",
          padding: 2,
        },
      }}
    >
      <Box
        sx={{
          width: "100%",
          display: "flex",
          flexDirection: "column",
          height: "100vh",
          overflow: "hidden",
        }}
      >
        <Box
          sx={{
            flexShrink: 0,
            display: "flex",
            flexDirection: "column",
            gap: 1.5,

            zIndex: 10,
            pb: 1.5,
          }}
        >
          <Header
            hasNextTrace={hasNextTrace}
            hasPrevTrace={hasPrevTrace}
            handleNextTrace={() => handleTraceNavigation("next")}
            handlePrevTrace={() => handleTraceNavigation("prev")}
            onClose={handleClose}
            rowData={sessionMetadata}
            // The shown session's own name; without one, the list row's, only
            // while that row's session is shown.
            sessionName={
              sessionMetadata?.name ??
              (sessionMetadata?.session_id === rowData?.session_id
                ? rowData?.session_name
                : undefined)
            }
            isNextLoading={isNextLoading}
            isPrevLoading={isPrevLoading}
            initialLoading={isInitialLoading}
            projectId={projectIdToUse}
            sessionId={activeSessionId}
          />
          {notice}
          <Box display="flex" gap={1}>
            {isInitialLoading || isNextLoading || isPrevLoading ? (
              <>
                <Skeleton
                  variant="rounded"
                  width={150}
                  height={25}
                  sx={{ borderRadius: "8px" }}
                />
                <Skeleton
                  variant="rounded"
                  width={130}
                  height={25}
                  sx={{ borderRadius: "8px" }}
                />
                <Skeleton
                  variant="rounded"
                  width={140}
                  height={25}
                  sx={{ borderRadius: "8px" }}
                />
                <Skeleton
                  variant="rounded"
                  width={180}
                  height={25}
                  sx={{ borderRadius: "8px" }}
                />
              </>
            ) : (
              <>
                {topic?.name && (
                  // The conversation's topic, when the opener knows it (an
                  // Ask answer's row in the Insights hub), leading to it.
                  <Chip
                    component={topic.href ? RouterLink : "div"}
                    to={topic.href || undefined}
                    clickable={Boolean(topic.href)}
                    variant="outlined"
                    size="small"
                    icon={<Iconify icon="solar:widget-4-linear" width={13} />}
                    label={`Topic: ${topic.name}`}
                  />
                )}
                <Chip
                  label={
                    <Typography
                      variant="s2"
                      sx={{ color: "text.primary" }}
                      fontWeight={"fontWeightRegular"}
                    >
                      Total Duration:{" "}
                      {sessionMetadata?.duration
                        ? formatMs(sessionMetadata.duration * 1000)
                        : "N/A"}
                    </Typography>
                  }
                  icon={<Iconify icon="solar:clock-circle-linear" width={13} />}
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    backgroundColor: "background.default",
                    color: "text.secondary",
                    "& .MuiChip-icon": {
                      color: "text.secondary",
                    },
                    "&:hover": {
                      backgroundColor: "background.paper",
                      borderColor: "divider",
                    },
                  }}
                />
                <Chip
                  label={
                    <Typography
                      typography="s2"
                      sx={{ color: "text.primary" }}
                      fontWeight={"fontWeightRegular"}
                    >
                      {captureCoverage ? "Observed Cost: " : "Total Cost: "}
                      {sessionMetadata?.total_cost == null
                        ? "N/A"
                        : formatCost(sessionMetadata.total_cost)}
                    </Typography>
                  }
                  icon={
                    <img
                      src={`/assets/icons/ic_dollar.svg`}
                      alt="Coins Icon"
                      style={{
                        width: 15,
                        height: 15,
                      }}
                    />
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    backgroundColor: "background.default",
                    color: "text.secondary",
                    "& .MuiChip-icon": {
                      filter:
                        theme.palette.mode === "light"
                          ? "none"
                          : "invert(1) brightness(0.9)",
                    },
                    "&:hover": {
                      backgroundColor: "background.paper",
                      borderColor: "divider",
                    },
                  }}
                />
                <Chip
                  label={
                    <Typography
                      variant="s2"
                      sx={{ color: "text.primary" }}
                      fontWeight={"fontWeightRegular"}
                    >
                      Total Traces:{" "}
                      {sessionMetadata?.total_traces
                        ? sessionMetadata.total_traces
                        : "N/A"}
                    </Typography>
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    backgroundColor: "background.default",
                    color: "text.secondary",
                    "&:hover": {
                      backgroundColor: "background.paper",
                      borderColor: "divider",
                    },
                  }}
                />
                <Chip
                  label={
                    <Typography
                      variant="s2"
                      sx={{ color: "text.primary" }}
                      fontWeight={"fontWeightRegular"}
                    >
                      Started:{" "}
                      {sessionMetadata?.start_time
                        ? format(
                            parseISO(sessionMetadata.start_time),
                            "dd/MM/yyyy - HH:mm",
                          )
                        : "N/A"}
                    </Typography>
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    backgroundColor: "background.default",
                    color: "text.secondary",
                    "&:hover": {
                      backgroundColor: "background.paper",
                      borderColor: "divider",
                    },
                  }}
                />
                {sessionMetadata?.user_id && (
                  <Chip
                    label={
                      <Typography
                        variant="s2"
                        sx={{ color: "text.primary" }}
                        fontWeight={"fontWeightRegular"}
                      >
                        User ID: {sessionMetadata.user_id}
                      </Typography>
                    }
                    icon={<Iconify icon="solar:user-linear" width={13} />}
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      backgroundColor: "background.default",
                      color: "text.secondary",
                      "& .MuiChip-icon": {
                        color: "text.secondary",
                      },
                      "&:hover": {
                        backgroundColor: "background.paper",
                        borderColor: "divider",
                      },
                    }}
                  />
                )}
              </>
            )}
          </Box>
          <CaptureCoverageNotice coverage={captureCoverage} />
          <Box sx={{ borderBottom: 1, borderColor: "divider" }}>
            <Tabs
              value={activeTab}
              onChange={(_, v) => setActiveTab(v)}
              aria-label="session drawer tabs"
              textColor="primary"
              indicatorColor="primary"
              sx={{
                boxShadow: "none",
                "& .MuiTab-root": {
                  paddingX: 1.75,
                },
              }}
            >
              <Tab
                icon={
                  <SvgColor
                    sx={{ width: "14px" }}
                    src={"/assets/icons/ic_message.svg"}
                  />
                }
                iconPosition="start"
                label="Session History"
                {...a11yProps(0)}
              />
              <Tab
                icon={<Iconify icon="solar:chart-square-bold" width={14} />}
                iconPosition="start"
                label="Evals"
                {...a11yProps(1)}
              />
            </Tabs>
          </Box>
          {activeTab === 0 && (
            <Box sx={{ px: 1, maxHeight: "50vh", overflowY: "auto" }}>
              <InlineAnnotator
                sourceType="trace_session"
                sourceId={activeSessionId}
                projectId={projectIdToUse}
                canEdit={canEdit}
                compact
              />
            </Box>
          )}
          {activeTab === 0 && (
            <Filters viewType={viewType} setViewType={setViewType} />
          )}
        </Box>
        {activeTab === 0 ? (
          // key resets search, selection and the open trace per session.
          <SessionConversation
            key={activeSessionId}
            traces={traces}
            loaded={Boolean(_traceDetail?.pages?.length)}
            loading={isInitialLoading}
            isFetchingNextPage={isFetchingNextPage}
            hasNextPage={canLoadMore}
            loadingAll={loadingAll}
            onLoadAll={handleLoadAll}
            error={loadError}
            onRetry={handleRetry}
            activeSessionId={activeSessionId}
            projectId={projectIdToUse}
            scrollRef={scrollRef}
          />
        ) : (
          <Box sx={{ flex: 1, overflow: "auto" }} ref={scrollRef}>
            <SessionEvalsList sessionId={activeSessionId} />
          </Box>
        )}
      </Box>
    </SideDrawer>
  );
};

TracesDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  rowData: PropTypes.object,
  projectId: PropTypes.string,
  userIdForUserMode: PropTypes.string,
  navigationContext: PropTypes.object,
  // The conversation's topic, shown as a chip leading to it: {name, href}.
  topic: PropTypes.shape({ name: PropTypes.string, href: PropTypes.string }),
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
  // Why this session is open, under the header.
  notice: PropTypes.node,
  // What a screen reader calls the drawer.
  ariaLabel: PropTypes.string,
};

export default TracesDrawer;
