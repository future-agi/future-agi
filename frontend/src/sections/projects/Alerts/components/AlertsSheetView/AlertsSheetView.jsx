import {
  Alert,
  Box,
  Button,
  Drawer,
  Grid,
  IconButton,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import React, {
  lazy,
  Suspense,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useLocation, useNavigate } from "react-router-dom";
import BackButton from "src/sections/develop-detail/Common/BackButton";
import SvgColor from "src/components/svg-color";
import TracingControls from "src/sections/projects/LLMTracing/TracingControls";
import AlertDateRangeStrip from "../AlertDateRangeStrip";
import {
  alertChartSeriesName,
  computeStaticChartBounds,
  getAlertChartXAxisRange,
  getCompareChartConfig,
  getDefaultDateRange,
  getSimpleLineChartConfig,
} from "../../common";
import { staticThresholdBands } from "../../alertThresholdBands";
import AlertsChart from "../AlertsChart";
import DuplicateAlert from "../DuplicateALert";
import { useQuery } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";
import { useMuteAlertsMutation } from "../../useMuteAlerMutation";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAlertStore } from "../../store/useAlertStore";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { VIEWER_CANT_CREATE_ALERTS } from "src/sections/projects/runPermission";
import { useAlertSheetView } from "../../store/useAlertSheetView";
import { AlertTableSkeleton } from "../AlertSkeletons";
import { isAlertMuted, isTopicAlert } from "../../common";
import { topicAlertIsEditable, topicAlertLink } from "../../alertTraceLink";
import {
  keepPreviousGraphDataForMonitor,
  MONITOR_GRAPH_ERROR_MESSAGE,
  monitorGraphDisplayState,
  monitorGraphRequestConfig,
} from "../../../monitor_graph_read";
const Issues = lazy(() => import("./Issues"));
const AlertDetails = lazy(() => import("./AlertDetails"));

export default function AlertsSheetView() {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const role = useContext(AuthContext)?.role;
  const canManageAlerts = role
    ? Boolean(RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role])
    : true;
  const {
    openCreateAlerts,
    openSheetView,
    handleCloseSheetView,
    handleProjectChange,
    handleStartCreatingAlerts,
    handleChangeAlertType,
    setCurrentTab,
    setOpenCreateAlerts,
    mainPage,
    refreshGrid: refreshMainGrid,
  } = useAlertStore();
  const {
    handleViewTrace,
    alertRuleDetails,
    refreshGrid,
    setAlertRuleDetails,
  } = useAlertSheetView();
  const [dateFilter, setDateFilter] = useState(getDefaultDateRange());
  const [duplicateModal, setDuplicateModal] = useState(false);
  const retainedGraphDataRef = useRef();
  const { mutate: mutateAlerts, isPending: isMutingAlerts } =
    useMuteAlertsMutation({
      onSuccessCallback: () => {
        refreshGrid();
        refreshMainGrid();
      },
    });
  const hasLoadedAlertDetails = Boolean(
    openSheetView &&
      alertRuleDetails?.id != null &&
      String(alertRuleDetails.id) === String(openSheetView),
  );
  const matchingAlertDetails = hasLoadedAlertDetails ? alertRuleDetails : null;
  const alertIsMuted = isAlertMuted(matchingAlertDetails);
  // The trace link is built from the details response (project, filters,
  // window), so the button waits for it rather than silently doing nothing.
  const canViewTrace =
    hasLoadedAlertDetails && Boolean(alertRuleDetails?.project);
  const navigate = useNavigate();
  // Its chart and its rule are on the topic page; the server refuses both
  // here. Gate on hasLoadedAlertDetails so a late answer for another alert
  // never drives topic state or fires a chart query.
  const isTopic = hasLoadedAlertDetails && isTopicAlert(alertRuleDetails);

  // The edit/duplicate drawer names its preview chart (legend and y-axis unit)
  // from the store's alertType, so start it on this alert's own metric.
  const syncAlertTypeWithRule = () => {
    if (hasLoadedAlertDetails && alertRuleDetails?.metricType) {
      handleChangeAlertType(alertRuleDetails.metricType);
    }
  };

  const handleDuplicateAlert = () => {
    setDuplicateModal(false);
    syncAlertTypeWithRule();
    handleStartCreatingAlerts();
  };

  const {
    data: latestGraphData,
    dataUpdatedAt: graphReadAt,
    isError: isGraphError,
    isFetching: isGraphFetching,
    refetch: refetchGraph,
  } = useQuery({
    queryKey: ["alert-graph", openSheetView, dateFilter],
    queryFn: ({ signal }) =>
      axiosInstance.get(
        endpoints.project.getAlertGraph(openSheetView),
        monitorGraphRequestConfig({ signal, dateFilter }),
      ),
    refetchInterval: (query) =>
      query.state.status === "error" ? false : 10 * 1000,
    // The chart is drawn from the details too (metric, thresholds), and they
    // say whether the alert has one.
    enabled: hasLoadedAlertDetails && !isTopic,
    select: (data) => data?.data,
    placeholderData: keepPreviousGraphDataForMonitor(openSheetView),
    retry: false,
  });

  useEffect(() => {
    if (latestGraphData !== undefined) {
      retainedGraphDataRef.current = {
        alertId: openSheetView,
        data: latestGraphData,
      };
    }
  }, [latestGraphData, openSheetView]);

  const retained = retainedGraphDataRef.current;
  const graphState = monitorGraphDisplayState({
    latestData: latestGraphData,
    retainedData:
      retained?.alertId === openSheetView ? retained.data : undefined,
    isError: isGraphError,
  });
  const data = graphState.data;

  // The time axis runs to the last graph read (within the selected range) and
  // the last firing, not only to the newest bucket with data. The read time
  // is rounded up to the whole minute, so a poll that brings the same buckets
  // within that minute leaves the axis end, and the chart, unchanged.
  const xAxisRange = useMemo(
    () =>
      getAlertChartXAxisRange(data, {
        dateRange: dateFilter?.dateFilter,
        lastTriggered: alertRuleDetails?.lastTriggered,
        readAt: graphReadAt || Date.now(),
      }),
    [data, dateFilter, alertRuleDetails?.lastTriggered, graphReadAt],
  );

  const [chartKey] = useState(0);

  const selectedThresHoldType = useMemo(() => {
    if (!data?.result) return null;
    if (data?.result?.alert_bar_data) {
      return "percentage_change";
    } else {
      return "static";
    }
  }, [data]);

  const { series, options } = useMemo(() => {
    if (!selectedThresHoldType || !data) {
      return { series: [], options: {} };
    }

    try {
      let chartConfig;
      const seriesName = alertChartSeriesName({
        metricType: alertRuleDetails.metricType,
        earlier: alertRuleDetails.thresholdRule === "earlier",
      });

      if (selectedThresHoldType === "static") {
        const values = data?.result?.map((res) => res?.value) || [];
        const { min, max } = computeStaticChartBounds(values, [
          alertRuleDetails?.criticalThresholdValue,
          alertRuleDetails?.warningThresholdValue,
        ]);

        // A level saved as infinity or not-a-number comes with its words and
        // no number, and draws no line.
        const thresholds = staticThresholdBands(theme, {
          thresholdOperator: alertRuleDetails?.thresholdOperator,
          critical: {
            value: alertRuleDetails?.criticalThresholdValue,
            words: alertRuleDetails?.criticalThresholdLabel,
          },
          warning: {
            value: alertRuleDetails?.warningThresholdValue,
            words: alertRuleDetails?.warningThresholdLabel,
          },
          max,
          min,
          dangerAlpha: 0.05,
        });

        chartConfig = getSimpleLineChartConfig(
          data,
          {
            seriesName,
            unitKey: alertRuleDetails.metricType,
            thresholds,
          },
          { isDark, theme },
        );
      } else if (selectedThresHoldType === "percentage_change") {
        chartConfig = getCompareChartConfig(
          data,
          { seriesName, unitKey: alertRuleDetails.metricType },
          { isDark, theme },
        );
      }

      if (!chartConfig) return { series: [], options: {} };

      const cleanOptions = {
        ...chartConfig.options,
        annotations: {
          yaxis: chartConfig.options.annotations?.yaxis || [],
          xaxis: [],
          points: [],
        },
      };

      return {
        series: chartConfig.series,
        options: cleanOptions,
      };
    } catch (err) {
      return { series: [], options: {} };
    }
  }, [selectedThresHoldType, data, alertRuleDetails, isDark]);

  // Render chart with proper loading states. The points sit at their true
  // instants; the axis labels and the tooltip's time print the browser's
  // local time, where ApexCharts would print UTC.
  const renderChart = () => {
    return (
      <AlertsChart
        key={`${selectedThresHoldType}-${chartKey}`}
        series={series}
        options={{
          ...options,
          xaxis: {
            type: "datetime",
            convertedCatToNumeric: false, // include this explicitly
            ...xAxisRange,
            labels: {
              datetimeUTC: false,
              style: { fontSize: "11px", colors: theme.palette.text.tertiary },
            },
          },
          tooltip: { ...options.tooltip, x: { format: "dd MMM HH:mm" } },
        }}
      />
    );
  };

  const { pathname } = useLocation();
  const mountPathnameRef = useRef(pathname);
  const closeSheetOnLeaveRef = useRef();
  closeSheetOnLeaveRef.current = () => {
    if (!openSheetView) return;
    if (mainPage) {
      handleProjectChange(null);
    }
    handleCloseSheetView();
    setAlertRuleDetails(null);
  };

  useEffect(() => {
    if (pathname !== mountPathnameRef.current) {
      closeSheetOnLeaveRef.current?.();
    }
  }, [pathname]);

  useEffect(() => () => closeSheetOnLeaveRef.current?.(), []);

  useEffect(() => {
    if (!hasLoadedAlertDetails) return;
    trackEvent(Events.alertConfigLoaded, {
      [PropertyName.id]: alertRuleDetails.id,
    });
  }, [hasLoadedAlertDetails, alertRuleDetails?.id]);

  const handleEditClick = () => {
    if (!hasLoadedAlertDetails) {
      return;
    }
    if (isTopic) {
      // Opens the topic page with its alert editor; leaving this page closes
      // the sheet.
      trackEvent(Events.alertEditClicked, {
        [PropertyName.id]: alertRuleDetails.id,
      });
      navigate(topicAlertLink(alertRuleDetails, { action: "watch" }));
      return;
    }
    if (mainPage && alertRuleDetails?.project) {
      handleProjectChange(alertRuleDetails.project);
    }
    trackEvent(Events.alertEditClicked, {
      [PropertyName.id]: alertRuleDetails.id,
    });
    syncAlertTypeWithRule();
    setCurrentTab(1);
    setOpenCreateAlerts(true);
  };

  const handleViewTraceClick = () => {
    if (!canViewTrace) return;
    trackEvent(Events.alertViewTracesClicked, {
      [PropertyName.id]: alertRuleDetails.id,
    });
    handleViewTrace();
    handleCloseSheetView();
    setAlertRuleDetails(null);
  };

  const handleToggleMute = () => {
    if (openSheetView && hasLoadedAlertDetails) {
      trackEvent(Events.alertMuteClicked, {
        [PropertyName.list]: [openSheetView],
        [PropertyName.toggle]: alertIsMuted ? "Unmute" : "Mute",
        [PropertyName.source]: "alert_edit",
      });
      mutateAlerts({
        ids: [openSheetView],
        is_mute: !alertIsMuted,
      });
    }
  };
  return (
    <>
      <Drawer
        anchor={"bottom"}
        open={!!openSheetView && !openCreateAlerts}
        onClose={() => {
          if (mainPage) {
            handleProjectChange(null);
          }
          handleCloseSheetView();
          setAlertRuleDetails(null);
        }}
        PaperProps={{
          sx: {
            height: "100vh",
            maxHeight: "100vh",
            overflow: "auto",
            borderRadius: "0 !important",
            padding: theme.spacing(2, 2.5),
            paddingTop: 0,
            [theme.breakpoints.down("sm")]: { overflowX: "hidden" },
          },
        }}
        ModalProps={{
          hideBackdrop: true,
        }}
      >
        <Stack direction={"column"}>
          <Stack
            sx={{
              position: "sticky",
              top: 0,
              backgroundColor: "background.paper",
              zIndex: 20,
              paddingTop: theme.spacing(2),
            }}
          >
            <Stack
              direction={"row"}
              justifyContent={"space-between"}
              alignItems={"center"}
              gap={1}
              sx={{
                mb: 2,
                minWidth: 0,
              }}
            >
              <Stack
                direction={"row"}
                gap={1}
                alignItems={"center"}
                sx={{ minWidth: 0, flex: 1 }}
              >
                <BackButton
                  onBack={() => {
                    if (mainPage) {
                      handleProjectChange(null);
                    }
                    handleCloseSheetView();
                    setAlertRuleDetails(null);
                  }}
                />
                <Typography
                  variant="m3"
                  color={"text.primary"}
                  fontWeight={"fontWeightSemiBold"}
                  title={matchingAlertDetails?.name || undefined}
                  sx={{ minWidth: 0, overflowWrap: "anywhere" }}
                >
                  {matchingAlertDetails?.name}
                </Typography>
              </Stack>
              <IconButton
                data-alert-sheet-action="close"
                sx={{ flexShrink: 0 }}
                onClick={() => {
                  if (mainPage) {
                    handleProjectChange(null);
                  }
                  handleCloseSheetView();
                  setAlertRuleDetails(null);
                }}
              >
                <SvgColor
                  sx={{
                    bgcolor: "text.primary",
                  }}
                  src="/assets/icons/ic_close.svg"
                />
              </IconButton>
            </Stack>
            <Stack
              direction={"row"}
              alignItems={"center"}
              justifyContent={"space-between"}
              sx={{
                mb: 2,
                // On a phone the buttons wrap under the date controls.
                flexWrap: { xs: "wrap", md: "nowrap" },
                rowGap: { xs: 1.5, md: 0 },
              }}
            >
              <Box
                sx={{
                  width: {
                    xs: "100%",
                    sm: "80%",
                    md: "50%",
                  },
                }}
              >
                {/* The range is the chart's, which a topic alert has not here. */}
                {!isTopic && (
                  <AlertDateRangeStrip wrapOnPhone>
                    <TracingControls
                      dateFilter={dateFilter}
                      setDateFilter={setDateFilter}
                    />
                  </AlertDateRangeStrip>
                )}
              </Box>
              <Stack
                direction={"row"}
                alignItems={"center"}
                gap={1.5}
                sx={{ flexWrap: { xs: "wrap", md: "nowrap" } }}
              >
                {(() => {
                  const wrapViewerAction = (node) =>
                    canManageAlerts ? (
                      node
                    ) : (
                      <Tooltip title={VIEWER_CANT_CREATE_ALERTS}>
                        <span>{node}</span>
                      </Tooltip>
                    );
                  return (
                    <>
                      {wrapViewerAction(
                        <Button
                          variant="outlined"
                          size="small"
                          data-alert-sheet-action={
                            alertIsMuted ? "unmute" : "mute"
                          }
                          startIcon={
                            alertIsMuted ? (
                              <SvgColor src="/assets/icons/ic_mute.svg" />
                            ) : (
                              <SvgColor src="/assets/icons/ic_unmute.svg" />
                            )
                          }
                          disabled={
                            isMutingAlerts ||
                            !canManageAlerts ||
                            !hasLoadedAlertDetails
                          }
                          onClick={handleToggleMute}
                        >
                          {alertIsMuted ? "Unmute" : "Mute"}
                        </Button>,
                      )}
                      {/* A topic has one alert for a condition: a copy would
                          only send every message twice. */}
                      {!isTopic &&
                        wrapViewerAction(
                          <Button
                            variant="outlined"
                            size="small"
                            data-alert-sheet-action="duplicate"
                            startIcon={
                              <SvgColor src="/assets/icons/ic_duplicate.svg" />
                            }
                            disabled={!canManageAlerts}
                            onClick={() => setDuplicateModal(true)}
                          >
                            Duplicate
                          </Button>,
                        )}
                      <Button
                        variant="outlined"
                        size="small"
                        data-alert-sheet-action="view-trace"
                        startIcon={
                          <SvgColor src="/assets/icons/custom/eye.svg" />
                        }
                        disabled={!canViewTrace}
                        onClick={handleViewTraceClick}
                      >
                        View Trace
                      </Button>
                      {(!isTopic || topicAlertIsEditable(alertRuleDetails)) &&
                        wrapViewerAction(
                          <Button
                            variant="outlined"
                            size="small"
                            data-alert-sheet-action="edit"
                            startIcon={
                              <SvgColor src="/assets/icons/ic_edit.svg" />
                            }
                            disabled={
                              !hasLoadedAlertDetails || !canManageAlerts
                            }
                            onClick={handleEditClick}
                          >
                            Edit Rule
                          </Button>,
                        )}
                    </>
                  );
                })()}
              </Stack>
            </Stack>
          </Stack>
          {isTopic && (
            <Alert
              severity="info"
              sx={{ mb: 2 }}
              action={
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => navigate(topicAlertLink(alertRuleDetails))}
                >
                  {alertRuleDetails.metric ? "Open topic" : "Open Topics"}
                </Button>
              }
            >
              {alertRuleDetails.metric
                ? "This alert watches a topic. Its chart is on the topic's page."
                : "This alert watches the project's topics. Its numbers are in Topics."}
            </Alert>
          )}
          {!isTopic && graphState.showError && (
            <Alert
              severity="error"
              sx={{ mb: 2 }}
              action={
                <Button
                  color="inherit"
                  size="small"
                  disabled={isGraphFetching}
                  onClick={() => refetchGraph()}
                >
                  {isGraphFetching ? "Retrying…" : "Retry"}
                </Button>
              }
            >
              {MONITOR_GRAPH_ERROR_MESSAGE}
            </Alert>
          )}
          {!isTopic && graphState.showGraph && renderChart()}
          <Grid
            container
            sx={{
              borderTop: "1px solid",
              borderColor: "divider",
              backgroundColor: "background.paper",
              zIndex: 2,
              mb: 2,
            }}
          >
            <Grid
              item
              md={8.5}
              xs={12}
              sx={{
                // Below md the rule details sit under the issues, not beside.
                borderRight: { xs: "none", md: "1px solid" },
                borderColor: "divider",
                minHeight: "400px",
                overflow: "auto",
                // The grid owns horizontal scrolling, not the whole panel.
                [theme.breakpoints.down("sm")]: {
                  minWidth: 0,
                  overflow: "visible",
                },
              }}
            >
              {/* Left side - Table area */}
              <Box p={2}>
                <Suspense fallback={<AlertTableSkeleton />}>
                  <Issues />
                </Suspense>
              </Box>
            </Grid>

            <Grid
              item
              md={3.5}
              xs={12}
              sx={{
                minHeight: "400px",
                overflow: "auto",
                backgroundColor: "background.paper",
                borderTop: { xs: "1px solid", md: "none" },
                borderColor: "divider",
              }}
            >
              {/* Right side - Details */}
              <Box p={2}>
                <Suspense
                  fallback={
                    <Skeleton
                      animation="wave"
                      variant="rounded"
                      width={"100%"}
                      height={500}
                    />
                  }
                >
                  <AlertDetails />
                </Suspense>
              </Box>
            </Grid>
          </Grid>
        </Stack>
      </Drawer>
      <DuplicateAlert
        open={duplicateModal}
        onClose={() => setDuplicateModal(false)}
        onAction={handleDuplicateAlert}
      />
    </>
  );
}
