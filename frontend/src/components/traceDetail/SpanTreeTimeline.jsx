import React, {
  useMemo,
  useState,
  useCallback,
  useEffect,
  useRef,
} from "react";
import PropTypes from "prop-types";
import { useRevealFindSpan } from "./useLoadedTraceFind";
import { Box, Collapse, IconButton, Stack, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import {
  formatLatency,
  formatTokenCount,
  formatCost,
} from "src/sections/projects/LLMTracing/formatters";
import { getTypeConfig, resolveSpanKind } from "./spanTypeConfig";
// SW5-31: the same verdict rules as the Trace view (TraceTreeV2): an eval
// with no verdict (a choice result, pending, skipped, a score error) is
// neither a pass nor a failure.
import {
  collectSubtreeEvals,
  countEvalStatuses,
  evalPassOf,
  evalStatusWord,
  getOwnEvalScores,
} from "./evalScores";
import SpanMetricBadges from "./SpanMetricBadges";
import { getSpanLatencyColor } from "./spanLatencyColor";
import { passedOfTotal } from "./evalPassWording";
import {
  ROW_FOCUS_SX,
  onSpanRowKeyDown,
  tabStopRowId,
} from "./spanTreeKeyboard";
import {
  getSummaryRootSpanId,
  resolveSpanUsageMetrics,
} from "./traceUsageTotals";

// ---------------------------------------------------------------------------
// Helpers (same logic as TraceTreeV2)
// ---------------------------------------------------------------------------
function getSpan(entry) {
  return entry?.observation_span || {};
}

function collectAllSpans(nodes) {
  const all = [];
  function walk(list) {
    for (const entry of list) {
      all.push(getSpan(entry));
      if (entry.children?.length) walk(entry.children);
    }
  }
  walk(nodes);
  return all;
}

function collectAllIds(entries) {
  const ids = new Set();
  const walk = (list) => {
    for (const entry of list) {
      const span = getSpan(entry);
      if (span.id) ids.add(span.id);
      if (entry.children?.length) walk(entry.children);
    }
  };
  walk(entries);
  return ids;
}

function countErrors(entry) {
  const span = getSpan(entry);
  let count = span.status === "ERROR" ? 1 : 0;
  if (entry.children?.length) {
    for (const child of entry.children) count += countErrors(child);
  }
  return count;
}

function getRootLatency(spans) {
  if (!spans?.length) return 0;
  const root = getSpan(spans[0]);
  return root?.latency_ms || root?.latency || 0;
}

// Left column defaults (pixels)
const LEFT_DEFAULT = 300;
const LEFT_MIN = 180;
const LEFT_MAX = 600;

// ---------------------------------------------------------------------------
// Toolbar — search, expand/collapse, metrics toggle
// ---------------------------------------------------------------------------
const TimelineToolbar = ({
  searchQuery,
  onSearchChange,
  allCollapsed,
  onCollapseAll,
  onExpandAll,
  showMetrics,
  onToggleMetrics,
}) => (
  <Stack
    spacing={0.25}
    sx={{
      px: 1,
      py: 0.5,
      borderBottom: "1px solid",
      borderColor: "divider",
      flexShrink: 0,
    }}
  >
    <Stack direction="row" alignItems="center" justifyContent="space-between">
      <Typography
        sx={{
          fontSize: 12,
          fontWeight: 600,
          color: "text.disabled",
          letterSpacing: "0.03em",
          textTransform: "none",
        }}
      >
        Trace Timeline
      </Typography>
      <Stack direction="row" spacing={0}>
        <CustomTooltip
          show
          title={allCollapsed ? "Expand all" : "Collapse all"}
          placement="top"
          arrow
          size="small"
          type="black"
        >
          <IconButton
            size="small"
            onClick={allCollapsed ? onExpandAll : onCollapseAll}
          >
            <Iconify
              icon={
                allCollapsed
                  ? "solar:chevrons-up-down-linear"
                  : "solar:chevrons-down-up-linear"
              }
              width={14}
              color="text.disabled"
            />
          </IconButton>
        </CustomTooltip>
        <CustomTooltip
          show
          title={showMetrics ? "Hide metrics" : "Show metrics"}
          placement="top"
          arrow
          size="small"
          type="black"
        >
          <IconButton size="small" onClick={onToggleMetrics}>
            <Iconify
              icon={
                showMetrics ? "solar:eye-linear" : "solar:eye-closed-linear"
              }
              width={14}
              color="text.disabled"
            />
          </IconButton>
        </CustomTooltip>
      </Stack>
    </Stack>
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        px: 0.75,
        py: 0.25,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
      }}
    >
      <Iconify icon="solar:magnifier-linear" width={12} color="text.disabled" />
      <Box
        component="input"
        placeholder="Search spans"
        value={searchQuery}
        onChange={(e) => onSearchChange(e.target.value)}
        sx={{
          border: "none",
          outline: "none",
          flex: 1,
          fontSize: 12,
          color: "text.primary",
          bgcolor: "transparent",
          fontFamily: "inherit",
          py: 0.25,
          "&::placeholder": { color: "text.disabled" },
        }}
      />
    </Box>
  </Stack>
);

TimelineToolbar.propTypes = {
  searchQuery: PropTypes.string,
  onSearchChange: PropTypes.func.isRequired,
  allCollapsed: PropTypes.bool,
  onCollapseAll: PropTypes.func.isRequired,
  onExpandAll: PropTypes.func.isRequired,
  showMetrics: PropTypes.bool,
  onToggleMetrics: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// TimelineRow — span name + metrics + Gantt bar
// ---------------------------------------------------------------------------
const TimelineRow = ({
  entry,
  depth,
  selectedSpanId,
  onSelect,
  traceStart,
  traceDuration,
  showMetrics,
  visibleMetrics,
  neutralLatency = false,
  rootLatency,
  searchQuery,
  expandedSet,
  onToggleExpand,
  leftWidth,
  tabStopId,
  summaryRootSpanId,
  traceSummary,
}) => {
  const span = getSpan(entry);
  const hasChildren = entry.children?.length > 0;
  const isExpanded = expandedSet.has(span.id);
  const isSelected = selectedSpanId === span.id;
  const isRoot = depth === 0;
  const type = (
    resolveSpanKind(span) ||
    span.observation_type ||
    "unknown"
  ).toLowerCase();
  const cfg = getTypeConfig(type);
  const spanName = span.name || "unnamed";

  const spanStartTime = span.start_time;
  const startMs = spanStartTime
    ? new Date(spanStartTime).getTime() - traceStart
    : 0;
  const durationMs = span.latency_ms || span.latency || 0;
  const leftPct = traceDuration > 0 ? (startMs / traceDuration) * 100 : 0;
  const widthPct = traceDuration > 0 ? (durationMs / traceDuration) * 100 : 0;
  const { totalTokens: resolvedTokens, cost: resolvedCost } =
    resolveSpanUsageMetrics(span, {
      isRootSpan:
        isRoot && Boolean(summaryRootSpanId) && span.id === summaryRootSpanId,
      traceSummary,
    });
  const tokens = resolvedTokens || 0;
  const hasError = span.status === "ERROR";
  const errorCount = isRoot ? countErrors(entry) : hasError ? 1 : 0;
  const isLlm = type === "llm" || type === "generation";
  const modelName = isLlm ? span.model || span.model_name || "" : "";

  // Eval scores
  const subtreeEvals = useMemo(() => collectSubtreeEvals(entry), [entry]);
  const ownEvals = getOwnEvalScores(entry);

  // Bar label — duration only (metrics are in the left panel)
  const durationLabel = formatLatency(durationMs);

  // Search filtering
  const matchesSearch =
    !searchQuery || spanName.toLowerCase().includes(searchQuery.toLowerCase());
  const childrenMatchSearch = useMemo(() => {
    if (!searchQuery || !entry.children?.length) return false;
    const check = (e) => {
      const s = getSpan(e);
      if ((s.name || "").toLowerCase().includes(searchQuery.toLowerCase()))
        return true;
      return e.children?.some(check) || false;
    };
    return entry.children.some(check);
  }, [searchQuery, entry]);

  if (searchQuery && !matchesSearch && !childrenMatchSearch) return null;

  return (
    <>
      {/* SW5-32: a tree row the keyboard can reach and select. */}
      <Box
        role="treeitem"
        data-trace-span-id={span.id}
        aria-level={depth + 1}
        aria-selected={isSelected}
        aria-expanded={hasChildren ? isExpanded : undefined}
        tabIndex={span.id === tabStopId ? 0 : -1}
        onClick={() => onSelect(span.id)}
        onKeyDown={(e) =>
          onSpanRowKeyDown(e, {
            spanId: span.id,
            hasChildren,
            isExpanded,
            onSelect,
            onToggleExpand,
          })
        }
        sx={{
          display: "flex",
          alignItems: "center",
          height: 28,
          cursor: "pointer",
          bgcolor: isSelected ? "action.selected" : "transparent",
          borderLeft: "2px solid",
          borderLeftColor: isSelected ? "primary.main" : "transparent",
          "&:hover": {
            bgcolor: isSelected ? "action.selected" : "action.hover",
          },
          borderBottom: "1px solid",
          borderColor: "divider",
          ...ROW_FOCUS_SX,
        }}
      >
        {/* Left: span info with indentation — horizontally scrollable */}
        <Box
          sx={{
            width: leftWidth,
            minWidth: leftWidth,
            maxWidth: leftWidth,
            flexShrink: 0,
            overflowX: "auto",
            overflowY: "hidden",
            borderRight: "1px solid",
            borderColor: "divider",
            "&::-webkit-scrollbar": { height: 3 },
            "&::-webkit-scrollbar-thumb": {
              bgcolor: "action.disabled",
              borderRadius: 2,
            },
          }}
        >
          {/* Inner wrapper — expands to fit content, enables horizontal scroll */}
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              width: "max-content",
              minWidth: "100%",
              pl: `${depth * 16 + 4}px`,
              pr: 1,
            }}
          >
            {hasChildren ? (
              <IconButton
                size="small"
                aria-label={isExpanded ? "Collapse" : "Expand"}
                onClick={(e) => {
                  e.stopPropagation();
                  onToggleExpand(span.id);
                }}
                sx={{ mr: 0.25, flexShrink: 0 }}
              >
                <Iconify
                  icon="solar:alt-arrow-down-linear"
                  width={12}
                  color="text.disabled"
                  sx={{
                    transform: isExpanded ? "rotate(0deg)" : "rotate(-90deg)",
                    transition: "transform 150ms",
                  }}
                />
              </IconButton>
            ) : (
              <Box sx={{ width: 16, mr: 0.25, flexShrink: 0 }} />
            )}
            <SvgColor
              src={cfg.icon}
              sx={{
                width: 13,
                height: 13,
                color: cfg.color,
                flexShrink: 0,
                mr: 0.5,
              }}
            />

            {/* All info on one line: name · model · metrics */}
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: "6px",
                whiteSpace: "nowrap",
              }}
            >
              <Typography
                component="span"
                sx={{
                  fontSize: 12,
                  fontWeight: isSelected ? 600 : 500,
                  color: "text.primary",
                  lineHeight: 1.4,
                }}
              >
                {spanName}
              </Typography>
              {modelName && (
                <Typography
                  component="span"
                  sx={{ fontSize: 12, color: "text.disabled" }}
                >
                  {modelName}
                </Typography>
              )}
              {showMetrics && (
                <>
                  {(!visibleMetrics || visibleMetrics.latency) && (
                    <Typography
                      component="span"
                      sx={{
                        fontSize: 12,
                        color: getSpanLatencyColor({
                          latency: durationMs,
                          rootLatency,
                          isRoot,
                          hasError,
                          neutralLatency,
                        }),
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "2px",
                      }}
                    >
                      <Iconify icon="solar:clock-circle-linear" width={9} />
                      {formatLatency(durationMs)}
                    </Typography>
                  )}
                  {(!visibleMetrics || visibleMetrics.tokens) && tokens > 0 && (
                    <Typography
                      component="span"
                      sx={{
                        fontSize: 12,
                        color: "text.disabled",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "2px",
                      }}
                    >
                      <Iconify icon="solar:hashtag-linear" width={9} />
                      {formatTokenCount(tokens)}
                    </Typography>
                  )}
                  {visibleMetrics?.cost && resolvedCost > 0 && (
                    <Typography
                      component="span"
                      sx={{
                        fontSize: 12,
                        color: "text.disabled",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "2px",
                      }}
                    >
                      <Iconify
                        icon="solar:dollar-minimalistic-linear"
                        width={9}
                      />
                      {formatCost(resolvedCost)}
                    </Typography>
                  )}
                  <SpanMetricBadges
                    entry={entry}
                    visibleMetrics={visibleMetrics}
                  />
                  {errorCount > 0 && (
                    <Typography
                      component="span"
                      sx={{
                        fontSize: 12,
                        color: "accent.fail",
                        fontWeight: 600,
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "2px",
                      }}
                    >
                      <Iconify icon="solar:danger-triangle-linear" width={9} />
                      {errorCount}
                    </Typography>
                  )}
                  {isRoot && subtreeEvals.total > 0 && (
                    <Typography
                      component="span"
                      // The row keeps the compact N/M; hover and screen
                      // readers get the Tree's full wording.
                      role="img"
                      aria-label={passedOfTotal(
                        subtreeEvals.pass,
                        subtreeEvals.total,
                      )}
                      title={passedOfTotal(
                        subtreeEvals.pass,
                        subtreeEvals.total,
                      )}
                      sx={{
                        fontSize: 12,
                        // An errored eval did not pass: marked like a fail.
                        color:
                          subtreeEvals.fail + subtreeEvals.error > 0
                            ? "accent.fail"
                            : "accent.pass",
                        fontWeight: 500,
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "2px",
                        bgcolor: (t) =>
                          alpha(
                            subtreeEvals.fail + subtreeEvals.error > 0
                              ? t.palette.accent.fail
                              : t.palette.accent.pass,
                            0.08,
                          ),
                        px: "3px",
                        borderRadius: "4px",
                      }}
                    >
                      <Iconify
                        icon={
                          subtreeEvals.fail + subtreeEvals.error > 0
                            ? "solar:shield-warning-linear"
                            : "solar:shield-check-linear"
                        }
                        width={9}
                      />
                      {`${subtreeEvals.pass}/${subtreeEvals.total}`}
                    </Typography>
                  )}
                  {!isRoot &&
                    ownEvals.length > 0 &&
                    (() => {
                      // SW5-31: an eval with no verdict is neither. One
                      // status reader with the Evals tab: an errored eval
                      // counts as not passed.
                      const ownCounts = countEvalStatuses(ownEvals);
                      const ownPass = ownCounts.pass;
                      const ownFail = ownCounts.fail + ownCounts.error;
                      return (
                        <CustomTooltip
                          card
                          show
                          type="black"
                          size="small"
                          placement="top"
                          title={
                            <Box sx={{ p: 0.25, minWidth: 120 }}>
                              <Typography
                                sx={{
                                  fontSize: 12,
                                  color: "rgba(255,255,255,0.5)",
                                  mb: 0.25,
                                }}
                              >
                                {passedOfTotal(
                                  ownPass,
                                  ownCounts.total || ownEvals.length,
                                )}
                              </Typography>
                              {ownEvals.map((e, i) => {
                                const s =
                                  e?.score ??
                                  (e?.result === true
                                    ? 100
                                    : e?.result === false
                                      ? 0
                                      : null);
                                const verdict = evalPassOf(e);
                                const p = verdict === true;
                                // SW5-31: no verdict reads its reason word, grey.
                                const tone =
                                  verdict === null
                                    ? "text.secondary"
                                    : p
                                      ? "status.success.solid"
                                      : "status.danger.solid";
                                return (
                                  <Box
                                    key={i}
                                    sx={{
                                      display: "flex",
                                      alignItems: "center",
                                      gap: 0.5,
                                      py: 0.15,
                                    }}
                                  >
                                    <Iconify
                                      icon={
                                        verdict === null
                                          ? "solar:minus-circle-linear"
                                          : p
                                            ? "solar:check-circle-linear"
                                            : "solar:danger-circle-linear"
                                      }
                                      width={12}
                                      sx={{ color: tone }}
                                    />
                                    <Typography
                                      sx={{
                                        fontSize: 12,
                                        color: "text.primary",
                                        flex: 1,
                                      }}
                                    >
                                      {e.eval_name || "eval"}
                                    </Typography>
                                    <Typography
                                      sx={{
                                        fontSize: 12,
                                        color: tone,
                                        fontWeight: 600,
                                      }}
                                    >
                                      {verdict === null
                                        ? evalStatusWord(e)
                                        : s != null
                                          ? `${s}%`
                                          : "\u2014"}
                                    </Typography>
                                  </Box>
                                );
                              })}
                            </Box>
                          }
                        >
                          <Typography
                            component="span"
                            sx={{
                              fontSize: 12,
                              fontWeight: 600,
                              // SW5-31: verdicts that never ran are neither.
                              color:
                                ownFail > 0
                                  ? "accent.fail"
                                  : ownPass > 0
                                    ? "accent.pass"
                                    : "text.disabled",
                              display: "inline-flex",
                              alignItems: "center",
                              gap: "2px",
                              cursor: "default",
                            }}
                          >
                            <Iconify
                              icon={
                                ownFail > 0
                                  ? "solar:shield-warning-linear"
                                  : ownPass > 0
                                    ? "solar:shield-check-linear"
                                    : "solar:shield-minimalistic-linear"
                              }
                              width={12}
                            />
                            {ownFail > 0 ? ownFail : ""}
                          </Typography>
                        </CustomTooltip>
                      );
                    })()}
                </>
              )}
            </Box>
          </Box>
          {/* close inner wrapper */}
        </Box>
        {/* close left panel scroll container */}

        {/* Right: Gantt bar area — shows duration only */}
        <Box
          sx={{
            flex: 1,
            position: "relative",
            height: "100%",
            display: "flex",
            alignItems: "center",
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              position: "absolute",
              left: `${Math.max(leftPct, 0)}%`,
              width: `${Math.max(widthPct, 0.3)}%`,
              height: 16,
              bgcolor: cfg.color,
              borderRadius: "4px",
              minWidth: 3,
              opacity: isSelected ? 1 : 0.8,
              "&:hover": { opacity: 1 },
              transition: "opacity 150ms",
              display: "flex",
              alignItems: "center",
              justifyContent: "flex-end",
              overflow: "hidden",
              top: "50%",
              transform: "translateY(-50%)",
              ...(hasError && {
                border: "1.5px solid",
                borderColor: "status.danger.solid",
                background: (t) => {
                  const tint = alpha(t.palette.status.danger.solid, 0.25);
                  return `linear-gradient(${tint}, ${tint}), ${cfg.color}`;
                },
              }),
            }}
          >
            {widthPct > 30 && (
              <Typography
                sx={{
                  fontSize: 12,
                  color: "common.white",
                  fontWeight: 600,
                  whiteSpace: "nowrap",
                  pr: 0.5,
                  textShadow: "0 1px 2px rgba(0,0,0,0.3)",
                }}
              >
                {durationLabel}
              </Typography>
            )}
          </Box>
          {widthPct <= 30 && (
            <Typography
              sx={{
                position: "absolute",
                left: `${Math.max(leftPct + widthPct + 0.5, 0)}%`,
                top: "50%",
                transform: "translateY(-50%)",
                fontSize: 12,
                color: "text.secondary",
                whiteSpace: "nowrap",
                fontWeight: 500,
              }}
            >
              {durationLabel}
            </Typography>
          )}
        </Box>
      </Box>

      {/* Children */}
      {hasChildren && (
        <Collapse in={isExpanded} unmountOnExit>
          {entry.children.map((child) => (
            <TimelineRow
              key={getSpan(child).id}
              entry={child}
              depth={depth + 1}
              selectedSpanId={selectedSpanId}
              onSelect={onSelect}
              traceStart={traceStart}
              traceDuration={traceDuration}
              showMetrics={showMetrics}
              visibleMetrics={visibleMetrics}
              neutralLatency={neutralLatency}
              rootLatency={rootLatency}
              searchQuery={searchQuery}
              expandedSet={expandedSet}
              onToggleExpand={onToggleExpand}
              leftWidth={leftWidth}
              tabStopId={tabStopId}
            />
          ))}
        </Collapse>
      )}
    </>
  );
};

TimelineRow.propTypes = {
  entry: PropTypes.object.isRequired,
  depth: PropTypes.number.isRequired,
  selectedSpanId: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
  traceStart: PropTypes.number.isRequired,
  traceDuration: PropTypes.number.isRequired,
  showMetrics: PropTypes.bool,
  visibleMetrics: PropTypes.object,
  neutralLatency: PropTypes.bool,
  rootLatency: PropTypes.number,
  searchQuery: PropTypes.string,
  expandedSet: PropTypes.instanceOf(Set).isRequired,
  onToggleExpand: PropTypes.func.isRequired,
  leftWidth: PropTypes.number.isRequired,
  tabStopId: PropTypes.string,
  summaryRootSpanId: PropTypes.string,
  traceSummary: PropTypes.object,
};

// ---------------------------------------------------------------------------
// SpanTreeTimeline
// ---------------------------------------------------------------------------
const SpanTreeTimeline = ({
  resizable = true,
  spans,
  selectedSpanId,
  revealSpanId,
  revealRequest,
  onSelectSpan,
  showMetrics: showMetricsProp,
  visibleMetrics: visibleMetricsProp,
  neutralLatency = false,
  onToggleMetrics: onToggleMetricsProp,
  axisRangeMs,
  traceSummary = null,
  summaryRootSpanId: summaryRootSpanIdProp,
}) => {
  const [searchQuery, setSearchQuery] = useState("");
  const [showMetricsLocal, setShowMetricsLocal] = useState(true);
  const showMetrics =
    showMetricsProp !== undefined ? showMetricsProp : showMetricsLocal;
  const handleToggleMetrics =
    onToggleMetricsProp || (() => setShowMetricsLocal((p) => !p));
  const visibleMetrics = visibleMetricsProp || {
    latency: true,
    tokens: true,
    cost: false,
  };

  // Resizable left panel
  const [leftWidth, setLeftWidth] = useState(LEFT_DEFAULT);
  const containerRef = useRef(null);
  const isDragging = useRef(false);

  const handleDragStart = useCallback(
    (e) => {
      e.preventDefault();
      isDragging.current = true;
      const startX = e.clientX;
      const startWidth = leftWidth;

      const onMove = (moveE) => {
        const diff = moveE.clientX - startX;
        setLeftWidth(Math.min(LEFT_MAX, Math.max(LEFT_MIN, startWidth + diff)));
      };
      const onUp = () => {
        isDragging.current = false;
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      };
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    },
    [leftWidth],
  );

  const [expandedSet, setExpandedSet] = useState(() =>
    spans ? collectAllIds(spans) : new Set(),
  );
  const allIds = useMemo(
    () => (spans ? collectAllIds(spans) : new Set()),
    [spans],
  );
  const allCollapsed = expandedSet.size === 0;
  const rootLatency = useMemo(() => getRootLatency(spans), [spans]);
  const derivedRootSpanId = useMemo(() => getSummaryRootSpanId(spans), [spans]);
  const summaryRootSpanId =
    summaryRootSpanIdProp !== undefined
      ? summaryRootSpanIdProp
      : derivedRootSpanId;

  // Re-expand all when a new trace loads
  const spansKey = spans?.length ? getSpan(spans[0])?.id : null;
  useEffect(() => {
    if (spans) {
      setExpandedSet(collectAllIds(spans));
      setSearchQuery("");
    }
  }, [spansKey]); // eslint-disable-line react-hooks/exhaustive-deps

  useRevealFindSpan(
    spans,
    revealSpanId,
    setExpandedSet,
    setSearchQuery,
    revealRequest,
  );

  const handleCollapseAll = useCallback(() => setExpandedSet(new Set()), []);
  const handleExpandAll = useCallback(
    () => setExpandedSet(new Set(allIds)),
    [allIds],
  );
  const handleToggleExpand = useCallback((id) => {
    setExpandedSet((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  // SW5-32: the one row Tab lands on (roving tabindex).
  const tabStopId = useMemo(
    () => tabStopRowId(spans, expandedSet, searchQuery, selectedSpanId),
    [spans, expandedSet, searchQuery, selectedSpanId],
  );

  const { traceStart, traceDuration, timeLabels } = useMemo(() => {
    if (!spans?.length)
      return { traceStart: 0, traceDuration: 1, timeLabels: [] };
    const allSpans = collectAllSpans(spans);
    const starts = allSpans
      .map((s) => new Date(s.start_time).getTime())
      .filter((t) => !isNaN(t) && isFinite(t));
    const ends = allSpans
      .map((s) => {
        const st = new Date(s.start_time).getTime();
        return st + (s.latency_ms || s.latency || 0);
      })
      .filter((t) => !isNaN(t) && isFinite(t));

    if (!starts.length || !ends.length)
      return { traceStart: 0, traceDuration: 1, timeLabels: [] };
    const ownStart = Math.min(...starts);
    const maxT = Math.max(...ends);
    // Additive: a shared axis so side-by-side lanes read on one
    // time scale (`axisRangeMs = {start?, duration}`); absent → own range.
    const shared =
      Number.isFinite(axisRangeMs?.duration) && axisRangeMs.duration > 0;
    const minT =
      shared && Number.isFinite(axisRangeMs.start)
        ? axisRangeMs.start
        : ownStart;
    const dur = shared ? axisRangeMs.duration : maxT - ownStart || 1;

    const labels = [0, 0.25, 0.5, 0.75, 1].map((pct) => ({
      pct: pct * 100,
      label: formatLatency(dur * pct),
    }));

    return { traceStart: minT, traceDuration: dur, timeLabels: labels };
  }, [spans, axisRangeMs?.start, axisRangeMs?.duration]);

  if (!spans?.length) {
    return (
      <Box sx={{ p: 2, textAlign: "center" }}>
        <Typography color="text.disabled" sx={{ fontSize: 12 }}>
          No spans in this trace
        </Typography>
      </Box>
    );
  }

  return (
    <Box
      ref={containerRef}
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
        position: "relative",
      }}
    >
      {/* Toolbar */}
      <TimelineToolbar
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        allCollapsed={allCollapsed}
        onCollapseAll={handleCollapseAll}
        onExpandAll={handleExpandAll}
        showMetrics={showMetrics}
        onToggleMetrics={handleToggleMetrics}
      />

      {/* Content area — header + rows, with full-height drag handle overlay */}
      <Box
        sx={{
          flex: 1,
          position: "relative",
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
        }}
      >
        {/* Full-height drag handle — sits on the divider line */}
        {resizable && (
          <Box
            onMouseDown={handleDragStart}
            sx={{
              position: "absolute",
              left: leftWidth - 3,
              top: 0,
              bottom: 0,
              width: 7,
              cursor: "col-resize",
              zIndex: 20,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              "&:hover > div, &:active > div": {
                bgcolor: "primary.main",
                opacity: 1,
                width: "3px",
              },
            }}
          >
            <Box
              sx={{
                width: "1px",
                height: "100%",
                bgcolor: "divider",
                transition: "all 150ms",
                opacity: 0.5,
              }}
            />
          </Box>
        )}

        {/* Time scale header */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            height: 24,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box
            sx={{
              width: leftWidth,
              minWidth: leftWidth,
              maxWidth: leftWidth,
              flexShrink: 0,
              height: "100%",
            }}
          />
          <Box sx={{ flex: 1, position: "relative", height: "100%" }}>
            {timeLabels.map((tick) => (
              <Typography
                key={tick.pct}
                sx={{
                  position: "absolute",
                  left: `${tick.pct}%`,
                  top: "50%",
                  transform: "translate(-50%, -50%)",
                  fontSize: 12,
                  color: "text.disabled",
                  whiteSpace: "nowrap",
                  fontWeight: 500,
                }}
              >
                {tick.label}
              </Typography>
            ))}
          </Box>
        </Box>

        {/* Span rows with vertical grid lines */}
        <Box sx={{ flex: 1, overflow: "auto", position: "relative" }}>
          {/* Vertical grid lines behind the bars */}
          <Box
            sx={{
              position: "absolute",
              top: 0,
              left: leftWidth,
              right: 0,
              bottom: 0,
              pointerEvents: "none",
              zIndex: 0,
            }}
          >
            {timeLabels.map((tick) => (
              <Box
                key={tick.pct}
                sx={{
                  position: "absolute",
                  left: `${tick.pct}%`,
                  top: 0,
                  bottom: 0,
                  width: "1px",
                  bgcolor: "divider",
                  opacity: 0.4,
                }}
              />
            ))}
          </Box>

          {/* Rows */}
          <Box
            role="tree"
            aria-label="Span timeline"
            sx={{ position: "relative", zIndex: 1 }}
          >
            {spans.map((entry) => (
              <TimelineRow
                key={getSpan(entry).id}
                entry={entry}
                depth={0}
                selectedSpanId={selectedSpanId}
                onSelect={onSelectSpan}
                traceStart={traceStart}
                traceDuration={traceDuration}
                showMetrics={showMetrics}
                visibleMetrics={visibleMetrics}
                neutralLatency={neutralLatency}
                rootLatency={rootLatency}
                searchQuery={searchQuery}
                expandedSet={expandedSet}
                onToggleExpand={handleToggleExpand}
                leftWidth={leftWidth}
                tabStopId={tabStopId}
                summaryRootSpanId={summaryRootSpanId}
                traceSummary={traceSummary}
              />
            ))}
          </Box>
        </Box>
      </Box>
    </Box>
  );
};

SpanTreeTimeline.propTypes = {
  resizable: PropTypes.bool,
  revealSpanId: PropTypes.string,
  revealRequest: PropTypes.object,
  spans: PropTypes.array,
  selectedSpanId: PropTypes.string,
  onSelectSpan: PropTypes.func.isRequired,
  showMetrics: PropTypes.bool,
  visibleMetrics: PropTypes.object,
  neutralLatency: PropTypes.bool,
  onToggleMetrics: PropTypes.func,
  // Additive, inert when absent: shared time axis in ms;
  // `start` (epoch ms) is optional, each lane then starts at its own 0.
  axisRangeMs: PropTypes.shape({
    start: PropTypes.number,
    duration: PropTypes.number,
  }),
  traceSummary: PropTypes.object,
  summaryRootSpanId: PropTypes.string,
};

export default React.memo(SpanTreeTimeline);
