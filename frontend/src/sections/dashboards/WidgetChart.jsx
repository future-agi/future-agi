import { statusColors } from "src/utils/runStatus";
import React, { useContext, useEffect, useMemo, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import ChartLegend from "./ChartLegend";
import ReactApexChart from "react-apexcharts";
import { useTheme } from "@mui/material/styles";
import { useDashboardQuery } from "src/hooks/useDashboards";
import {
  escapeHtml,
  formatBucketTimestamp,
  formatValueWithConfig,
  fromAxisConfigPayload,
  getAutoDecimals,
  getBucketDateFormat,
  getExactDashboardResult,
  getDashboardMetricSeriesState,
  getPlottedChartSeries,
  getChartTimeWindow,
  getTableBucketPlan,
  describeTableBuckets,
  isDenseChartSeries,
  getChartMarkerSizes,
  isAbsentChartPoint,
  isDistributionQuery,
  isSubDayGranularity,
  patchApexTimeScaleMidnightTick,
  buildHorizontalBarRows,
  getSeriesScalar,
  getSuggestedUnitConfig,
  getUnitRendering,
  getYAxisRangeWarning,
  getTopSeriesIndices,
  getVisibleIndices,
  resolveWidgetAxisPlan,
  groupPieSeries,
  resolveSavedSelection,
  seriesHasDataPoints,
} from "./widgetUtils";
import WidgetPieCharts from "./WidgetPieCharts";
import WidgetScoreDistribution from "./WidgetScoreDistribution";
import DerivedMetricCardContext from "./DerivedMetricCardContext";
import {
  isPinnedWindowExcluded,
  toTimeRangePayload,
} from "./dashboardDateRange";
import {
  AGGREGATION_POLLING_PAUSED_MESSAGE,
  AGGREGATION_REQUEST_TIMEOUT_MS,
  AGGREGATION_PREPARING_MESSAGE,
  QUERY_FAILED_RETRY_MESSAGE,
  createAggregationPollController,
  getAggregationRefreshState,
  getExactAggregationReadState,
  getQueryCompletedAt,
} from "src/utils/queryReadState";
import { NO_DATA_FOR_RANGE_MESSAGE } from "./constants";
import useClampedChartTooltips from "./hooks/useClampedChartTooltips";
import {
  dashboardWidgetQueryKey,
  getCalendarDayCacheScope,
  getFreshCachedWidgetQuery,
  invalidateCachedWidgetQuery,
  setCachedWidgetQuery,
  useNearViewport,
} from "./hooks/useDashboardWidgetQueryCache";
import ContentSkeleton from "src/components/content-skeleton";
import { seriesColors } from "src/theme/data-colors";
import {
  buildChartSeriesColorMap,
  buildSeriesColorMap,
  getSeriesColor,
} from "./chartColors";

const CHART_HEIGHT_FALLBACK = 280;
function getApexType(chartType) {
  const map = {
    line: "line",
    stacked_line: "area",
    column: "bar",
    stacked_column: "bar",
    bar: "bar",
    stacked_bar: "bar",
    pie: "pie",
  };
  return map[chartType] || "line";
}

function QueryReadStatus({
  unavailable,
  hasSnapshot,
  retryUnavailable,
  pollingPaused,
  omittedGroups = 0,
}) {
  if (!unavailable || (hasSnapshot && !retryUnavailable && !pollingPaused)) {
    if (!omittedGroups) return null;
    return (
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ width: "100%", px: 1, pt: 0.5, textAlign: "center" }}
      >
        {omittedGroups === 1
          ? "1 group with a link is not shown because it could not be checked for private recordings."
          : `${omittedGroups} groups with links are not shown because they could not be checked for private recordings.`}
      </Typography>
    );
  }

  return (
    <Typography
      role="status"
      variant="caption"
      color="text.secondary"
      sx={{ width: "100%", px: 1, pt: 0.5, textAlign: "center" }}
    >
      {retryUnavailable
        ? QUERY_FAILED_RETRY_MESSAGE
        : pollingPaused
          ? AGGREGATION_POLLING_PAUSED_MESSAGE
          : AGGREGATION_PREPARING_MESSAGE}
    </Typography>
  );
}

QueryReadStatus.propTypes = {
  unavailable: PropTypes.bool,
  hasSnapshot: PropTypes.bool,
  retryUnavailable: PropTypes.bool,
  pollingPaused: PropTypes.bool,
  omittedGroups: PropTypes.number,
};

const getDashboardSnapshot = (response, signature) => {
  const result = getExactDashboardResult(response);
  if (!result) return null;

  return {
    signature,
    result,
    exact: result.query_exact !== false,
    updatedAt: getQueryCompletedAt(response),
  };
};

export default function WidgetChart({
  widget,
  dashboardId,
  globalDateRange,
  refreshRequestId = 0,
  onQuerySettled,
  onRestoreSavedWindow,
}) {
  const theme = useTheme();
  const queryClient = useContext(QueryClientContext);
  const queryMutation = useDashboardQuery();
  const mutateDashboardQuery = queryMutation.mutate;
  const rawQueryConfig = widget.query_config;
  // If globalDateRange is provided, override the widget's time range
  const queryConfig = useMemo(() => {
    if (!rawQueryConfig) return rawQueryConfig;
    const timeOverride = toTimeRangePayload(globalDateRange);
    if (!timeOverride) return rawQueryConfig;
    return {
      ...rawQueryConfig,
      time_range: timeOverride,
    };
  }, [rawQueryConfig, globalDateRange]);
  const chartConfig = widget.chart_config || {};
  const chartType = chartConfig.chart_type || "line";
  const axisConfig = chartConfig.axis_config
    ? fromAxisConfigPayload(chartConfig.axis_config)
    : null;

  const apexType = getApexType(chartType);
  const isStacked = chartType.startsWith("stacked_");
  const isHorizontal = chartType === "bar" || chartType === "stacked_bar";
  const isPie = chartType === "pie";
  const isTable = chartType === "table";
  const isMetricCard = chartType === "metric";
  const isLineChart = apexType === "line";
  // The query mode decides the response shape (score buckets, not time
  // buckets), so it decides the render path whatever chart type is saved.
  const isDistribution = isDistributionQuery(queryConfig);

  // Measure container height so charts fill available space
  const containerRef = useRef(null);
  const [chartHeight, setChartHeight] = useState(CHART_HEIGHT_FALLBACK);

  // Mounted on first render, so this doubles as the tooltip observer's root.
  useClampedChartTooltips(containerRef, containerRef);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const h = entry.contentRect.height;
        if (h > 20) setChartHeight(Math.round(h));
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Re-query whenever the effective query config changes (including
  // metric aggregation/value type), or when global date override changes.
  const querySignature = useMemo(
    () => JSON.stringify(queryConfig || {}),
    [queryConfig],
  );
  const queryStructureSignature = useMemo(
    () =>
      JSON.stringify(
        queryConfig ? { ...queryConfig, time_range: undefined } : {},
      ),
    [queryConfig],
  );
  const hasRunnableQuery = Boolean(queryConfig?.metrics?.length);
  const calendarDayCacheScope = getCalendarDayCacheScope(queryConfig);
  const queryCacheKey = useMemo(
    () => dashboardWidgetQueryKey(querySignature, calendarDayCacheScope),
    [querySignature, calendarDayCacheScope],
  );
  const hasEnteredViewport = useNearViewport(containerRef, hasRunnableQuery);
  // Mutation data can be pre-seeded by a caller/query cache on first mount.
  // Subsequent responses are accepted only through the exactness gate below.
  const initialCachedResponse =
    queryMutation.data || !hasRunnableQuery
      ? null
      : getFreshCachedWidgetQuery(queryClient, queryCacheKey);
  const initialResponse = queryMutation.data || initialCachedResponse;
  const initialSnapshot = getDashboardSnapshot(initialResponse, querySignature);
  const [lastRenderableSnapshot, setLastRenderableSnapshot] =
    useState(initialSnapshot);
  const [lastRequestIdentity, setLastRequestIdentity] = useState(() => ({
    signature: querySignature,
    structureSignature: queryStructureSignature,
    refreshRequestId,
  }));
  if (
    lastRequestIdentity.signature !== querySignature ||
    lastRequestIdentity.refreshRequestId !== refreshRequestId
  ) {
    const isRelativeManualRefresh =
      refreshRequestId > lastRequestIdentity.refreshRequestId &&
      queryStructureSignature === lastRequestIdentity.structureSignature;
    if (
      isRelativeManualRefresh &&
      lastRenderableSnapshot &&
      lastRenderableSnapshot.signature === lastRequestIdentity.signature
    ) {
      setLastRenderableSnapshot({
        ...lastRenderableSnapshot,
        signature: querySignature,
      });
    }
    setLastRequestIdentity({
      signature: querySignature,
      structureSignature: queryStructureSignature,
      refreshRequestId,
    });
  }
  const [latestOutcome, setLatestOutcome] = useState(() => ({
    signature: querySignature,
    unavailable: Boolean(initialResponse && !initialSnapshot),
    retryUnavailable: false,
    pollingPaused: false,
  }));
  const [acknowledgedRequest, setAcknowledgedRequest] = useState(() =>
    initialResponse ? { signature: querySignature, refreshRequestId } : null,
  );
  const previousRefreshRequestRef = useRef(refreshRequestId);
  const pendingDeferredRefreshRef = useRef(null);
  const onQuerySettledRef = useRef(onQuerySettled);
  onQuerySettledRef.current = onQuerySettled;

  useEffect(() => {
    if (!queryConfig?.metrics?.length) return undefined;

    // Refresh can also move the dashboard window, so a new request id counts
    // as a manual refresh even when the query signature changed with it.
    const isManualRefresh =
      refreshRequestId > previousRefreshRequestRef.current;
    previousRefreshRequestRef.current = refreshRequestId;

    if (!hasEnteredViewport) {
      if (isManualRefresh) {
        invalidateCachedWidgetQuery(queryClient, queryCacheKey);
        pendingDeferredRefreshRef.current = querySignature;
        onQuerySettledRef.current?.({
          dashboardId,
          widgetId: widget.id,
          refreshRequestId,
          manualRefresh: true,
          exact: true,
          pollingPaused: false,
          updatedAt: null,
        });
      } else if (pendingDeferredRefreshRef.current !== querySignature) {
        pendingDeferredRefreshRef.current = null;
      }
      return undefined;
    }

    const shouldForceRefresh =
      isManualRefresh || pendingDeferredRefreshRef.current === querySignature;
    pendingDeferredRefreshRef.current = null;

    if (!shouldForceRefresh) {
      const cachedResponse = getFreshCachedWidgetQuery(
        queryClient,
        queryCacheKey,
      );
      const cachedSnapshot = getDashboardSnapshot(
        cachedResponse,
        querySignature,
      );
      if (cachedSnapshot) {
        setLastRenderableSnapshot(cachedSnapshot);
        setAcknowledgedRequest({ signature: querySignature, refreshRequestId });
        setLatestOutcome({
          signature: querySignature,
          unavailable: false,
          retryUnavailable: false,
          pollingPaused: false,
        });
        onQuerySettledRef.current?.({
          dashboardId,
          widgetId: widget.id,
          refreshRequestId,
          manualRefresh: false,
          exact: cachedSnapshot.exact,
          pollingPaused: false,
          updatedAt: cachedSnapshot.exact
            ? cachedSnapshot.updatedAt || null
            : null,
        });
        return undefined;
      }
    }

    let active = true;
    let pollTimer = null;
    let requestTimer = null;
    let requestController = null;
    let requestGeneration = 0;
    const pollingController = createAggregationPollController();
    let refreshWasQueued = false;
    let settled = false;

    const settle = (snapshot, exact, pollingPaused = false) => {
      if (!active || settled) return;
      settled = true;
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
      if (requestTimer !== null) {
        window.clearTimeout(requestTimer);
        requestTimer = null;
      }
      requestController?.abort();
      requestController = null;
      onQuerySettledRef.current?.({
        dashboardId,
        widgetId: widget.id,
        refreshRequestId,
        manualRefresh: isManualRefresh,
        exact,
        pollingPaused,
        updatedAt: exact ? snapshot?.updatedAt || null : null,
      });
    };

    const schedulePoll = () => {
      if (!active || pollTimer !== null) return;
      pollingController.start();
      const delay = pollingController.nextDelay();
      if (delay === false) {
        const pollingPaused =
          pollingController.getTerminationReason() === "poll_budget";
        setLatestOutcome({
          signature: querySignature,
          unavailable: true,
          retryUnavailable: !pollingPaused,
          pollingPaused,
        });
        settle(null, false, pollingPaused);
        return;
      }
      pollTimer = window.setTimeout(() => {
        pollTimer = null;
        pollingController.recordAttempt();
        executeQuery(false);
      }, delay);
    };

    const executeQuery = (refresh) => {
      const generation = requestGeneration + 1;
      requestGeneration = generation;
      requestController?.abort();
      const controller = new AbortController();
      requestController = controller;
      if (requestTimer !== null) window.clearTimeout(requestTimer);

      const handleQueuedTransportFailure = () => {
        const exhausted = !pollingController.recordFailure();
        setLatestOutcome({
          signature: querySignature,
          unavailable: true,
          retryUnavailable: exhausted,
          pollingPaused: false,
        });
        if (exhausted) settle(null, false);
        else schedulePoll();
      };

      requestTimer = window.setTimeout(() => {
        if (!active || settled || generation !== requestGeneration) return;
        requestGeneration += 1;
        requestTimer = null;
        controller.abort();
        if (refreshWasQueued) {
          handleQueuedTransportFailure();
          return;
        }
        setLatestOutcome({
          signature: querySignature,
          unavailable: true,
          retryUnavailable: true,
          pollingPaused: false,
        });
        settle(null, false);
      }, AGGREGATION_REQUEST_TIMEOUT_MS);

      const acceptResponse = () => {
        if (!active || settled || generation !== requestGeneration)
          return false;
        if (requestTimer !== null) {
          window.clearTimeout(requestTimer);
          requestTimer = null;
        }
        if (requestController === controller) requestController = null;
        return true;
      };

      mutateDashboardQuery(
        { queryConfig, refresh, signal: controller.signal },
        {
          onSuccess: (response) => {
            if (!acceptResponse()) return;
            setAcknowledgedRequest({
              signature: querySignature,
              refreshRequestId,
            });
            const snapshot = getDashboardSnapshot(response, querySignature);
            const { isRefreshing, refreshFailed, isQueued } =
              getAggregationRefreshState(response);
            const readState = getExactAggregationReadState(response);
            pollingController.recordSuccess();
            if (snapshot) setLastRenderableSnapshot(snapshot);

            if (
              isRefreshing &&
              !refreshFailed &&
              (snapshot || readState === "pending")
            ) {
              setLatestOutcome({
                signature: querySignature,
                unavailable: !snapshot,
                retryUnavailable: false,
                pollingPaused: false,
              });
              refreshWasQueued = true;
              if (isQueued) {
                // Open the window first so the note is not cleared by start().
                pollingController.start();
                pollingController.noteQueued();
              }
              schedulePoll();
              return;
            }
            if (refreshFailed) {
              setLatestOutcome({
                signature: querySignature,
                unavailable: true,
                retryUnavailable: true,
                pollingPaused: false,
              });
              settle(snapshot, false);
              return;
            }
            if (snapshot) {
              setCachedWidgetQuery(queryClient, queryCacheKey, response);
              setLatestOutcome({
                signature: querySignature,
                unavailable: false,
                retryUnavailable: false,
                pollingPaused: false,
              });
              settle(snapshot, snapshot.exact);
              return;
            }
            // Sampled, degraded, unmarked and otherwise malformed terminal
            // bodies are failures, not long-running exact work. Keep any
            // prior exact snapshot visible and offer one finite retry state.
            setLatestOutcome({
              signature: querySignature,
              unavailable: true,
              retryUnavailable: true,
              pollingPaused: false,
            });
            settle(null, false);
          },
          onError: () => {
            if (!acceptResponse()) return;
            if (refreshWasQueued) {
              handleQueuedTransportFailure();
              return;
            }
            setLatestOutcome({
              signature: querySignature,
              unavailable: true,
              retryUnavailable: true,
              pollingPaused: false,
            });
            settle(null, false);
          },
        },
      );
    };

    executeQuery(shouldForceRefresh);

    return () => {
      active = false;
      requestGeneration += 1;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      if (requestTimer !== null) window.clearTimeout(requestTimer);
      requestController?.abort();
    };
  }, [
    mutateDashboardQuery,
    dashboardId,
    hasEnteredViewport,
    queryCacheKey,
    queryClient,
    queryConfig,
    querySignature,
    refreshRequestId,
    widget.id,
  ]);

  const renderableSnapshot =
    lastRenderableSnapshot?.signature === querySignature
      ? lastRenderableSnapshot
      : null;
  const result = renderableSnapshot?.result;
  const { renderableMetrics, series } = useMemo(
    () =>
      getDashboardMetricSeriesState(result?.metrics, {
        distribution: isDistribution,
      }),
    [result?.metrics, isDistribution],
  );
  // Until a complete renderable snapshot exists, the query is unresolved—not empty. This
  // also covers the first paint before the mutation effect starts and the
  // render between changing a widget query and receiving its new response.
  const awaitingFirstResult = hasRunnableQuery && !renderableSnapshot;
  const readUnavailable =
    awaitingFirstResult ||
    (latestOutcome.signature === querySignature && latestOutcome.unavailable) ||
    (queryMutation.isError && !queryMutation.isPending);
  const retryUnavailable =
    latestOutcome.signature === querySignature &&
    latestOutcome.retryUnavailable === true;
  const pollingPaused =
    latestOutcome.signature === querySignature &&
    latestOutcome.pollingPaused === true;
  const hasAcknowledgedCurrentRequest =
    acknowledgedRequest?.signature === querySignature &&
    acknowledgedRequest?.refreshRequestId === refreshRequestId;

  // Auto-select top 10 series by total value when there are many breakdown series
  const MAX_CHART_SERIES = 10;
  const [visibleSeries, setVisibleSeries] = useState(null); // null = all visible

  // JSON-keyed so a re-created widget object doesn't needlessly re-run the effect.
  const savedVisibleSeries = chartConfig.visible_series;
  const savedVisibleKey = JSON.stringify(savedVisibleSeries ?? "__default__");

  useEffect(() => {
    if (series.length === 0) return;

    // Honor the editor's saved selection. Nothing saved, or a stale selection
    // (saved keys that match no current series), falls through to the default.
    const decision = resolveSavedSelection(savedVisibleSeries, series);
    if (decision !== undefined) {
      setVisibleSeries(decision);
      return;
    }

    if (series.length <= MAX_CHART_SERIES) {
      if (visibleSeries !== null) setVisibleSeries(null);
      return;
    }
    setVisibleSeries(getTopSeriesIndices(series, MAX_CHART_SERIES));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [series, savedVisibleKey]);

  const chartSeries = useMemo(() => {
    if (visibleSeries === null) return series;
    return series.filter((_, i) => visibleSeries.has(i));
  }, [series, visibleSeries]);

  // chartSeries[i] came from series[chartSeriesIndices[i]]. A saved side is read
  // by stable series key (getSeriesAxisKey); a series_axis map with only numeric
  // keys, as older widgets carry, is read by this unfiltered index instead.
  const chartSeriesIndices = useMemo(
    () => getVisibleIndices(series, visibleSeries),
    [series, visibleSeries],
  );

  // A missing aggregate bucket is not a zero: unstacked charts drop the null
  // points and stacked charts pad them (see getPlottedChartSeries).
  const chartTimeWindow = getChartTimeWindow(result);

  const plottedChartSeries = useMemo(
    () => getPlottedChartSeries(chartSeries, { stacked: isStacked }),
    [chartSeries, isStacked],
  );

  // Build from the full `series` list (not filtered chartSeries) so a
  // hidden series keeps its slot and its color stays put when unhidden.
  const palette = seriesColors(theme);
  const seriesColorMap = useMemo(
    () =>
      buildChartSeriesColorMap(series, palette, theme.palette.mode, chartType),
    [series, palette, theme.palette.mode, chartType],
  );
  const colorFor = (name) => getSeriesColor(name, seriesColorMap, palette);

  // Pie slices are breakdown values, which repeat across metrics. Key their
  // colours by the raw breakdown name so a given project is the same colour in
  // every pie — the composite series label differs per metric.
  const pieColorMap = useMemo(
    () =>
      buildSeriesColorMap(
        [...new Set(series.map((s) => s.breakdownName))],
        palette,
      ),
    [series, palette],
  );
  const pieColorFor = (name) => getSeriesColor(name, pieColorMap, palette);

  const isDenseSeries = isDenseChartSeries(plottedChartSeries);
  const markerSizes = useMemo(
    () =>
      getChartMarkerSizes(
        plottedChartSeries,
        isLineChart ? 5 : apexType === "area" ? 4 : 0,
      ),
    [plottedChartSeries, isLineChart, apexType],
  );

  const outOfRangeWarning = useMemo(
    () =>
      getYAxisRangeWarning(chartSeries, chartSeriesIndices, axisConfig, {
        stacked: isStacked,
        chartType,
      }),
    [chartSeries, chartSeriesIndices, axisConfig, isStacked, chartType],
  );

  const hasNoDataForRange = useMemo(
    () => !seriesHasDataPoints(chartSeries),
    [chartSeries],
  );

  // A pie needs a category to slice by. Detect that from the response rather
  // than query_config: legacy widgets may omit `breakdowns`, and a declared
  // breakdown that returns a single "total" series would still be a 100% circle.
  const pieHasBreakdown = useMemo(
    () => series.some((s) => s.breakdownName !== "total"),
    [series],
  );

  // Built from the full `series` list, not the filtered `chartSeries`: a
  // global cap can starve one metric of every slice, and groupPieSeries
  // already caps per metric. `chartSeries` is filtered by either the automatic
  // top-10 cap or a saved `visible_series`, and neither can be a pie user's
  // choice — the editor gates that toggle UI on `!isPie`, so a pie only ever
  // inherits a selection made under some other chart type.
  const pieGroups = useMemo(
    () => (isPie && pieHasBreakdown ? groupPieSeries(series) : []),
    [isPie, pieHasBreakdown, series],
  );

  // Compute Y-axis precision once from the data range so all ticks use the
  // same number of decimals (avoids "0.0 / 0.0 / 0.02" inconsistency).
  const autoDecimals = useMemo(
    () => getAutoDecimals(chartSeries),
    [chartSeries],
  );
  const leftAxisFormatConfig = useMemo(() => {
    const metrics = renderableMetrics.map(({ metric }) => metric);
    const suggested = getSuggestedUnitConfig(metrics);
    const leftAxis = axisConfig?.leftY || {};
    const metricUnits = metrics.map((m) => m?.unit ?? "");
    const isMixedUnits = new Set(metricUnits).size > 1;
    const effectiveUnit = isMixedUnits ? "" : leftAxis.unit || suggested.unit;
    return {
      ...leftAxis,
      unit: effectiveUnit,
      prefixSuffix: effectiveUnit
        ? leftAxis.prefixSuffix || suggested.prefixSuffix || "prefix"
        : suggested.prefixSuffix,
    };
  }, [axisConfig?.leftY, renderableMetrics]);

  // The metrics of a widget share its groups, so the largest count names them.
  const omittedCounts = renderableMetrics.map(
    ({ metric }) => metric?.breakdown_values_omitted || 0,
  );
  const omittedGroups = Math.max(0, ...omittedCounts);

  const isDark = theme.palette.mode === "dark";
  const makeFormatter =
    (cfg, fallbackDecimals = autoDecimals, includeUnit = true) =>
    (val) =>
      formatValueWithConfig(val, cfg, { fallbackDecimals, includeUnit });
  const formatVal = makeFormatter(leftAxisFormatConfig);

  // Some mutation adapters/interceptors can leave `isPending` true even after
  // this component's independently bounded request has timed out. Once the
  // current query scope is terminal, render the retry state instead of letting
  // the adapter's stale pending flag mask it forever.
  if (
    (!hasEnteredViewport && hasRunnableQuery && !renderableSnapshot) ||
    (queryMutation.isPending &&
      !renderableSnapshot &&
      !hasAcknowledgedCurrentRequest &&
      !retryUnavailable &&
      !pollingPaused)
  ) {
    return (
      <Box
        ref={containerRef}
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          width: "100%",
          height: "100%",
          minHeight: 0,
        }}
      >
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  const pinnedWindowExcluded =
    !readUnavailable &&
    isPinnedWindowExcluded(
      rawQueryConfig,
      globalDateRange,
      renderableMetrics.length === 1
        ? renderableMetrics[0].metric.derived_context?.run
        : undefined,
    );
  const emptyGuidance = pinnedWindowExcluded ? (
    <Stack alignItems="center" gap={1}>
      <Typography variant="body2" color="text.secondary" textAlign="center">
        This widget pins a saved run. Its saved observation at the run’s end is
        outside the dashboard date filter.
      </Typography>
      {onRestoreSavedWindow ? (
        <Button onClick={onRestoreSavedWindow}>Restore saved window</Button>
      ) : (
        <Typography variant="body2" color="text.secondary">
          Choose Default to restore the saved window.
        </Typography>
      )}
    </Stack>
  ) : null;

  if (isDistribution) {
    // Keep the last histogram on screen beside a refresh failure; with no
    // snapshot yet, the read status is the whole widget.
    const showHistogram = Boolean(renderableSnapshot) || !readUnavailable;
    return (
      <Box
        ref={containerRef}
        sx={{
          width: "100%",
          height: "100%",
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
          // A read status standing alone sits in the middle of the card, as
          // in the other widgets. Beside a histogram it stays on top, and the
          // histogram keeps the full width.
          ...(showHistogram
            ? {}
            : { justifyContent: "center", alignItems: "center" }),
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        {showHistogram && (
          <Box
            sx={{
              flex: 1,
              minHeight: 0,
              width: "100%",
              display: "flex",
              flexDirection: "column",
              "& > *": { flex: 1 },
            }}
          >
            <WidgetScoreDistribution
              series={series[0]}
              unscoredCount={renderableMetrics[0]?.metric?.unscored_count}
              color={series[0] ? colorFor(series[0].name) : undefined}
            />
          </Box>
        )}
      </Box>
    );
  }

  if (!series.length) {
    return (
      <Box
        ref={containerRef}
        sx={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          alignItems: "center",
          width: "100%",
          height: "100%",
          minHeight: 0,
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        {!readUnavailable &&
          (emptyGuidance || (
            <Typography variant="body2" color="text.disabled">
              No output for the selected inputs.
            </Typography>
          ))}
      </Box>
    );
  }

  if (hasNoDataForRange) {
    return (
      <Box
        ref={containerRef}
        sx={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          alignItems: "center",
          width: "100%",
          height: "100%",
          minHeight: 0,
          px: 2,
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        {!readUnavailable &&
          (emptyGuidance || (
            <Typography variant="body2" color="text.disabled">
              {NO_DATA_FOR_RANGE_MESSAGE}
            </Typography>
          ))}
      </Box>
    );
  }

  // Metric card — also the fallback for a pie with nothing to slice by, where
  // each metric would otherwise render as a meaningless 100%-full circle.
  if (isMetricCard || (isPie && !pieHasBreakdown)) {
    const hasPinnedMetrics = rawQueryConfig?.metrics?.some(
      (metric) => metric.type === "derived_metric" && metric.derived_run_id,
    );
    return (
      <Box
        ref={containerRef}
        sx={{
          width: "100%",
          height: "100%",
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        <Stack
          direction="row"
          gap={3}
          justifyContent="center"
          alignItems={hasPinnedMetrics ? "flex-start" : "center"}
          sx={{
            flex: 1,
            minHeight: 0,
            ...(hasPinnedMetrics
              ? { overflowY: "auto", flexWrap: "wrap", p: 1 }
              : {}),
          }}
        >
          {series.map((s, i) => {
            const responseMetric = renderableMetrics[s.metricIndex]?.metric;
            const configMetric =
              rawQueryConfig?.metrics?.find(
                (metric) =>
                  responseMetric?.id &&
                  (metric.id || metric.derived_run_id) === responseMetric.id,
              ) ||
              (rawQueryConfig?.metrics?.length === 1 &&
              renderableMetrics.length === 1
                ? rawQueryConfig.metrics[0]
                : null);
            const pinnedMetric =
              configMetric?.type === "derived_metric" &&
              configMetric.derived_run_id
                ? configMetric
                : null;
            const value = getSeriesScalar(
              s.data,
              s.aggregation,
              s.aggregateValue,
            );
            const cellConfig = s.unit
              ? { ...leftAxisFormatConfig, ...getUnitRendering(s.unit) }
              : leftAxisFormatConfig;
            const format = (number) =>
              formatValueWithConfig(number, cellConfig, {
                fallbackDecimals: autoDecimals,
              });
            // A single persisted derived-metric window can carry its 95%
            // interval; it is advisory text and never replaces the value.
            const point = s.data?.length === 1 ? s.data[0] : null;
            const hasInterval =
              value != null && point?.ci_low != null && point?.ci_high != null;
            return (
              <Box
                key={i}
                sx={{
                  textAlign: "center",
                  ...(pinnedMetric
                    ? { minWidth: 0, width: "100%", maxWidth: 560 }
                    : {}),
                }}
              >
                <Typography
                  variant="h3"
                  sx={
                    pinnedMetric
                      ? {
                          color: "text.primary",
                          fontVariantNumeric: "tabular-nums",
                        }
                      : { color: colorFor(s.name) }
                  }
                >
                  {value == null ? "—" : format(value)}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {s.name}
                </Typography>
                {hasInterval && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    display="block"
                    data-testid="metric-card-interval"
                  >
                    {`95% interval ${format(point.ci_low)} – ${format(point.ci_high)}`}
                  </Typography>
                )}
                {value != null && !hasInterval && pinnedMetric && (
                  <Typography variant="body2" color="text.secondary">
                    Point estimate only — 95% interval unavailable.
                  </Typography>
                )}
                {!pinnedMetric && value != null && point?.ci_reason && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    display="block"
                    data-testid="metric-card-interval"
                  >
                    {`No 95% interval: ${point.ci_reason.replaceAll("_", " ")}`}
                  </Typography>
                )}
                {pinnedMetric && (
                  <DerivedMetricCardContext
                    context={
                      responseMetric?.series?.length === 1
                        ? responseMetric.derived_context
                        : null
                    }
                    runId={pinnedMetric.derived_run_id}
                    point={point}
                    value={value}
                  />
                )}
              </Box>
            );
          })}
        </Stack>
      </Box>
    );
  }

  // Table
  if (isTable) {
    // Time as rows, Segments as columns
    // One row per bucket becomes thousands of rows at minute granularity, so
    // empty buckets are dropped and the remainder capped (TH-7757).
    const bucketPlan = getTableBucketPlan(series);
    const tableGranularity = result?.granularity || queryConfig?.granularity;
    const dateFmt = getBucketDateFormat(tableGranularity, {
      variant: "compact",
      series,
    });

    return (
      <Box
        ref={containerRef}
        sx={{
          overflow: "auto",
          width: "100%",
          height: "100%",
          minHeight: 0,
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        <table
          style={{
            width: "100%",
            borderCollapse: "collapse",
            fontSize: "11px",
          }}
        >
          <thead>
            <tr>
              <th
                style={{
                  textAlign: "left",
                  padding: "6px 10px",
                  fontWeight: 600,
                  fontSize: "11px",
                  color: theme.palette.text.secondary,
                  borderBottom: `2px solid ${theme.palette.divider}`,
                  position: "sticky",
                  top: 0,
                  left: 0,
                  background: theme.palette.background.paper,
                  zIndex: 3,
                  minWidth: 100,
                }}
              >
                Time
                {describeTableBuckets(bucketPlan) && (
                  <Box
                    component="span"
                    sx={{
                      display: "block",
                      fontWeight: 400,
                      fontSize: "10px",
                      color: "text.disabled",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {describeTableBuckets(bucketPlan)}
                  </Box>
                )}
              </th>
              {series.map((s, i) => (
                <th
                  key={i}
                  style={{
                    textAlign: "right",
                    padding: "6px 10px",
                    fontWeight: 500,
                    fontSize: "11px",
                    color: theme.palette.text.secondary,
                    borderBottom: `2px solid ${theme.palette.divider}`,
                    position: "sticky",
                    top: 0,
                    background: theme.palette.background.paper,
                    zIndex: 2,
                    whiteSpace: "nowrap",
                    minWidth: 70,
                  }}
                >
                  <span
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 4,
                    }}
                  >
                    <Box
                      component="span"
                      sx={{
                        width: 8,
                        height: 8,
                        borderRadius: "4px",
                        bgcolor: colorFor(s.name),
                        display: "inline-block",
                        flexShrink: 0,
                      }}
                    />
                    {(() => {
                      const label =
                        s.name === "total"
                          ? queryConfig?.metrics?.[0]?.display_name ||
                            queryConfig?.metrics?.[0]?.name ||
                            "Total"
                          : s.name;
                      const unit = s.unit || leftAxisFormatConfig?.unit;
                      return unit ? `${label} (${unit})` : label;
                    })()}
                  </span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {bucketPlan.indices.map((ri) => {
              // The plan is sized by the widest series, so a shorter series[0]
              // must not drop a row another series still reports (TH-7757 review).
              const pt = series.find((s) => s?.data?.[ri])?.data?.[ri];
              if (!pt) return null;
              const hasNonZero = series.some(
                (s) => s.data[ri]?.y != null && s.data[ri].y !== 0,
              );
              return (
                <tr
                  key={ri}
                  style={{
                    borderBottom: `1px solid ${theme.palette.divider}`,
                    opacity: hasNonZero ? 1 : 0.5,
                  }}
                >
                  <td
                    style={{
                      padding: "5px 10px",
                      fontWeight: 500,
                      fontSize: "11px",
                      color: theme.palette.text.primary,
                      position: "sticky",
                      left: 0,
                      background: theme.palette.background.paper,
                      zIndex: 1,
                      whiteSpace: "nowrap",
                    }}
                  >
                    {formatBucketTimestamp(
                      pt.x,
                      dateFmt,
                      tableGranularity,
                      series,
                    )}
                  </td>
                  {series.map((s, si) => {
                    const val = s.data[ri]?.y;
                    const cellConfig = s.unit
                      ? { ...leftAxisFormatConfig, ...getUnitRendering(s.unit) }
                      : leftAxisFormatConfig;
                    return (
                      <td
                        key={si}
                        style={{
                          textAlign: "right",
                          padding: "5px 10px",
                          fontVariantNumeric: "tabular-nums",
                          fontSize: "11px",
                          color:
                            val && val !== 0
                              ? theme.palette.text.primary
                              : theme.palette.text.disabled,
                        }}
                      >
                        {val != null
                          ? formatValueWithConfig(val, cellConfig, {
                              fallbackDecimals: autoDecimals,
                            })
                          : "-"}
                      </td>
                    );
                  })}
                </tr>
              );
            })}
          </tbody>
        </table>
      </Box>
    );
  }

  if (isPie) {
    // The all-null case is answered inside WidgetPieCharts so the editor
    // preview and the saved widget cannot drift apart.
    return (
      <Box
        ref={containerRef}
        sx={{ width: "100%", height: "100%", minHeight: 0 }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        <WidgetPieCharts
          groups={pieGroups}
          colorFor={pieColorFor}
          baseFormatConfig={leftAxisFormatConfig}
          fallbackDecimals={autoDecimals}
        />
      </Box>
    );
  }
  // Bar / Stacked Bar chart — shared horizontal bar builder
  if (isHorizontal) {
    const { rows: barRows, maxVal } = buildHorizontalBarRows(chartSeries, {
      stacked: isStacked,
    });
    return (
      <Box
        ref={containerRef}
        data-testid="horizontal-bar-chart"
        data-stacked={String(isStacked)}
        sx={{
          width: "100%",
          height: "100%",
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        {/* Legend */}
        <Stack
          direction="row"
          gap={2}
          flexWrap="wrap"
          justifyContent="center"
          sx={{ px: 2, pt: 1.5, pb: 1 }}
        >
          {chartSeries.map((s, i) => (
            <Stack key={i} direction="row" alignItems="center" gap={0.5}>
              <Box
                sx={{
                  width: 10,
                  height: 10,
                  borderRadius: "4px",
                  bgcolor: colorFor(s.name),
                  flexShrink: 0,
                }}
              />
              <Typography
                variant="caption"
                sx={{
                  color: "text.secondary",
                  fontWeight: 500,
                  fontSize: "11px",
                }}
              >
                {s.name}
              </Typography>
            </Stack>
          ))}
        </Stack>
        {/* Column headers */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            px: 2,
            py: 0.5,
            borderBottom: `1px solid ${theme.palette.divider}`,
          }}
        >
          <Typography
            variant="caption"
            sx={{
              width: 140,
              minWidth: 140,
              flexShrink: 0,
              fontWeight: 600,
              color: "text.secondary",
              fontSize: "11px",
            }}
          >
            Metric
          </Typography>
          <Typography
            variant="caption"
            sx={{
              flex: 1,
              fontWeight: 600,
              color: "text.secondary",
              fontSize: "11px",
            }}
          >
            Value
          </Typography>
        </Box>
        {/* Bar rows */}
        <Box sx={{ flex: 1, overflow: "auto", px: 2 }}>
          {barRows.map((row) => {
            const name = row.label || "";
            const shortName =
              name.length > 20 ? name.slice(0, 18) + "..." : name;
            return (
              <Box
                key={row.key}
                data-testid="horizontal-bar-row"
                sx={{
                  display: "flex",
                  alignItems: "center",
                  py: 0.8,
                  borderBottom: `1px solid ${theme.palette.divider}`,
                  "&:last-child": { borderBottom: "none" },
                }}
              >
                <Typography
                  variant="body2"
                  sx={{
                    width: 140,
                    minWidth: 140,
                    flexShrink: 0,
                    fontWeight: 500,
                    fontSize: "11px",
                    color: "text.primary",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                    pr: 1,
                  }}
                  title={name}
                >
                  {shortName}
                </Typography>
                <Box
                  sx={{
                    flex: 1,
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                  }}
                >
                  <Box
                    sx={{
                      flex: 1,
                      height: 18,
                      bgcolor: "background.neutral",
                      borderRadius: "4px",
                      overflow: "hidden",
                      display: "flex",
                    }}
                  >
                    {row.segments.map((seg, segIdx) => {
                      const pct =
                        maxVal > 0
                          ? (Math.abs(seg.numericValue) / maxVal) * 100
                          : 0;
                      const segWidth = isStacked
                        ? pct
                        : Math.max(pct, 1);
                      return (
                        <Box
                          key={seg.key}
                          data-testid="horizontal-bar-segment"
                          title={
                            isStacked
                              ? `${seg.name}: ${seg.value == null ? "—" : formatVal(seg.value)}`
                              : undefined
                          }
                          sx={{
                            height: "100%",
                            width: `${segWidth}%`,
                            bgcolor: colorFor(seg.colorKey),
                            borderRadius: isStacked
                              ? segIdx === 0 && row.segments.length === 1
                                ? "4px"
                                : 0
                              : "4px",
                            transition: "width 0.4s ease",
                            flexShrink: 0,
                          }}
                        />
                      );
                    })}
                  </Box>
                  <Typography
                    variant="body2"
                    sx={{
                      minWidth: 60,
                      textAlign: "right",
                      fontWeight: 600,
                      fontSize: "11px",
                      color: "text.primary",
                      fontVariantNumeric: "tabular-nums",
                      flexShrink: 0,
                    }}
                  >
                    {row.total == null ? "—" : formatVal(row.total)}
                  </Typography>
                </Box>
              </Box>
            );
          })}
        </Box>
      </Box>
    );
  }

  if (outOfRangeWarning) {
    return (
      <Box
        ref={containerRef}
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1,
          justifyContent: "center",
          alignItems: "center",
          width: "100%",
          height: "100%",
          minHeight: 0,
          px: 2,
        }}
      >
        <QueryReadStatus
          unavailable={readUnavailable}
          hasSnapshot={Boolean(renderableSnapshot)}
          retryUnavailable={retryUnavailable}
          pollingPaused={pollingPaused}
          omittedGroups={omittedGroups}
        />
        <Alert severity="warning" sx={{ width: "100%" }}>
          {outOfRangeWarning}
        </Alert>
      </Box>
    );
  }

  const chartGranularity = result?.granularity || queryConfig?.granularity;
  const useLocalTime = isSubDayGranularity(chartGranularity, chartSeries);
  const tooltipDateFmt = getBucketDateFormat(chartGranularity, {
    series: chartSeries,
  });

  const options = {
    chart: {
      type: apexType,
      toolbar: { show: false },
      zoom: { enabled: true },
      stacked: isStacked,
      animations: {
        enabled: !isDenseSeries,
        easing: "easeinout",
        speed: 400,
      },
      events: {
        beforeMount: patchApexTimeScaleMidnightTick,
        mouseMove: (event, chartContext, config) => {
          const el = chartContext?.el;
          if (!el) return;
          if (el.getAttribute("data-legend-highlight")) return;
          const paths = el.querySelectorAll(".apexcharts-series");
          let si = config.seriesIndex;
          const dpi = config.dataPointIndex;

          if (isStacked && dpi >= 0) {
            const w = chartContext.w;
            const gridRect = w?.globals?.gridRect;
            if (!gridRect) return;
            const chartRect = el.getBoundingClientRect();
            const mouseY = event.clientY - chartRect.top - gridRect.y;
            const plotH = gridRect.height;
            const minY = w.globals.minY;
            const maxY = w.globals.maxY;
            const mouseVal = maxY - (mouseY / plotH) * (maxY - minY);

            let cumSum = 0;
            si = w.globals.series.length - 1;
            for (let i = 0; i < w.globals.series.length; i++) {
              cumSum += w.globals.series[i]?.[dpi] || 0;
              if (mouseVal <= cumSum) {
                si = i;
                break;
              }
            }
          }

          if (si >= 0 && paths.length > 1) {
            el.setAttribute("data-custom-highlight", "1");
            paths.forEach((p, i) => {
              p.style.transition = "opacity 0.15s ease";
              p.style.opacity = i === si ? "1" : "0.15";
            });
          } else if (el.getAttribute("data-custom-highlight")) {
            el.removeAttribute("data-custom-highlight");
            paths.forEach((p) => {
              p.style.opacity = "1";
            });
          }
        },
        mouseLeave: (event, chartContext) => {
          const el = chartContext?.el;
          if (!el) return;
          if (el.getAttribute("data-custom-highlight")) {
            el.removeAttribute("data-custom-highlight");
            el.querySelectorAll(".apexcharts-series").forEach((p) => {
              p.style.transition = "opacity 0.2s ease";
              p.style.opacity = "1";
            });
          }
        },
        mounted: (chartContext) => {
          const el = chartContext?.el;
          if (!el) return;
          el.querySelectorAll(".apexcharts-legend-series").forEach(
            (item, idx) => {
              if (item.getAttribute("data-hover-bound")) return;
              item.setAttribute("data-hover-bound", "1");
              item.addEventListener("mouseenter", () => {
                el.setAttribute("data-legend-highlight", "1");
                el.querySelectorAll(".apexcharts-series").forEach((p, i) => {
                  p.style.transition = "opacity 0.15s ease";
                  p.style.opacity = i === idx ? "1" : "0.15";
                });
              });
              item.addEventListener("mouseleave", () => {
                el.removeAttribute("data-legend-highlight");
                el.querySelectorAll(".apexcharts-series").forEach((p) => {
                  p.style.transition = "opacity 0.2s ease";
                  p.style.opacity = "1";
                });
              });
            },
          );
        },
        updated: (chartContext) => {
          const el = chartContext?.el;
          if (!el) return;
          el.querySelectorAll(".apexcharts-legend-series").forEach(
            (item, idx) => {
              if (item.getAttribute("data-hover-bound")) return;
              item.setAttribute("data-hover-bound", "1");
              item.addEventListener("mouseenter", () => {
                el.setAttribute("data-legend-highlight", "1");
                el.querySelectorAll(".apexcharts-series").forEach((p, i) => {
                  p.style.transition = "opacity 0.15s ease";
                  p.style.opacity = i === idx ? "1" : "0.15";
                });
              });
              item.addEventListener("mouseleave", () => {
                el.removeAttribute("data-legend-highlight");
                el.querySelectorAll(".apexcharts-series").forEach((p) => {
                  p.style.transition = "opacity 0.2s ease";
                  p.style.opacity = "1";
                });
              });
            },
          );
        },
      },
    },
    dataLabels: { enabled: false },
    plotOptions: { bar: { horizontal: isHorizontal } },
    xaxis: {
      type: isHorizontal ? undefined : "datetime",
      // Span the window that was queried, not just the buckets that reported.
      ...(!isHorizontal && chartTimeWindow ? chartTimeWindow : {}),
      labels: {
        show: axisConfig?.xAxis?.visible !== false,
        style: { colors: theme.palette.text.secondary, fontSize: "11px" },
        datetimeUTC: !useLocalTime,
        ...(!isHorizontal && {
          datetimeFormatter: {
            year: "MMMM",
            month: "MMMM",
            day: "MMM dd",
            hour: "HH:mm",
          },
        }),
      },
      axisBorder: { show: false },
      axisTicks: { show: false },
      ...(axisConfig?.xAxis?.label && {
        title: {
          text: axisConfig.xAxis.label,
          style: { fontSize: "11px", color: theme.palette.text.secondary },
        },
      }),
      crosshairs: {
        show: true,
        width: 1,
        position: "back",
        stroke: { color: theme.palette.text.disabled, width: 1, dashArray: 3 },
      },
    },
    yaxis: (() => {
      const leftCfg = axisConfig?.leftY || {};
      const rightCfg = axisConfig?.rightY || {};
      // Shared with WidgetEditorView so the saved widget and the editor preview
      // cannot scale differently — see resolveWidgetAxisPlan.
      const { hasRightAxis, sideOf, bounds } = resolveWidgetAxisPlan(
        chartSeries,
        chartSeriesIndices,
        axisConfig,
        { stacked: isStacked, chartType },
      );
      if (!hasRightAxis) {
        const hideOOB = leftCfg.outOfBounds === "hidden";
        const { min, max } = bounds.left;
        return {
          show: leftCfg.visible !== false,
          tickAmount: 5,
          forceNiceScale: !hideOOB,
          logarithmic: leftCfg.scale === "logarithmic",
          // Never emit null: apexcharts 3.49.1 reads `min !== null` when
          // deciding whether an explicit max was given (Scales.js:33), so a
          // null min silently discards both bounds.
          ...(min != null && { min }),
          ...(max != null && { max }),
          ...(leftCfg.label && {
            title: {
              text: leftCfg.label,
              style: { fontSize: "11px", color: theme.palette.text.secondary },
            },
          }),
          labels: {
            style: { colors: theme.palette.text.secondary, fontSize: "11px" },
            formatter: formatVal,
          },
        };
      }
      // Bounds are resolved once per side and written to every entry on that
      // side. ApexCharts binds yaxis[i] to series[i] and scales each entry on
      // its own, so without this a small series sharing an axis is stretched
      // to fill the plot and cannot be read off the axis beside it.
      return chartSeries.map((_, i) => {
        const side = sideOf(i);
        const cfg = side === "right" ? rightCfg : leftCfg;
        const { min, max } = bounds[side];
        return {
          show:
            i === 0 ||
            (side === "right" &&
              !chartSeries.slice(0, i).some((__, j) => sideOf(j) === "right")),
          opposite: side === "right",
          tickAmount: 5,
          forceNiceScale: cfg.outOfBounds !== "hidden",
          logarithmic: cfg.scale === "logarithmic",
          ...(min != null && { min }),
          ...(max != null && { max }),
          ...(cfg.label && {
            title: {
              text: cfg.label,
              style: { fontSize: "11px", color: theme.palette.text.secondary },
            },
          }),
          labels: {
            style: { colors: theme.palette.text.secondary, fontSize: "11px" },
            formatter: makeFormatter(cfg),
          },
        };
      });
    })(),
    stroke: {
      // Not monotoneCubic: it derives each control handle from the
      // neighbouring gap widths, so a tight cluster beside a long empty
      // stretch gets a handle hundreds of px past its own segment and the
      // line visibly runs forward then doubles back. "smooth" does not, and
      // is what every other chart in the app already uses.
      curve: "smooth",
      width: apexType === "area" ? 2 : apexType === "line" ? 2.5 : 0,
    },
    fill: (() => {
      if (apexType !== "area") return { type: "solid", opacity: 1 };
      if (isStacked) return { type: "solid", opacity: 0.7 };
      return {
        type: "gradient",
        opacity: 1,
        gradient: {
          shadeIntensity: 1,
          opacityFrom: 0.35,
          opacityTo: 0.05,
          stops: [0, 90, 100],
        },
      };
    })(),
    markers: {
      size: markerSizes,
      strokeWidth: 2,
      strokeColors: theme.palette.background.paper,
      hover: isLineChart
        ? { size: 8, sizeOffset: 2 }
        : { size: 6, sizeOffset: 3 },
    },
    states: {
      hover: {
        filter: { type: "none" },
      },
      active: {
        allowMultipleDataPointsSelection: false,
        filter: { type: "none" },
      },
    },
    tooltip: isStacked
      ? {
          enabled: true,
          shared: true,
          intersect: false,
          theme: theme.palette.mode,
          style: { fontSize: "11px" },
          x: {
            formatter: (val) =>
              formatBucketTimestamp(
                val,
                tooltipDateFmt,
                chartGranularity,
                chartSeries,
              ),
          },
          y: {
            formatter: (val, { seriesIndex, dataPointIndex, w } = {}) => {
              if (isAbsentChartPoint(w, seriesIndex, dataPointIndex))
                return "-";
              const seriesUnit = chartSeries[seriesIndex]?.unit;
              const cfg = seriesUnit
                ? { ...leftAxisFormatConfig, ...getUnitRendering(seriesUnit) }
                : leftAxisFormatConfig;
              return escapeHtml(String(makeFormatter(cfg)(val) ?? ""));
            },
            title: {
              formatter: (seriesName) =>
                seriesName != null && String(seriesName) !== ""
                  ? `${escapeHtml(String(seriesName))}: `
                  : "",
            },
          },
        }
      : {
          enabled: true,
          shared: false,
          // A series without markers has nothing to intersect, so a dense chart
          // finds the hovered point by position instead.
          intersect: isLineChart && !isDenseSeries,
          custom: ({ series: s, seriesIndex, dataPointIndex, w }) => {
            const sName = w.globals.seriesNames[seriesIndex] || "";
            const color = w.globals.colors[seriesIndex] || palette[0];
            const val = s[seriesIndex]?.[dataPointIndex];
            const prevVal =
              dataPointIndex > 0 ? s[seriesIndex]?.[dataPointIndex - 1] : null;
            const ts = w.globals.seriesX[seriesIndex]?.[dataPointIndex];
            const dateStr = ts
              ? formatBucketTimestamp(
                  ts,
                  tooltipDateFmt,
                  chartGranularity,
                  chartSeries,
                )
              : "";
            const seriesUnit = chartSeries[seriesIndex]?.unit;
            const perSeriesCfg = seriesUnit
              ? { ...leftAxisFormatConfig, ...getUnitRendering(seriesUnit) }
              : leftAxisFormatConfig;
            const fmtVal = makeFormatter(perSeriesCfg)(val);
            const bg = theme.palette.background.paper;
            const border = theme.palette.divider;
            const textPrimary = theme.palette.text.primary;
            const textSecondary = theme.palette.text.secondary;
            let changeHtml = "";
            if (prevVal != null && prevVal !== 0 && val != null) {
              const pct = ((val - prevVal) / Math.abs(prevVal)) * 100;
              const sign = pct >= 0 ? "+" : "";
              const changeColor = statusColors(
                theme,
                pct >= 0 ? "success" : "danger",
              ).fg;
              changeHtml = `<div style="display:flex;align-items:center;gap:6px;margin-top:6px"><span style="color:${changeColor};font-weight:600;font-size:13px">${sign}${pct.toFixed(2)}%</span><span style="color:${textSecondary};font-size:11px">from previous</span></div>`;
            }
            return `<div style="display:flex;background:${bg};border:1px solid ${border};border-radius:12px;box-shadow:0 8px 24px ${isDark ? "rgba(0,0,0,0.5)" : "rgba(0,0,0,0.08)"};overflow:hidden;min-width:200px">
                            <div style="padding:14px 16px;flex:1">
                <div style="display:flex;align-items:center;gap:6px;font-weight:600;font-size:13px;color:${textPrimary};line-height:1.3"><span style="width:8px;height:8px;border-radius:50%;flex-shrink:0;background:${color}"></span>${escapeHtml(sName)}</div>
                <div style="font-size:11px;color:${textSecondary};margin-top:3px">${escapeHtml(dateStr)}</div>
                <div style="display:flex;align-items:baseline;gap:8px;margin-top:8px">
                  <span style="font-weight:600;font-size:18px;color:${textPrimary}">${escapeHtml(fmtVal)}</span>
                </div>
                ${changeHtml}
              </div>
            </div>`;
          },
        },
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
      xaxis: { lines: { show: false } },
      padding: { left: 8, right: 8 },
    },
    colors: chartSeries.map((s) => colorFor(s.name)),
    legend: { show: false, height: 0 },
  };

  const legendNames = chartSeries.map((s) => s.name);
  const legendHeight = legendNames.length > 1 ? 24 : 0;

  const handleLegendHover = (seriesIndex) => {
    const el = containerRef.current;
    if (!el) return;
    el.querySelectorAll(".apexcharts-series").forEach((p, i) => {
      p.style.opacity = i === seriesIndex ? "1" : "0.15";
      p.style.transition = "opacity 0.15s";
    });
  };

  const handleLegendLeave = () => {
    const el = containerRef.current;
    if (!el) return;
    el.querySelectorAll(".apexcharts-series").forEach((p) => {
      p.style.opacity = "1";
    });
  };

  return (
    <Box
      ref={containerRef}
      sx={{
        width: "100%",
        height: "100%",
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      <QueryReadStatus
        unavailable={readUnavailable}
        hasSnapshot={Boolean(renderableSnapshot)}
        retryUnavailable={retryUnavailable}
        pollingPaused={pollingPaused}
        omittedGroups={omittedGroups}
      />
      {legendNames.length > 1 && (
        <ChartLegend
          items={legendNames}
          colors={chartSeries.map((s) => colorFor(s.name))}
          onHoverSeries={handleLegendHover}
          onLeaveSeries={handleLegendLeave}
        />
      )}
      <Box sx={{ flex: 1, minHeight: 0 }}>
        <ReactApexChart
          key={`${axisConfig?.leftY?.unit}-${axisConfig?.leftY?.prefixSuffix}-${axisConfig?.leftY?.abbreviation}-${axisConfig?.leftY?.decimals}-${axisConfig?.leftY?.outOfBounds}`}
          options={options}
          series={plottedChartSeries}
          type={apexType}
          height={chartHeight - legendHeight}
        />
      </Box>
    </Box>
  );
}

WidgetChart.propTypes = {
  widget: PropTypes.shape({
    id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]).isRequired,
    query_config: PropTypes.object,
    chart_config: PropTypes.object,
  }).isRequired,
  dashboardId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  globalDateRange: PropTypes.shape({
    start: PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.number,
      PropTypes.instanceOf(Date),
    ]),
    end: PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.number,
      PropTypes.instanceOf(Date),
    ]),
  }),
  refreshRequestId: PropTypes.number,
  onQuerySettled: PropTypes.func,
  onRestoreSavedWindow: PropTypes.func,
};
