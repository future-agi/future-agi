import React from "react";
import {
  Box,
  Drawer,
  Typography,
  Chip,
  useTheme,
  Tabs,
  Tab,
  Skeleton,
} from "@mui/material";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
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
import { useTraceDrawerStore } from "./useTraceDrawerStore";
import { formatMs } from "src/utils/utils";
import InlineAnnotator from "src/components/InlineAnnotator";
import { CaptureCoverageNotice } from "src/components/traceDetail/TraceDetailPanel";
import { useWorkspace } from "src/contexts/WorkspaceContext";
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
  userIdForUserMode,
  navigationContext,
}) => {
  const theme = useTheme();
  const { projectId, observeId } = useParams();
  const projectIdToUse = projectId || observeId;
  const sessionId = rowData?.session_id;
  const [currentSessionId, setCurrentSessionId] = React.useState(null);
  const [navigationDirection, setNavigationDirection] = React.useState(null);
  const [activeTab, setActiveTab] = React.useState(0);
  const { viewType, setViewType } = useTraceDrawerStore();

  const activeSessionId = currentSessionId || sessionId;
  const { currentWorkspaceId } = useWorkspace();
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
      return readQuery(
        endpoints.project.traceSessionQuery(activeSessionId),
        {
          params: {
            page_number: pageParam,
            page_size: 10,
            ...(userIdForUserMode ? { user_id: userIdForUserMode } : {}),
            ...(navigationContext !== undefined
              ? { navigation_context: JSON.stringify(navigationContext) }
              : {}),
          },
        },
      );
    },
    getNextPageParam: (page, _, pageParams) => {
      return page.data?.result?.next ? pageParams + 1 : null;
    },
    initialPageParam: 0,
    enabled: Boolean(activeSessionId) && contextInScope,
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
  // Each run gets an id; a session change or close bumps it, which stops an
  // in-flight loop after its current page.
  const loadAllRun = React.useRef(0);
  const [loadingAll, setLoadingAll] = React.useState(false);
  const stopLoadAll = () => {
    loadAllRun.current += 1;
    setLoadingAll(false);
  };
  const handleLoadAll = async () => {
    if (
      loadingAll ||
      !contextInScope ||
      (hasListContext && isPlaceholderData)
    ) {
      return;
    }
    const run = loadAllRun.current + 1;
    loadAllRun.current = run;
    setLoadingAll(true);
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
      if (run === loadAllRun.current) setLoadingAll(false);
    }
  };

  // useScrollEnd attaches its listener only when these deps change; the ref
  // moves when the tab switches and when SessionConversation remounts.
  const scrollRef = useScrollEnd(() => {
    if (
      !contextInScope ||
      (hasListContext && isPlaceholderData) ||
      isFetchingNextPage ||
      isLoading ||
      loadingAll
    ) {
      return;
    }
    fetchNextPage();
  }, [
    contextInScope,
    hasListContext,
    isPlaceholderData,
    isFetchingNextPage,
    isLoading,
    loadingAll,
    activeTab,
    activeSessionId,
  ]);

  const sessionMetadata =
    _traceDetail?.pages[0]?.data?.result?.session_metadata;
  const captureCoverage =
    _traceDetail?.pages[0]?.data?.result?.capture_coverage;
  const traces =
    _traceDetail?.pages?.reduce((acc, page) => {
      logger.debug({ page });
      return [...acc, ...page.data.result.response];
    }, []) || [];

  // On an infinite query, refetch() only re-reads pages already loaded. When a
  // later page failed, retry that page; refetch only when nothing is loaded.
  const handleRetry = () => {
    if (traces.length > 0 && canLoadMore) {
      fetchNextPage({ cancelRefetch: false });
      return;
    }
    refetch();
  };

  const handleTraceNavigation = (direction) => {
    const sessionIdKey =
      direction === "next" ? "next_session_id" : "previous_session_id";
    const targetId = sessionMetadata?.[sessionIdKey];

    if (targetId) {
      stopLoadAll();
      setNavigationDirection(direction);
      setCurrentSessionId(targetId);
    }
  };

  const hasNextTrace = Boolean(sessionMetadata?.next_session_id);
  const hasPrevTrace = Boolean(sessionMetadata?.previous_session_id);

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

  const covered = useDrawerCovered(open);

  React.useEffect(() => {
    if (!isFetching && navigationDirection) {
      setNavigationDirection(null);
    }
  }, [isFetching, navigationDirection]);

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={handleClose}
      BackdropProps={{ invisible: true }}
      sx={{
        ...coveredDrawerSx(covered),
        width: "97.5vw",
        flexShrink: 0,
        "& .MuiDrawer-paper": {
          width: "97.5vw",
          backgroundColor: "background.paper",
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
            isNextLoading={isNextLoading}
            isPrevLoading={isPrevLoading}
          />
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
                  icon={<Iconify icon="solar:clock-circle-linear" width={14} />}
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
                    icon={<Iconify icon="solar:user-linear" width={14} />}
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
              sx={{ boxShadow: "none",
                "& .MuiTab-root": {
                  paddingX: 1.75,
                },
              }}
            >
              <Tab
                icon={
                  <SvgColor
                    sx={{ width: "16px" }}
                    src={"/assets/icons/ic_message.svg"}
                  />
                }
                iconPosition="start"
                label="Session History"
                {...a11yProps(0)}
              />
              <Tab
                icon={<Iconify icon="solar:chart-square-bold" width={16} />}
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
    </Drawer>
  );
};

TracesDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  rowData: PropTypes.object,
  userIdForUserMode: PropTypes.string,
  navigationContext: PropTypes.object,
};

export default TracesDrawer;
