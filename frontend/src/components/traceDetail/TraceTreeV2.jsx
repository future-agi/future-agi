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
  Menu,
  MenuItem,
  Stack,
  Tab,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import { SegmentedTabs } from "src/components/tabs/tabs";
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
import {
  collectSubtreeEvals,
  countEvalStatuses,
  evalPassOf,
  evalStatusWord,
  getOwnEvalScores,
} from "./evalScores";
import { passedOfTotal } from "./evalPassWording";
import { timingSpanIds, withoutTimingSpans } from "./timingSpans";
import { shownRowIds } from "./spanTreeKeyboard";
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

function collectErrorFeedSteps(entries) {
  const steps = [];
  const walk = (list) => {
    for (const entry of list || []) {
      const span = getSpan(entry);
      const errorFeed = span.error_feed;
      if (errorFeed?.step != null) {
        steps.push({
          id: span.id,
          step: Number(errorFeed.step),
          role: errorFeed.role || "cited_span",
          alias: errorFeed.alias || "",
          headline: errorFeed.headline || span.name || "span",
          name: span.name || "span",
          latencyMs: span.latency_ms ?? span.latency ?? null,
        });
      }
      if (entry.children?.length) walk(entry.children);
    }
  };
  walk(entries);
  steps.sort((a, b) => a.step - b.step);
  return steps;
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
  keyStepCount = 0,
  totalSpanCount = 0,
  treeMode = "all",
  onTreeModeChange,
  searchInputRef,
}) => {
  const isKeyPath = treeMode === "key_path" && keyStepCount >= 2;

  return (
    <Stack
      spacing={0.5}
      sx={{
        px: 1,
        py: 0.75,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Stack direction="row" alignItems="center" justifyContent="space-between" gap={0.5}>
        {keyStepCount >= 2 && onTreeModeChange ? (
          <SegmentedTabs
            value={isKeyPath ? "key_path" : "all"}
            onChange={(_, nextMode) => onTreeModeChange(nextMode)}
          >
            <Tab value="all" label={`All (${totalSpanCount})`} />
            <Tab value="key_path" label={`Key path (${keyStepCount})`} />
          </SegmentedTabs>
        ) : (
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.disabled",
              letterSpacing: "0.03em",
              textTransform: "none",
            }}
          >
            Trace Tree
          </Typography>
        )}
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
                  width={13}
                  color="text.disabled"
                />
              </IconButton>
            </CustomTooltip>
          )}
          {!isKeyPath && (
            <>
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
                    width={13}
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
                    width={13}
                    color="text.disabled"
                  />
                </IconButton>
              </CustomTooltip>
            </>
          )}
        </Stack>
      </Stack>
      {!isKeyPath && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            px: 0.75,
            py: 0.25,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "6px",
          }}
        >
          <Iconify icon="solar:magnifier-linear" width={11} color="text.disabled" />
          <Box
            component="input"
            ref={searchInputRef}
            placeholder="Search"
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
            sx={{
              border: "none",
              outline: "none",
              flex: 1,
              fontSize: 11,
              color: "text.primary",
              bgcolor: "transparent",
              fontFamily: "inherit",
              py: 0.25,
              "&::placeholder": { color: "text.disabled" },
            }}
          />
        </Box>
      )}
    </Stack>
  );
};

TreeToolbar.propTypes = {
  searchQuery: PropTypes.string,
  onSearchChange: PropTypes.func.isRequired,
  onRefresh: PropTypes.func,
  allCollapsed: PropTypes.bool,
  onCollapseAll: PropTypes.func.isRequired,
  onExpandAll: PropTypes.func.isRequired,
  showMetrics: PropTypes.bool,
  onToggleMetrics: PropTypes.func.isRequired,
  keyStepCount: PropTypes.number,
  totalSpanCount: PropTypes.number,
  treeMode: PropTypes.oneOf(["all", "key_path"]),
  onTreeModeChange: PropTypes.func,
  searchInputRef: PropTypes.object,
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
  const efRole = span.error_feed?.role || null;
  // _filterMatch: true = this span matched the filter, false/undefined = ancestor kept for hierarchy
  const isDimmed = entry._filterMatch === false;

  // Eval scores — roll up from entire subtree (includes self + all children)
  const subtreeEvals = useMemo(() => collectSubtreeEvals(entry), [entry]);
  const evalPassCount = subtreeEvals.pass;
  const evalFailCount = subtreeEvals.fail + subtreeEvals.error;
  const evalTotal = subtreeEvals.total;

  const ownEvals = getOwnEvalScores(entry);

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
            width: 12,
            height: 12,
            color: cfg.color,
            flexShrink: 0,
            mt: "2px",
          }}
        />

        {/* Name + metrics */}
        <Box sx={{ flex: 1, minWidth: 0, ml: 0.5 }}>
          <Stack direction="row" alignItems="center" gap={0.5} sx={{ minWidth: 0 }}>
            {(efRole === "origin_span" || efRole === "symptom_span") && (
              <Box
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: "50%",
                  flexShrink: 0,
                  bgcolor:
                    efRole === "symptom_span"
                      ? "status.danger.solid"
                      : "status.warning.solid",
                }}
              />
            )}
            <Typography
              noWrap
              sx={{
                fontSize: 12,
                fontWeight: isSelected ? 600 : 500,
                lineHeight: "14px",
                color: "text.primary",
              }}
            >
              {spanName}
            </Typography>
          </Stack>
          {showMetrics && (
            <Stack direction="row" spacing={0.75} sx={{ mt: 0, lineHeight: 1 }}>
              {(!visibleMetrics || visibleMetrics.latency) && (
                <Typography
                  component="span"
                  sx={{
                    fontSize: 11,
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
                    fontSize: 11,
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
                    fontSize: 11,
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
                    fontSize: 11,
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
                    fontSize: 11,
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
                              fontSize: 11,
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
                            const pass = verdict === true;
                            const tone =
                              verdict === null
                                ? "text.secondary"
                                : pass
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
                                      : pass
                                        ? "solar:check-circle-linear"
                                        : "solar:danger-circle-linear"
                                  }
                                  width={11}
                                  sx={{ color: tone }}
                                />
                                <Typography
                                  sx={{
                                    fontSize: 11,
                                    color: "text.primary",
                                    flex: 1,
                                  }}
                                >
                                  {e.eval_name || "eval"}
                                </Typography>
                                <Typography
                                  sx={{
                                    fontSize: 11,
                                    color: tone,
                                    fontWeight: 600,
                                  }}
                                >
                                  {verdict === null
                                    ? evalStatusWord(e)
                                    : s != null
                                      ? `${s}%`
                                      : "—"}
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
                          fontSize: 11,
                          fontWeight: 600,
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
                                : "solar:shield-linear"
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
              width={13}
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
  traceIssues = [],
  activeClusterId = null,
  defaultCompressed = false,
  onTreeModeChange,
  onSelectIssue,
  onOpenIssue,
  traceSummary = null,
  summaryRootSpanId: summaryRootSpanIdProp,
}) => {
  const [searchQuery, setSearchQuery] = useState("");
  const searchInputRef = useRef(null);
  const [issueMenuAnchor, setIssueMenuAnchor] = useState(null);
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
  const normalizedSearchQuery = searchQuery.trim();
  const [showMetricsLocal, setShowMetricsLocal] = useState(true);
  // Use prop if provided, otherwise use local state
  const showMetrics =
    showMetricsProp !== undefined ? showMetricsProp : showMetricsLocal;
  const handleToggleMetrics =
    onToggleMetricsProp || (() => setShowMetricsLocal((p) => !p));
  const [expandedSet, setExpandedSet] = useState(() =>
    spans ? collectAllIds(spans) : new Set(),
  );
  const hasSearchMatches = useMemo(
    () =>
      shownRowIds(visibleSpans, expandedSet, normalizedSearchQuery).length > 0,
    [visibleSpans, expandedSet, normalizedSearchQuery],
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
  const keySteps = useMemo(() => collectErrorFeedSteps(spans), [spans]);
  const allCollapsed = expandedSet.size === 0;

  // Re-expand all when a new trace loads
  const spansKey = spans?.length ? getSpan(spans[0])?.id : null;
  const modeScopeKey = `${spansKey ?? ""}:${defaultCompressed ? 1 : 0}`;
  const defaultMode =
    defaultCompressed && keySteps.length >= 2 ? "key_path" : "all";
  const [modeSelection, setModeSelection] = useState({
    scopeKey: modeScopeKey,
    mode: defaultMode,
  });
  const treeMode =
    keySteps.length < 2
      ? "all"
      : modeSelection.scopeKey === modeScopeKey
        ? modeSelection.mode
        : defaultMode;
  const isKeyPath = treeMode === "key_path";

  const handleTreeModeChange = useCallback(
    (nextMode) => {
      setModeSelection({ scopeKey: modeScopeKey, mode: nextMode });
      onTreeModeChange?.(nextMode);
      if (
        nextMode === "key_path" &&
        keySteps.length > 0 &&
        !keySteps.some((st) => st.id === selectedSpanId)
      ) {
        const target =
          keySteps.find((st) => st.role === "origin_span") || keySteps[0];
        if (target?.id) onSelectSpan(target.id);
      }
    },
    [modeScopeKey, onTreeModeChange, keySteps, selectedSpanId, onSelectSpan],
  );

  const handleSearchChange = useCallback((nextQuery) => {
    setSearchQuery(nextQuery);
  }, []);
  const handleClearSearch = useCallback(() => {
    setSearchQuery("");
    searchInputRef.current?.focus();
  }, []);

  const activeIssue =
    traceIssues.find((iss) => iss.cluster_id === activeClusterId) ||
    traceIssues[0] ||
    null;
  const activeIssueIdx = activeIssue
    ? traceIssues.findIndex((iss) => iss.cluster_id === activeIssue.cluster_id)
    : -1;
  const showIssueSwitcher =
    traceIssues.length > 1 || (!defaultCompressed && traceIssues.length >= 1);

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
        <Typography color="text.disabled" sx={{ fontSize: 11 }}>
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
        height: "100%",
        minHeight: 0,
        overflow: "hidden",
      }}
    >
      <TreeToolbar
        searchQuery={searchQuery}
        onSearchChange={handleSearchChange}
        onRefresh={onRefresh}
        allCollapsed={allCollapsed}
        onCollapseAll={handleCollapseAll}
        onExpandAll={handleExpandAll}
        showMetrics={showMetrics}
        onToggleMetrics={handleToggleMetrics}
        keyStepCount={keySteps.length}
        totalSpanCount={allIds.size}
        treeMode={treeMode}
        onTreeModeChange={handleTreeModeChange}
        searchInputRef={searchInputRef}
      />
      {showIssueSwitcher && activeIssue && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          gap={0.5}
          sx={{
            px: 1.25,
            py: 0.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box
            component={traceIssues.length > 1 ? "button" : "div"}
            type={traceIssues.length > 1 ? "button" : undefined}
            onClick={
              traceIssues.length > 1
                ? (e) => setIssueMenuAnchor(e.currentTarget)
                : undefined
            }
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.625,
              flex: 1,
              minWidth: 0,
              border: 0,
              p: 0,
              bgcolor: "transparent",
              cursor: traceIssues.length > 1 ? "pointer" : "default",
              textAlign: "left",
              fontFamily: "inherit",
              borderRadius: "4px",
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "primary.main",
                outlineOffset: -2,
              },
            }}
          >
            <Box
              sx={{
                width: 6,
                height: 6,
                borderRadius: "50%",
                bgcolor: "status.danger.solid",
                flexShrink: 0,
              }}
            />
            <CustomTooltip
              show={Boolean(activeIssue.title)}
              title={activeIssue.title || ""}
              placement="top"
              arrow
              size="small"
              type="black"
            >
              <Typography
                noWrap
                variant="s1"
                sx={{ color: "text.primary", flex: 1, minWidth: 0 }}
              >
                <Box
                  component="span"
                  sx={{ color: "text.secondary", fontWeight: 500, mr: 0.625 }}
                >
                  {traceIssues.length > 1
                    ? `Issue ${activeIssueIdx + 1} of ${traceIssues.length}:`
                    : "Issue:"}
                </Box>
                {activeIssue.title}
              </Typography>
            </CustomTooltip>
            {traceIssues.length > 1 && (
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={11}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              />
            )}
          </Box>
          {onOpenIssue && (
            <CustomTooltip
              show
              title="Open issue in Error Feed"
              placement="top"
              arrow
              size="small"
              type="black"
            >
              <IconButton
                size="small"
                aria-label="Open issue in Error Feed"
                onClick={() => onOpenIssue(activeIssue.cluster_id)}
                sx={{ p: 0.25, color: "text.secondary" }}
              >
                <Iconify icon="solar:arrow-right-up-linear" width={13} />
              </IconButton>
            </CustomTooltip>
          )}
          <Menu
            anchorEl={issueMenuAnchor}
            open={Boolean(issueMenuAnchor)}
            onClose={() => setIssueMenuAnchor(null)}
            PaperProps={{
              sx: { maxWidth: 320 },
            }}
          >
            {traceIssues.map((iss, idx) => (
              <MenuItem
                key={iss.cluster_id}
                selected={iss.cluster_id === activeIssue.cluster_id}
                onClick={() => {
                  setIssueMenuAnchor(null);
                  onSelectIssue?.(iss.cluster_id);
                }}
              >
                <Stack gap={0.15} sx={{ minWidth: 0 }}>
                  <Typography
                    variant="s1"
                    sx={{
                      fontWeight: 500,
                      color: "text.primary",
                      whiteSpace: "normal",
                    }}
                  >
                    {idx + 1}. {iss.title}
                  </Typography>
                  {iss.origin_alias && (
                    <Typography
                      variant="s3"
                      sx={{ color: "text.tertiary", fontFamily: "monospace" }}
                    >
                      {iss.origin_alias}
                      {iss.symptom_alias &&
                      iss.symptom_alias !== iss.origin_alias
                        ? ` → ${iss.symptom_alias}`
                        : ""}
                    </Typography>
                  )}
                </Stack>
              </MenuItem>
            ))}
          </Menu>
        </Stack>
      )}
      {!isKeyPath && timingIds.size > 0 && (
        <Button
          size="small"
          color="inherit"
          aria-pressed={showTimingSpans}
          onClick={() => setShowTimingSpans(!showTimingSpans)}
          startIcon={<Iconify icon="solar:clock-circle-linear" width={13} />}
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
        {!isKeyPath && normalizedSearchQuery && !hasSearchMatches ? (
          <Stack
            role="status"
            alignItems="center"
            justifyContent="center"
            spacing={0.75}
            sx={{ p: 2, minHeight: 120, textAlign: "center" }}
          >
            <Typography color="text.secondary" sx={{ fontSize: 12 }}>
              No spans match this search
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={handleClearSearch}
            >
              Clear search
            </Button>
          </Stack>
        ) : isKeyPath ? (
          <Box>
            {keySteps.map((st, idx) => {
              const selected = selectedSpanId === st.id;
              const isOrig = st.role === "origin_span";
              const isSymp = st.role === "symptom_span";
              return (
                <Box
                  key={st.id || idx}
                  component="button"
                  type="button"
                  onClick={() => {
                    if (!selected) onSelectSpan(st.id);
                  }}
                  sx={{
                    width: "100%",
                    display: "block",
                    textAlign: "left",
                    border: 0,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                    bgcolor: selected ? "action.selected" : "transparent",
                    px: 1.25,
                    py: 1,
                    cursor: "pointer",
                    fontFamily: "inherit",
                    "&:hover": {
                      bgcolor: selected ? "action.selected" : "action.hover",
                    },
                    "&:focus-visible": {
                      outline: "2px solid",
                      outlineColor: "primary.main",
                      outlineOffset: -2,
                    },
                  }}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    gap={0.75}
                    sx={{ mb: 0.25 }}
                  >
                    <Stack direction="row" alignItems="center" gap={0.5}>
                      <Typography variant="s3" color="text.tertiary">
                        {st.step}.
                      </Typography>
                      <Typography
                        variant="s3"
                        sx={{
                          fontWeight: 500,
                          color: isSymp
                            ? "status.danger.fg"
                            : isOrig
                              ? "status.warning.fg"
                              : "text.secondary",
                        }}
                      >
                        {isOrig
                          ? "Origin"
                          : isSymp
                            ? "Failure"
                            : `Step ${st.step}`}
                      </Typography>
                    </Stack>
                    <Typography
                      variant="s3"
                      color="text.tertiary"
                      sx={{
                        fontFamily: "monospace",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {st.alias}
                      {st.latencyMs != null
                        ? ` · ${formatLatency(st.latencyMs)}`
                        : ""}
                    </Typography>
                  </Stack>
                  <Typography
                    variant="s1"
                    sx={{
                      color: "text.primary",
                      fontWeight: selected ? 500 : 400,
                      display: "-webkit-box",
                      WebkitLineClamp: 2,
                      WebkitBoxOrient: "vertical",
                      overflow: "hidden",
                    }}
                  >
                    {st.headline}
                  </Typography>
                  <Typography
                    noWrap
                    variant="s3"
                    color="text.tertiary"
                    sx={{ fontFamily: "monospace", mt: 0.25 }}
                  >
                    {st.name}
                  </Typography>
                </Box>
              );
            })}
          </Box>
        ) : (
          visibleSpans.map((entry, idx) => (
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
              searchQuery={normalizedSearchQuery}
              summaryRootSpanId={summaryRootSpanId}
              traceSummary={traceSummary}
            />
          ))
        )}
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
  traceIssues: PropTypes.array,
  activeClusterId: PropTypes.string,
  defaultCompressed: PropTypes.bool,
  onTreeModeChange: PropTypes.func,
  onSelectIssue: PropTypes.func,
  onOpenIssue: PropTypes.func,
  traceSummary: PropTypes.object,
  summaryRootSpanId: PropTypes.string,
};

export default React.memo(TraceTreeV2);
