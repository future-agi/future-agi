import React, {
  useState,
  useMemo,
  useCallback,
  useEffect,
  useRef,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import {
  formatLatency,
  formatTokenCount,
  formatCost,
} from "src/sections/projects/LLMTracing/formatters";

// ---------------------------------------------------------------------------
// Type config — icon path + color
// ---------------------------------------------------------------------------
import { getTypeConfig } from "./spanTypeConfig";
import { getOwnEvalScores } from "./evalScores";
import { timingSpanIds, withoutTimingSpans } from "./timingSpans";
import {
  getSummaryRootSpanId,
  resolveSpanUsageMetrics,
} from "./traceUsageTotals";

function getSpan(entry) {
  return entry?.observation_span || {};
}

function countErrors(entry) {
  const span = getSpan(entry);
  let count = span.status === "ERROR" ? 1 : 0;
  if (entry.children?.length) {
    for (const child of entry.children) count += countErrors(child);
  }
  return count;
}

/** Collect all eval scores from a subtree (recursive) */
function collectSubtreeEvals(entry) {
  const evals = getOwnEvalScores(entry);
  let pass = 0;
  let fail = 0;
  let total = evals.length;
  for (const e of evals) {
    const score =
      e?.score ?? (e?.result === true ? 100 : e?.result === false ? 0 : null);
    if (score === null || score === undefined) continue;
    if (score >= 50 || score === true || score === 100) pass++;
    else fail++;
  }
  if (entry.children?.length) {
    for (const child of entry.children) {
      const childEvals = collectSubtreeEvals(child);
      pass += childEvals.pass;
      fail += childEvals.fail;
      total += childEvals.total;
    }
  }
  return { pass, fail, total };
}

function getRootLatency(spans) {
  if (!spans?.length) return 0;
  const root = getSpan(spans[0]);
  return root?.latency_ms || root?.latency || 0;
}

function getLatencyColor(latency, rootLatency) {
  if (!rootLatency || !latency) return "text.disabled";
  const ratio = latency / rootLatency;
  if (ratio >= 0.75) return "accent.fail";
  if (ratio >= 0.5) return "status.warning.fg";
  return "text.disabled";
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

// ---------------------------------------------------------------------------
// Compact toolbar
// ---------------------------------------------------------------------------
const TreeToolbar = ({
  searchQuery,
  onSearchChange,
  onRefresh,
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
        Trace Tree
      </Typography>
      <Stack direction="row" spacing={0}>
        {onRefresh && (
          <CustomTooltip
            show
            title="Refresh"
            placement="top"
            arrow
            size="small"
            type="black"
          >
            <IconButton size="small" onClick={onRefresh}>
              <Iconify
                icon="solar:refresh-linear"
                width={14}
                color="text.disabled"
              />
            </IconButton>
          </CustomTooltip>
        )}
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
        placeholder="Search"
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

TreeToolbar.propTypes = {
  searchQuery: PropTypes.string,
  onSearchChange: PropTypes.func.isRequired,
  onRefresh: PropTypes.func,
  allCollapsed: PropTypes.bool,
  onCollapseAll: PropTypes.func.isRequired,
  onExpandAll: PropTypes.func.isRequired,
  showMetrics: PropTypes.bool,
  onToggleMetrics: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// Compact tree row
// ---------------------------------------------------------------------------
const INDENT = 20;

const TreeNodeRow = ({
  entry,
  depth,
  isLast,
  selectedSpanId,
  onSelect,
  expandedSet,
  onToggleExpand,
  showMetrics,
  visibleMetrics,
  rootLatency,
  searchQuery,
  summaryRootSpanId,
  traceSummary,
}) => {
  const span = getSpan(entry);
  const rowRef = useRef(null);
  const hasChildren = entry.children?.length > 0;
  const isExpanded = expandedSet.has(span.id);
  const isSelected = selectedSpanId === span.id;

  // Auto-scroll selected row into view
  useEffect(() => {
    if (isSelected && rowRef.current) {
      rowRef.current.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }, [isSelected]);
  const isRoot = depth === 0;
  const type = span.observation_type || "unknown";
  const cfg = getTypeConfig(type);
  const latency = span.latency_ms ?? span.latency ?? 0;
  const { totalTokens: resolvedTokens, cost: resolvedCost } =
    resolveSpanUsageMetrics(span, {
      isRootSpan:
        isRoot && Boolean(summaryRootSpanId) && span.id === summaryRootSpanId,
      traceSummary,
    });
  const tokens = resolvedTokens ?? 0;
  const hasError = span.status === "ERROR";
  const errorCount = isRoot ? countErrors(entry) : hasError ? 1 : 0;
  const spanName = span.name || "unnamed";
  // _filterMatch: true = this span matched the filter, false/undefined = ancestor kept for hierarchy
  const isDimmed = entry._filterMatch === false;

  // Eval scores — roll up from entire subtree (includes self + all children)
  const subtreeEvals = useMemo(() => collectSubtreeEvals(entry), [entry]);
  const evalPassCount = subtreeEvals.pass;
  const evalFailCount = subtreeEvals.fail;
  const evalTotal = subtreeEvals.total;

  // This span's own evals — check if THIS span has failed evals (for red dot indicator)
  const ownEvals = getOwnEvalScores(entry);
  const hasOwnFailedEval = ownEvals.some((e) => {
    const score =
      e?.score ?? (e?.result === true ? 100 : e?.result === false ? 0 : null);
    return score != null && score < 50;
  });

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
      <Box
        ref={rowRef}
        onClick={() => onSelect(span.id)}
        sx={{
          display: "flex",
          alignItems: "flex-start",
          cursor: "pointer",
          bgcolor: isSelected ? "action.selected" : "transparent",
          borderLeft: "2px solid",
          borderLeftColor: isSelected ? "primary.main" : "transparent",
          opacity: isDimmed ? 0.4 : 1,
          "&:hover": {
            bgcolor: isSelected ? "action.selected" : "action.hover",
            opacity: 1,
          },
          pl: `${depth * INDENT + 6}px`,
          pr: 0.75,
          py: "3px",
          position: "relative",
          minHeight: 0,
        }}
      >
        {/* Dashed L-shaped connector line */}
        {depth > 0 && (
          <Box
            sx={{
              position: "absolute",
              left: `${(depth - 1) * INDENT + 6 + 7}px`,
              top: 0,
              width: INDENT - 6,
              height: isLast ? 14 : "100%",
              borderLeft: "1.5px dashed",
              borderBottom: isLast ? "1.5px dashed" : "none",
              borderColor: hasError ? "error.light" : "divider",
              borderBottomLeftRadius: isLast ? 6 : 0,
              pointerEvents: "none",
            }}
          />
        )}
        {/* Horizontal connector for non-last */}
        {depth > 0 && !isLast && (
          <Box
            sx={{
              position: "absolute",
              left: `${(depth - 1) * INDENT + 6 + 7}px`,
              top: 14,
              width: INDENT - 6,
              height: 0,
              borderBottom: "1.5px dashed",
              borderColor: "divider",
              pointerEvents: "none",
            }}
          />
        )}

        {/* Continuing vertical dashed line for ancestors */}
        {depth > 0 && !isLast && (
          <Box
            sx={{
              position: "absolute",
              left: `${(depth - 1) * INDENT + 6 + 7}px`,
              top: 14,
              height: "calc(100% - 14px)",
              borderLeft: "1.5px dashed",
              borderColor: "divider",
              pointerEvents: "none",
            }}
          />
        )}

        {/* Type icon */}
        <SvgColor
          src={cfg.icon}
          sx={{
            width: 13,
            height: 13,
            color: cfg.color,
            flexShrink: 0,
            mt: "2px",
          }}
        />

        {/* Name + metrics */}
        <Box sx={{ flex: 1, minWidth: 0, ml: 0.5 }}>
          <Typography
            noWrap
            sx={{
              fontSize: 12,
              fontWeight: isSelected ? 600 : 500,
              lineHeight: "16px",
              color: "text.primary",
            }}
          >
            {spanName}
          </Typography>
          {showMetrics && (
            <Stack direction="row" spacing={0.75} sx={{ mt: 0, lineHeight: 1 }}>
              {(!visibleMetrics || visibleMetrics.latency) && (
                <Typography
                  component="span"
                  sx={{
                    fontSize: 12,
                    color: getLatencyColor(latency, rootLatency),
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "2px",
                  }}
                >
                  <Iconify icon="solar:clock-circle-linear" width={9} />
                  {formatLatency(latency)}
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
                  <Iconify icon="solar:dollar-minimalistic-linear" width={9} />
                  {formatCost(resolvedCost)}
                </Typography>
              )}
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
              {/* Root: show total rollup badge */}
              {isRoot && evalTotal > 0 && (
                <Typography
                  component="span"
                  sx={{
                    fontSize: 12,
                    color: evalFailCount > 0 ? "accent.fail" : "accent.pass",
                    fontWeight: 500,
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "2px",
                    bgcolor: (t) =>
                      alpha(
                        evalFailCount > 0
                          ? t.palette.accent.fail
                          : t.palette.accent.pass,
                        0.08,
                      ),
                    px: "3px",
                    py: "1px",
                    borderRadius: "4px",
                  }}
                >
                  <Iconify
                    icon={
                      evalFailCount > 0
                        ? "solar:shield-warning-linear"
                        : "solar:shield-check-linear"
                    }
                    width={9}
                  />
                  {`${evalPassCount}/${evalTotal}`}
                </Typography>
              )}
              {/* Non-root: single eval status chip with hover breakdown */}
              {!isRoot &&
                ownEvals.length > 0 &&
                (() => {
                  const ownPass = ownEvals.filter((e) => {
                    const s =
                      e?.score ??
                      (e?.result === true
                        ? 100
                        : e?.result === false
                          ? 0
                          : null);
                    return s != null && s >= 50;
                  }).length;
                  const ownFail = ownEvals.length - ownPass;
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
                            {ownPass}/{ownEvals.length} passed
                          </Typography>
                          {ownEvals.map((e, i) => {
                            const s =
                              e?.score ??
                              (e?.result === true
                                ? 100
                                : e?.result === false
                                  ? 0
                                  : null);
                            const pass = s != null && s >= 50;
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
                                    pass
                                      ? "solar:check-circle-linear"
                                      : "solar:danger-circle-linear"
                                  }
                                  width={12}
                                  sx={{
                                    color: pass
                                      ? "status.success.solid"
                                      : "status.danger.solid",
                                  }}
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
                                    color: pass
                                      ? "status.success.solid"
                                      : "status.danger.solid",
                                    fontWeight: 600,
                                  }}
                                >
                                  {s != null ? `${s}%` : "—"}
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
                          color: ownFail > 0 ? "accent.fail" : "accent.pass",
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
                              : "solar:shield-check-linear"
                          }
                          width={12}
                        />
                        {ownFail > 0 ? ownFail : ""}
                      </Typography>
                    </CustomTooltip>
                  );
                })()}
            </Stack>
          )}
        </Box>

        {/* Expand/collapse chevron */}
        {hasChildren && (
          <IconButton
            size="small"
            onClick={(e) => {
              e.stopPropagation();
              onToggleExpand(span.id);
            }}
            sx={{ mt: 0.25, flexShrink: 0 }}
          >
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={14}
              color="text.disabled"
              sx={{
                transform: isExpanded ? "rotate(0deg)" : "rotate(-90deg)",
                transition: "transform 150ms",
              }}
            />
          </IconButton>
        )}
      </Box>

      {/* Children */}
      {hasChildren && (
        <Collapse in={isExpanded} unmountOnExit>
          {entry.children.map((child, idx) => (
            <TreeNodeRow
              key={getSpan(child).id || idx}
              entry={child}
              depth={depth + 1}
              isLast={idx === entry.children.length - 1}
              selectedSpanId={selectedSpanId}
              onSelect={onSelect}
              expandedSet={expandedSet}
              onToggleExpand={onToggleExpand}
              showMetrics={showMetrics}
              visibleMetrics={visibleMetrics}
              rootLatency={rootLatency}
              searchQuery={searchQuery}
            />
          ))}
        </Collapse>
      )}
    </>
  );
};

TreeNodeRow.propTypes = {
  entry: PropTypes.object.isRequired,
  depth: PropTypes.number.isRequired,
  isLast: PropTypes.bool,
  selectedSpanId: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
  expandedSet: PropTypes.instanceOf(Set).isRequired,
  onToggleExpand: PropTypes.func.isRequired,
  showMetrics: PropTypes.bool,
  visibleMetrics: PropTypes.object,
  rootLatency: PropTypes.number,
  searchQuery: PropTypes.string,
  summaryRootSpanId: PropTypes.string,
  traceSummary: PropTypes.object,
};

// ---------------------------------------------------------------------------
// TraceTreeV2
// ---------------------------------------------------------------------------
const TraceTreeV2 = ({
  spans,
  selectedSpanId,
  onSelectSpan,
  showMetrics: showMetricsProp,
  visibleMetrics,
  onToggleMetrics: onToggleMetricsProp,
  onRefresh,
  showTimingSpans: showTimingProp,
  onTimingVisibilityChange,
  traceSummary = null,
  summaryRootSpanId: summaryRootSpanIdProp,
}) => {
  const [searchQuery, setSearchQuery] = useState("");
  const [showTimingLocal, setShowTimingLocal] = useState(false);
  const showTimingSpans = showTimingProp ?? showTimingLocal;
  const setShowTimingSpans = useCallback((show) => {
    setShowTimingLocal(show);
    onTimingVisibilityChange?.(show);
  }, [onTimingVisibilityChange]);
  const timingIds = useMemo(() => timingSpanIds(spans || []), [spans]);
  const visibleSpans = useMemo(
    () => (showTimingSpans ? spans : withoutTimingSpans(spans || [])),
    [spans, showTimingSpans],
  );
  const [showMetricsLocal, setShowMetricsLocal] = useState(true);
  // Use prop if provided, otherwise use local state
  const showMetrics =
    showMetricsProp !== undefined ? showMetricsProp : showMetricsLocal;
  const handleToggleMetrics =
    onToggleMetricsProp || (() => setShowMetricsLocal((p) => !p));
  const [expandedSet, setExpandedSet] = useState(() =>
    spans ? collectAllIds(spans) : new Set(),
  );

  const rootLatency = useMemo(() => getRootLatency(spans), [spans]);
  const derivedRootSpanId = useMemo(() => getSummaryRootSpanId(spans), [spans]);
  const summaryRootSpanId =
    summaryRootSpanIdProp !== undefined
      ? summaryRootSpanIdProp
      : derivedRootSpanId;
  const allIds = useMemo(
    () => (spans ? collectAllIds(spans) : new Set()),
    [spans],
  );
  const allCollapsed = expandedSet.size === 0;

  // Re-expand all when a new trace loads
  const spansKey = spans?.length ? getSpan(spans[0])?.id : null;
  React.useEffect(() => {
    if (spans) {
      setExpandedSet(collectAllIds(spans));
      setSearchQuery("");
      setShowTimingSpans(false);
    }
  }, [spansKey]); // eslint-disable-line react-hooks/exhaustive-deps

  // Direct navigation to a timing span must reveal it, not strand selection.
  useEffect(() => {
    if (timingIds.has(selectedSpanId)) setShowTimingSpans(true);
  }, [selectedSpanId, timingIds, spansKey, setShowTimingSpans]);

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
      role="region"
      aria-label="Trace Tree"
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      <TreeToolbar
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        onRefresh={onRefresh}
        allCollapsed={allCollapsed}
        onCollapseAll={handleCollapseAll}
        onExpandAll={handleExpandAll}
        showMetrics={showMetrics}
        onToggleMetrics={handleToggleMetrics}
      />
      {timingIds.size > 0 && (
        <Button
          size="small"
          color="inherit"
          aria-pressed={showTimingSpans}
          onClick={() => setShowTimingSpans(!showTimingSpans)}
          startIcon={<Iconify icon="solar:clock-circle-linear" width={14} />}
          sx={{
            alignSelf: "flex-start",
            mx: 1,
            my: 0.5,
            color: "text.secondary",
          }}
        >
          {showTimingSpans ? "Hide" : "Show"} {timingIds.size} timing{" "}
          {timingIds.size === 1 ? "span" : "spans"}
        </Button>
      )}
      <Box sx={{ flex: 1, overflow: "auto" }}>
        {visibleSpans.map((entry, idx) => (
          <TreeNodeRow
            key={getSpan(entry).id || idx}
            entry={entry}
            depth={0}
            isLast={idx === visibleSpans.length - 1}
            selectedSpanId={selectedSpanId}
            onSelect={onSelectSpan}
            expandedSet={expandedSet}
            onToggleExpand={handleToggleExpand}
            showMetrics={showMetrics}
            visibleMetrics={visibleMetrics}
            rootLatency={rootLatency}
            searchQuery={searchQuery}
            summaryRootSpanId={summaryRootSpanId}
            traceSummary={traceSummary}
          />
        ))}
      </Box>
    </Box>
  );
};

TraceTreeV2.propTypes = {
  spans: PropTypes.array,
  selectedSpanId: PropTypes.string,
  onSelectSpan: PropTypes.func.isRequired,
  showMetrics: PropTypes.bool,
  visibleMetrics: PropTypes.object,
  onToggleMetrics: PropTypes.func,
  onRefresh: PropTypes.func,
  showTimingSpans: PropTypes.bool,
  onTimingVisibilityChange: PropTypes.func,
  traceSummary: PropTypes.object,
  summaryRootSpanId: PropTypes.string,
};

export default React.memo(TraceTreeV2);
