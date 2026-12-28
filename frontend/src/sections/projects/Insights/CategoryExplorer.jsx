import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { useLocation, useNavigate } from "react-router";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import Iconify from "src/components/iconify";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import {
  HUB_TARGET,
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { UNITS, unitWord } from "src/sections/projects/observePopulation";
import {
  CategoryTracking,
  TrackCategoryMenuItem,
} from "src/sections/topics/explore/track/TrackCategoryMenuItem";
import { CitationChip, EvidenceQuote } from "./Citation";
import { UNITS_PAGE, collectRunUnits, useRunUnits } from "./insightsApi";
import { isMutedCategory, sortCategoryTree } from "./insightsDistribution";
import {
  formatCost,
  formatCount,
  formatDay,
  formatLatency,
  formatPercent,
  formatSentiment,
  formatWhen,
  humanizeKey,
  humanizeValue,
} from "./insightsFormat";
import { useCancellable, useOneColumn } from "./insightsHooks";
import { unitLink, unitsGridLink } from "./insightsLinks";
import { askSeed } from "./insightsScope";
import {
  notableDirection,
  notableText,
  notableTooltip,
  sortNotable,
} from "./insightsNotable";
import { useReport } from "./reportContext";
import { categoryReportBack } from "./reportSeedBanner";
import {
  AttributePills,
  ErrorState,
  Swatch,
  ToneChip,
  toneColor,
} from "./parts";

const TREE_WIDTH = 280;
// How wide a screen has room for a statement's words beside the app's menu, the
// tree and the other columns of its row; and for a row with more columns: one
// of attributes, or the time, user and numbers of each session.
const TWO_COLUMNS_FROM = 1200;
const MORE_COLUMNS_FROM = 1400;

// ─── Tree ───────────────────────────────────────────────────────────────────

function TreeItem({
  category,
  depth,
  selected,
  expandable,
  expanded,
  onToggle,
  onOpen,
}) {
  const report = useReport();
  const muted = isMutedCategory(category);
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.5}
      role="treeitem"
      aria-selected={selected}
      aria-expanded={expandable ? expanded : undefined}
      tabIndex={0}
      onClick={() => onOpen(category.id)}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onOpen(category.id);
        }
        if (expandable && event.key === "ArrowRight" && !expanded)
          onToggle(category.id);
        if (expandable && event.key === "ArrowLeft" && expanded)
          onToggle(category.id);
      }}
      sx={{
        pl: depth ? 3.5 : 0.5,
        pr: 1,
        py: 0.625,
        borderRadius: 1,
        cursor: "pointer",
        bgcolor: selected ? "action.selected" : "transparent",
        color: muted ? "text.secondary" : "text.primary",
        "&:hover": { bgcolor: selected ? "action.selected" : "action.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: -2,
        },
      }}
    >
      {!depth && (
        <Box sx={{ width: 20, flexShrink: 0, display: "flex" }}>
          {expandable && (
            <IconButton
              size="small"
              tabIndex={-1}
              aria-label={`${expanded ? "Hide" : "Show"} subcategories of ${category.name}`}
              onClick={(event) => {
                event.stopPropagation();
                onToggle(category.id);
              }}
              sx={{ p: 0.25 }}
            >
              <Iconify
                icon={
                  expanded
                    ? "solar:alt-arrow-down-linear"
                    : "solar:alt-arrow-right-linear"
                }
                width={14}
              />
            </IconButton>
          )}
        </Box>
      )}
      {!depth && <Swatch color={report.colorOf(category.id)} size={8} />}
      <Typography
        variant="body2"
        noWrap
        title={category.name}
        sx={{
          flex: 1,
          minWidth: 0,
          typography: "m3",
          fontWeight: selected ? 600 : depth ? 400 : 500,
        }}
      >
        {category.name}
      </Typography>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
      >
        {formatCount(category.stats?.count)}
      </Typography>
    </Stack>
  );
}

TreeItem.propTypes = {
  category: PropTypes.object.isRequired,
  depth: PropTypes.number,
  selected: PropTypes.bool,
  expandable: PropTypes.bool,
  expanded: PropTypes.bool,
  onToggle: PropTypes.func,
  onOpen: PropTypes.func.isRequired,
};

function CategoryTree({ categoryId }) {
  const report = useReport();
  // A folded sub's id opens its top.
  const current = report.categoriesById.get(categoryId);
  const currentId = current?.id || categoryId;
  const currentTop = current?.level === 2 ? current.parent_id : currentId;
  const [expanded, setExpanded] = useState(() => new Set([currentTop]));
  const rows = useMemo(() => sortCategoryTree(report.tree), [report.tree]);
  const toggle = (id) =>
    setExpanded((value) => {
      const next = new Set(value);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  return (
    <Box component="nav" aria-label="Categories">
      <Typography
        variant="s3"
        color="text.secondary"
        fontWeight="fontWeightMedium"
        sx={{ display: "block", px: 0.5, mb: 0.5 }}
      >
        Categories
      </Typography>
      <Stack role="tree" spacing={0.25}>
        {rows.map((row) => {
          const open = expanded.has(row.id) || row.id === currentTop;
          return (
            <React.Fragment key={row.id}>
              <TreeItem
                category={row}
                depth={0}
                selected={row.id === currentId}
                expandable={row.expandable}
                expanded={open}
                onToggle={toggle}
                onOpen={report.openCategory}
              />
              {row.expandable &&
                open &&
                row.childRows.map((child) => (
                  <TreeItem
                    key={child.id}
                    category={child}
                    depth={1}
                    selected={child.id === currentId}
                    onOpen={report.openCategory}
                  />
                ))}
            </React.Fragment>
          );
        })}
      </Stack>
    </Box>
  );
}

CategoryTree.propTypes = { categoryId: PropTypes.string.isRequired };

// ─── Header ─────────────────────────────────────────────────────────────────

function Kpi({ label, value, compare, tone }) {
  const theme = useTheme();
  return (
    <Box
      sx={{
        px: 1.5,
        py: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        minWidth: 0,
      }}
    >
      <Typography
        variant="caption"
        color="text.secondary"
        component="div"
        noWrap
        sx={{ lineHeight: "14px" }}
      >
        {label}
      </Typography>
      <Typography
        variant="body2"
        component="div"
        sx={{
          fontWeight: 600,
          fontVariantNumeric: "tabular-nums",
          color: tone ? toneColor(theme, tone) : "text.primary",
          lineHeight: "18px",
        }}
      >
        {value}
        {compare && (
          <Box
            component="span"
            sx={{
              ml: 0.5,
              fontWeight: 400,
              color: "text.secondary",
              typography: "s1",
            }}
          >
            {compare}
          </Box>
        )}
      </Typography>
    </Box>
  );
}

Kpi.propTypes = {
  label: PropTypes.node.isRequired,
  value: PropTypes.node,
  compare: PropTypes.node,
  tone: PropTypes.string,
};

// A rate that is clearly worse than the report's overall rate reads as bad.
const rateTone = (value, overall, higherIsWorse = true) => {
  if (!Number.isFinite(value) || !Number.isFinite(overall)) return undefined;
  const gap = value - overall;
  if (Math.abs(gap) < 0.1) return undefined;
  return gap > 0 === higherIsWorse ? "bad" : "good";
};

function kpis(stats, totals, unit, lens) {
  const plural = (UNITS[unit] || UNITS.traces).plural;
  const vs = (value, format) =>
    Number.isFinite(value) ? `vs ${format(value)}` : undefined;
  return [
    {
      key: "count",
      label: humanizeKey(plural),
      value: formatCount(stats.count),
    },
    unit !== "users" && {
      key: "users",
      label: "Users",
      value: formatCount(stats.users),
    },
    lens !== "failures" &&
      Number.isFinite(stats.failure_rate) && {
        key: "failure",
        label: "Agent failure",
        value: formatPercent(stats.failure_rate),
        compare: vs(totals.failure_rate, formatPercent),
        tone: rateTone(stats.failure_rate, totals.failure_rate),
      },
    Number.isFinite(stats.unresolved_rate) && {
      key: "unresolved",
      label: "Unresolved",
      value: formatPercent(stats.unresolved_rate),
      compare: vs(totals.unresolved_rate, formatPercent),
      tone: rateTone(stats.unresolved_rate, totals.unresolved_rate),
    },
    Number.isFinite(stats.sentiment) && {
      key: "sentiment",
      label: "Sentiment",
      value: formatSentiment(stats.sentiment),
      compare: vs(totals.sentiment, formatSentiment),
      tone:
        Number.isFinite(totals.sentiment) &&
        Math.abs(stats.sentiment - totals.sentiment) >= 0.5
          ? stats.sentiment > totals.sentiment
            ? "good"
            : "bad"
          : undefined,
    },
    Number.isFinite(stats.latency_ms) && {
      key: "latency",
      label: "Median latency",
      value: formatLatency(stats.latency_ms),
      compare: vs(totals.latency_ms, formatLatency),
    },
    stats.cost > 0 && {
      key: "cost",
      label: "Avg cost",
      value: formatCost(stats.cost),
    },
    ...Object.entries(stats.attributes || {}).map(([key, summary]) => ({
      key: `attr-${key}`,
      label: humanizeKey(key),
      value:
        summary.type === "boolean"
          ? formatPercent(summary.rate)
          : summary.type === "number"
            ? Number(summary.mean).toFixed(1)
            : summary.top?.[0]?.value || "–",
    })),
  ].filter(Boolean);
}

// Every day the report covers, so quiet days show as gaps.
function dayRange(daily, reportDaily) {
  const keys = Object.keys({ ...(reportDaily || {}), ...(daily || {}) }).sort();
  if (!keys.length) return [];
  const days = [];
  const end = new Date(`${keys[keys.length - 1]}T00:00:00Z`);
  for (
    let day = new Date(`${keys[0]}T00:00:00Z`);
    day <= end && days.length < 120;
    day = new Date(day.getTime() + 86400000)
  ) {
    const key = day.toISOString().slice(0, 10);
    days.push({ key, count: daily?.[key] || 0 });
  }
  return days;
}

function DailyBars({ daily, reportDaily, color }) {
  const days = dayRange(daily, reportDaily);
  if (days.length < 2) return null;
  const max = Math.max(1, ...days.map((d) => d.count));
  return (
    <Box sx={{ width: 200, flexShrink: 0 }}>
      <Typography
        variant="caption"
        color="text.secondary"
        component="div"
        sx={{ mb: 0.5 }}
      >
        By day
      </Typography>
      <Stack
        direction="row"
        alignItems="flex-end"
        sx={{ height: 44, gap: "2px" }}
        role="img"
        aria-label={days.map((d) => `${d.key}: ${d.count}`).join(", ")}
      >
        {days.map((day) => (
          <Tooltip
            key={day.key}
            arrow
            describeChild
            title={`${formatDay(`${day.key}T12:00:00Z`)}: ${formatCount(day.count)}`}
          >
            <Box
              sx={{
                flex: 1,
                maxWidth: 24,
                height: day.count
                  ? `${Math.max(8, (day.count / max) * 100)}%`
                  : "2px",
                bgcolor: day.count ? color || "text.secondary" : "divider",
                borderRadius: "3px 3px 0 0",
              }}
            />
          </Tooltip>
        ))}
      </Stack>
      <Stack direction="row" justifyContent="space-between" sx={{ mt: 0.25 }}>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ typography: "s2" }}
        >
          {formatDay(`${days[0].key}T12:00:00Z`)}
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ typography: "s2" }}
        >
          {formatDay(`${days[days.length - 1].key}T12:00:00Z`)}
        </Typography>
      </Stack>
    </Box>
  );
}

DailyBars.propTypes = {
  daily: PropTypes.object,
  reportDaily: PropTypes.object,
  color: PropTypes.string,
};

function NotableSentences({ notes }) {
  const theme = useTheme();
  if (!notes.length) return null;
  return (
    <Stack component="ul" spacing={0.5} sx={{ m: 0, p: 0, listStyle: "none" }}>
      {notes.map((note) => {
        const higher = note.value > note.rest;
        return (
          <Tooltip
            key={`${note.metric}-${note.kind}`}
            arrow
            placement="top-start"
            describeChild
            title={notableTooltip(note)}
          >
            <Stack
              component="li"
              direction="row"
              spacing={0.75}
              alignItems="flex-start"
            >
              <Iconify
                icon={
                  higher ? "solar:arrow-up-linear" : "solar:arrow-down-linear"
                }
                width={13}
                sx={{
                  mt: "3px",
                  flexShrink: 0,
                  color: toneColor(theme, notableDirection(note)),
                }}
              />
              <Typography variant="body2" sx={{ typography: "m3" }}>
                {notableText(note)}
              </Typography>
            </Stack>
          </Tooltip>
        );
      })}
    </Stack>
  );
}

NotableSentences.propTypes = { notes: PropTypes.array.isRequired };

function RootCause({ insight }) {
  if (!insight?.root_cause) return null;
  const quote = insight.evidence?.find((e) => e?.quote);
  return (
    <Box
      sx={{
        p: 1.5,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        display: "grid",
        gridTemplateColumns: {
          xs: "minmax(0, 1fr)",
          md: "88px minmax(0, 1fr)",
        },
        rowGap: 1,
        columnGap: 1.5,
      }}
    >
      <Typography variant="caption" fontWeight={600} sx={{ pt: "2px" }}>
        Root cause
      </Typography>
      <Box>
        <Typography variant="body2" sx={{ typography: "s1_2" }}>
          {insight.root_cause}
        </Typography>
        {quote && (
          <Stack
            direction="row"
            spacing={0.75}
            alignItems="flex-end"
            sx={{ mt: 1 }}
          >
            <EvidenceQuote quote={quote.quote} dense sx={{ flex: 1 }} />
            {quote.unit_id && <CitedUnit unitId={quote.unit_id} />}
          </Stack>
        )}
      </Box>
      {insight.fix && (
        <>
          <Typography variant="caption" fontWeight={600} sx={{ pt: "2px" }}>
            Fix
          </Typography>
          <Typography variant="body2" sx={{ typography: "s1_2" }}>
            {insight.fix}
          </Typography>
        </>
      )}
    </Box>
  );
}

RootCause.propTypes = { insight: PropTypes.object };

// A citation chip for a unit that may or may not have a report number.
function CitedUnit({ unitId }) {
  const report = useReport();
  let n = null;
  report.refIndex.forEach((entry, key) => {
    if (n === null && entry.unitId === unitId) n = key;
  });
  if (n !== null) return <CitationChip n={n} unitId={unitId} />;
  return (
    <Button
      size="small"
      color="inherit"
      onClick={() => report.openExample(unitId)}
      sx={{ flexShrink: 0, minWidth: 0 }}
    >
      Open
    </Button>
  );
}

CitedUnit.propTypes = { unitId: PropTypes.string.isRequired };

// ─── Tables ─────────────────────────────────────────────────────────────────

const OUTCOME_TONE = {
  resolved: "good",
  partially_resolved: "neutral",
  escalated: "neutral",
  unresolved: "bad",
  abandoned: "bad",
};

function Pager({ offset, count, total, onOffset }) {
  if (total <= UNITS_PAGE) return null;
  const last = Math.min(total, offset + count);
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="flex-end"
      spacing={0.5}
      sx={{ px: 1, py: 0.5 }}
    >
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ fontVariantNumeric: "tabular-nums" }}
      >
        {formatCount(offset + 1)}–{formatCount(last)} of {formatCount(total)}
      </Typography>
      <IconButton
        size="small"
        aria-label="Previous page"
        disabled={offset === 0}
        onClick={() => onOffset(Math.max(0, offset - UNITS_PAGE))}
      >
        <Iconify icon="solar:alt-arrow-left-linear" width={16} />
      </IconButton>
      <IconButton
        size="small"
        aria-label="Next page"
        disabled={last >= total}
        onClick={() => onOffset(offset + UNITS_PAGE)}
      >
        <Iconify icon="solar:alt-arrow-right-linear" width={16} />
      </IconButton>
    </Stack>
  );
}

Pager.propTypes = {
  offset: PropTypes.number.isRequired,
  count: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  onOffset: PropTypes.func.isRequired,
};

const tableSx = {
  tableLayout: "fixed",
  "& td, & th": { borderColor: "divider" },
  "& thead th": {
    bgcolor: "background.neutral",
    color: "text.secondary",
    typography: "s1",
    fontWeight: 500,
    py: 0.75,
    whiteSpace: "nowrap",
  },
  "& tbody td": { typography: "m3", verticalAlign: "top", py: 1 },
  "& tbody tr": { cursor: "pointer" },
};

const clamp = (lines) => ({
  display: "-webkit-box",
  WebkitLineClamp: lines,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
});

// What a row's other columns say, on one line under its words where the screen
// has room for one column.
function RowDetails({ children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      useFlexGap
      sx={{
        mt: 0.5,
        columnGap: 1,
        rowGap: 0.5,
        typography: "s1",
        color: "text.secondary",
        fontVariantNumeric: "tabular-nums",
        overflowWrap: "anywhere",
      }}
    >
      {children}
    </Stack>
  );
}

RowDetails.propTypes = { children: PropTypes.node };

function OutcomeChip({ outcome }) {
  return (
    <ToneChip
      label={humanizeValue(outcome)}
      tone={OUTCOME_TONE[outcome] || "neutral"}
      sx={{ height: 20, typography: "s2" }}
    />
  );
}

OutcomeChip.propTypes = { outcome: PropTypes.string.isRequired };

function SummariesTable({ units, onOpen, oneColumn }) {
  const hasAttributes = units.some(
    (u) => Object.keys(u.facets?.attributes || {}).length > 0,
  );
  return (
    <Table size="small" sx={tableSx}>
      <TableHead>
        <TableRow>
          <TableCell>Summary</TableCell>
          {!oneColumn && (
            <>
              <TableCell sx={{ width: 124 }}>Outcome</TableCell>
              <TableCell align="right" sx={{ width: 84 }}>
                Sentiment
              </TableCell>
              <TableCell sx={{ width: 190 }}>Failure</TableCell>
              {hasAttributes && (
                <TableCell sx={{ width: 180 }}>Attributes</TableCell>
              )}
            </>
          )}
        </TableRow>
      </TableHead>
      <TableBody>
        {units.map((unit) => {
          const facets = unit.facets || {};
          const sentiment = Number.isFinite(facets.sentiment)
            ? `${facets.sentiment}/5`
            : "";
          const answer =
            unit.lens_answer && unit.lens_answer !== unit.summary
              ? unit.lens_answer
              : "";
          return (
            <TableRow
              key={unit.unit_id}
              hover
              tabIndex={0}
              onClick={() => onOpen(unit.unit_id)}
              onKeyDown={(event) => {
                if (event.key === "Enter") onOpen(unit.unit_id);
              }}
              sx={{
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: -2,
                },
              }}
            >
              <TableCell>
                <Tooltip
                  arrow
                  placement="top-start"
                  enterDelay={500}
                  describeChild
                  title={answer ? `Answer: ${answer}` : ""}
                >
                  <Box>
                    <Typography
                      variant="body2"
                      sx={{ typography: "m3", ...clamp(oneColumn ? 5 : 2) }}
                    >
                      {unit.summary || unit.label || unit.excerpt}
                    </Typography>
                    {answer && (
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ display: "block", ...clamp(oneColumn ? 4 : 1) }}
                      >
                        {answer}
                      </Typography>
                    )}
                    {oneColumn && (
                      <RowDetails>
                        {facets.outcome && (
                          <OutcomeChip outcome={facets.outcome} />
                        )}
                        {sentiment && <span>Sentiment {sentiment}</span>}
                        {facets.failure_mode && (
                          <span>{humanizeValue(facets.failure_mode)}</span>
                        )}
                        {hasAttributes && (
                          <AttributePills attributes={facets.attributes} />
                        )}
                      </RowDetails>
                    )}
                  </Box>
                </Tooltip>
              </TableCell>
              {!oneColumn && (
                <>
                  <TableCell>
                    {facets.outcome ? (
                      <OutcomeChip outcome={facets.outcome} />
                    ) : (
                      "–"
                    )}
                  </TableCell>
                  <TableCell
                    align="right"
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {sentiment || "–"}
                  </TableCell>
                  <TableCell>
                    <Typography
                      variant="body2"
                      color={
                        facets.failure_mode ? "text.primary" : "text.disabled"
                      }
                      sx={{ typography: "s1", ...clamp(2) }}
                    >
                      {facets.failure_mode
                        ? humanizeValue(facets.failure_mode)
                        : "None"}
                    </Typography>
                  </TableCell>
                  {hasAttributes && (
                    <TableCell>
                      <AttributePills attributes={facets.attributes} />
                    </TableCell>
                  )}
                </>
              )}
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}

SummariesTable.propTypes = {
  units: PropTypes.array.isRequired,
  onOpen: PropTypes.func.isRequired,
  oneColumn: PropTypes.bool,
};

function ItemsTable({ units, unit, onOpen, oneColumn }) {
  return (
    <Table size="small" sx={tableSx}>
      <TableHead>
        <TableRow>
          {!oneColumn && (
            <>
              <TableCell sx={{ width: 128 }}>Time</TableCell>
              <TableCell sx={{ width: 140 }}>User</TableCell>
            </>
          )}
          <TableCell>{unit === "traces" ? "Input" : "First message"}</TableCell>
          {!oneColumn && (
            <>
              <TableCell align="right" sx={{ width: 60 }}>
                Turns
              </TableCell>
              <TableCell align="right" sx={{ width: 80 }}>
                Latency
              </TableCell>
              <TableCell align="right" sx={{ width: 72 }}>
                Cost
              </TableCell>
              <TableCell align="right" sx={{ width: 64 }}>
                Errors
              </TableCell>
            </>
          )}
          <TableCell sx={{ width: 36 }} />
        </TableRow>
      </TableHead>
      <TableBody>
        {units.map((row) => {
          const metrics = row.metrics || {};
          return (
            <TableRow
              key={row.unit_id}
              hover
              tabIndex={0}
              onClick={() => onOpen(row)}
              onKeyDown={(event) => {
                if (event.key === "Enter") onOpen(row);
              }}
              sx={{
                "&:hover .go": { color: "text.primary" },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: -2,
                },
                "& td": { fontVariantNumeric: "tabular-nums" },
              }}
            >
              {!oneColumn && (
                <>
                  <TableCell
                    sx={{ whiteSpace: "nowrap", color: "text.secondary" }}
                  >
                    {formatWhen(row.time)}
                  </TableCell>
                  <TableCell>
                    <Typography
                      variant="body2"
                      noWrap
                      sx={{ typography: "m3", maxWidth: 140 }}
                      title={row.user_id}
                    >
                      {row.user_id || "–"}
                    </Typography>
                  </TableCell>
                </>
              )}
              <TableCell>
                <Typography
                  variant="body2"
                  sx={{ typography: "m3", ...clamp(oneColumn ? 3 : 1) }}
                >
                  {row.excerpt || row.label || "–"}
                </Typography>
                {oneColumn && (
                  <RowDetails>
                    <span>{formatWhen(row.time)}</span>
                    {row.user_id && <span>{row.user_id}</span>}
                    {Number.isFinite(metrics.turns) && (
                      <span>
                        {formatCount(metrics.turns)}{" "}
                        {metrics.turns === 1 ? "turn" : "turns"}
                      </span>
                    )}
                    {Number.isFinite(metrics.latency_ms) && (
                      <span>{formatLatency(metrics.latency_ms)}</span>
                    )}
                    {metrics.cost > 0 && (
                      <span>{formatCost(metrics.cost)}</span>
                    )}
                    {metrics.errors > 0 && (
                      <Box component="span" sx={{ color: "status.danger.fg" }}>
                        {formatCount(metrics.errors)}{" "}
                        {metrics.errors === 1 ? "error" : "errors"}
                      </Box>
                    )}
                  </RowDetails>
                )}
              </TableCell>
              {!oneColumn && (
                <>
                  <TableCell align="right">
                    {formatCount(metrics.turns)}
                  </TableCell>
                  <TableCell align="right">
                    {formatLatency(metrics.latency_ms)}
                  </TableCell>
                  <TableCell align="right">
                    {metrics.cost > 0 ? formatCost(metrics.cost) : "–"}
                  </TableCell>
                  <TableCell
                    align="right"
                    sx={{
                      color:
                        metrics.errors > 0 ? "status.danger.fg" : undefined,
                    }}
                  >
                    {formatCount(metrics.errors)}
                  </TableCell>
                </>
              )}
              <TableCell padding="none">
                <Iconify
                  className="go"
                  icon="solar:arrow-right-up-linear"
                  width={14}
                  sx={{ color: "text.disabled", mt: "10px" }}
                />
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}

ItemsTable.propTypes = {
  units: PropTypes.array.isRequired,
  unit: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  oneColumn: PropTypes.bool,
};

// ─── Explorer ───────────────────────────────────────────────────────────────

function MoreMenu({
  disabled,
  busy,
  onPatterns,
  onGrid,
  canGrid,
  track = null,
}) {
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);
  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions for this category"
        onClick={(event) => setAnchor(event.currentTarget)}
        disabled={disabled}
        sx={{ border: "1px solid", borderColor: "divider" }}
      >
        {busy ? (
          <CircularProgress size={16} thickness={5} />
        ) : (
          <Iconify icon="solar:menu-dots-bold" width={16} />
        )}
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          onClick={() => {
            setAnchor(null);
            onPatterns();
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:structure-linear" width={16} />
          </ListItemIcon>
          <ListItemText
            primary="Find patterns inside"
            secondary="A new report on just this category"
            secondaryTypographyProps={{ variant: "caption" }}
          />
        </MenuItem>
        {canGrid && (
          <MenuItem
            onClick={() => {
              setAnchor(null);
              onGrid();
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:list-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              primary="Open all in grid"
              secondary="The Traces view filtered to these"
              secondaryTypographyProps={{ variant: "caption" }}
            />
          </MenuItem>
        )}
        {track && <Divider />}
        {track && (
          <TrackCategoryMenuItem
            projectId={track.projectId}
            config={{ id: track.reportId }}
            run={track.run}
            category={track.category}
            lensId={track.tracking.lensId}
            lensName={track.tracking.lensName}
            unitOne={track.tracking.unitOne}
            tracked={
              track.tracking.byCategory.get(String(track.category.id)) || null
            }
            onClose={close}
          />
        )}
      </Menu>
    </>
  );
}

MoreMenu.propTypes = {
  disabled: PropTypes.bool,
  busy: PropTypes.bool,
  onPatterns: PropTypes.func.isRequired,
  onGrid: PropTypes.func.isRequired,
  canGrid: PropTypes.bool,
  // Track the category as a topic: {projectId, reportId, run, category,
  // tracking}, while Topics can take it.
  track: PropTypes.object,
};

/**
 * A category up close, LangSmith-style: the category tree on the left; on
 * the right its numbers, what sets it apart, its root cause and every item
 * in it as summaries or raw rows. On a phone or a small screen, one column.
 */
export default function CategoryExplorer({
  categoryId,
  reportId,
  reportName,
  run,
  lens,
  reportLens,
  onBack,
}) {
  const navigate = useNavigate();
  const here = useLocation();
  const { inHub } = useInsightsHub();
  const handoff = inHub ? { target: HUB_TARGET } : undefined;
  const report = useReport();
  const category = report.categoriesById.get(categoryId);
  const parent = category?.parent_id
    ? report.categoriesById.get(category.parent_id)
    : null;
  const [view, setView] = useState("summaries");
  const [offset, setOffset] = useState(0);
  const oneColumn = useOneColumn(
    run.settings?.attributes?.length ? MORE_COLUMNS_FROM : TWO_COLUMNS_FROM,
  );
  const itemsInWords = useOneColumn(MORE_COLUMNS_FROM);
  const [treeOpen, setTreeOpen] = useState(false);
  const unit = run.unit;
  const plural = (UNITS[unit] || UNITS.traces).plural;
  const totals = run.result?.totals || {};
  // The same units whichever id opened it: a folded sub opens its top.
  const params =
    category?.level === 2
      ? { sub_category_id: category.id }
      : { category_id: category?.id || categoryId };
  const units = useRunUnits(run.id, { ...params, offset, limit: UNITS_PAGE });
  const collecting = useCancellable("The examples could not be collected.");
  // Instant eval is Enterprise: without it, Measure is marked and opens its
  // gate.
  const askDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);

  if (!category)
    return (
      <Box sx={{ px: 3, py: 2.5 }}>
        <Button
          size="small"
          color="inherit"
          onClick={onBack}
          startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
        >
          Back to report
        </Button>
        <Alert severity="info" sx={{ mt: 2 }}>
          This category is not part of this run. It may come from another run of
          the report.
        </Alert>
      </Box>
    );

  const stats = category.stats || {};
  const color = report.colorOf(category.id);
  const notes = sortNotable(category.notable);
  const rows = units.data?.units || [];
  const total = units.data?.total || 0;

  // Over the rows the report read: its filters and date (a preset's window
  // moved to now).
  const measure = () =>
    navigate(
      askLink(
        report.projectId,
        {
          ...askSeed(run.scope, unit),
          unit,
          source: `the report “${reportName}”`,
          questions: [
            {
              question:
                `Is this an example of “${category.name}”? ${category.description || ""}`.trim(),
              answerType: "yes_no",
            },
          ],
        },
        handoff,
      ),
    );

  const findPatterns = () =>
    collecting.run(async (signal) => {
      const all = await collectRunUnits(run.id, params, signal);
      navigate(
        insightsReportLink(
          report.projectId,
          {
            unit,
            population: all.map((row) => ({
              id: row.unit_id,
              time: row.time || "",
              user_id: row.user_id || "",
            })),
            question: `Within “${category.name}”, what distinct patterns are there and what causes them?`,
            label: `${category.name} · ${reportName}`,
            source: reportName,
            // The new report reads these rows in the days this one read them.
            sourceWindow: report.runWindow,
            // In the hub the new report says it came from this category,
            // with the way back to it.
            ...(inHub && { back: categoryReportBack(here, category.name) }),
          },
          handoff,
        ),
      );
      return all.length;
    });

  const openGrid = () =>
    collecting.run(async (signal) => {
      const all = await collectRunUnits(run.id, params, signal);
      const href = unitsGridLink(report.projectId, unit, all);
      if (href) navigate(href);
      return all.length;
    });

  const openItem = (row) => {
    const link = unitLink(report.projectId, unit, row, {
      window: report.runWindow,
    });
    if (link) navigate(link.href);
    else report.openExample(row.unit_id);
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: oneColumn ? "column" : "row",
        minHeight: "100%",
      }}
    >
      <Box
        sx={{
          px: 1.5,
          pt: 1.5,
          ...(!oneColumn && {
            width: TREE_WIDTH,
            flexShrink: 0,
            borderRight: "1px solid",
            borderColor: "divider",
            pb: 3,
          }),
        }}
      >
        <Stack
          direction="row"
          justifyContent="space-between"
          sx={{ mb: oneColumn ? 0 : 1.5 }}
        >
          <Button
            size="small"
            color="inherit"
            onClick={onBack}
            startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
            sx={{ color: "text.secondary" }}
          >
            Back to report
          </Button>
          {/* In one column the tree would push the category itself off the
              screen, so it opens on demand. */}
          {oneColumn && (
            <Button
              size="small"
              color="inherit"
              aria-expanded={treeOpen}
              onClick={() => setTreeOpen(!treeOpen)}
              endIcon={
                <Iconify
                  icon={
                    treeOpen
                      ? "solar:alt-arrow-up-linear"
                      : "solar:alt-arrow-down-linear"
                  }
                  width={14}
                />
              }
            >
              All categories
            </Button>
          )}
        </Stack>
        {(!oneColumn || treeOpen) && (
          <Box
            sx={
              oneColumn
                ? { mt: 1, pb: 1.5, borderBottom: 1, borderColor: "divider" }
                : { position: "sticky", top: 12 }
            }
          >
            <CategoryTree key={categoryId} categoryId={categoryId} />
          </Box>
        )}
      </Box>

      <Box sx={{ flex: 1, minWidth: 0, px: oneColumn ? 2 : 3, pt: 2, pb: 4 }}>
        <Typography
          variant="caption"
          color="text.secondary"
          component="div"
          noWrap
          sx={{ mb: 0.5 }}
        >
          {reportName}
          {parent ? ` / ${parent.name}` : ""}
        </Typography>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          useFlexGap
          flexWrap={oneColumn ? "wrap" : undefined}
          rowGap={1}
        >
          <Swatch color={color} size={12} />
          <Typography
            variant="m2"
            component="h2"
            fontWeight={600}
            // In one column the share goes under the name, never beside it.
            sx={{ minWidth: oneColumn ? "calc(100% - 32px)" : 0, flex: 1 }}
          >
            {category.name}{" "}
            <Box
              component="span"
              sx={{
                color: "text.secondary",
                fontWeight: 400,
                whiteSpace: "nowrap",
              }}
            >
              ({formatCount(stats.count)} {unitWord(unit, stats.count)})
            </Box>
          </Typography>
          <Tooltip
            arrow
            title={
              stats.share_ci
                ? `95% CI ${formatPercent(stats.share_ci[0])}–${formatPercent(stats.share_ci[1])}`
                : ""
            }
          >
            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              sx={{ flexShrink: 0 }}
            >
              <Box
                sx={{
                  width: 96,
                  height: 8,
                  borderRadius: 4,
                  bgcolor: "action.hover",
                  overflow: "hidden",
                }}
              >
                <Box
                  sx={{
                    width: `${(stats.share || 0) * 100}%`,
                    height: "100%",
                    bgcolor: color,
                    borderRadius: 4,
                  }}
                />
              </Box>
              <Typography
                variant="body2"
                sx={{ fontVariantNumeric: "tabular-nums", fontWeight: 600 }}
              >
                {formatPercent(stats.share)}
              </Typography>
            </Stack>
          </Tooltip>
        </Stack>
        {category.description && (
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ mt: 0.75, typography: "s1_2", maxWidth: 820 }}
          >
            {category.description}
          </Typography>
        )}

        <Box
          sx={{
            mt: 2,
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              sm: "repeat(3, minmax(0, 1fr))",
              md: "repeat(4, minmax(0, 1fr))",
              lg: "repeat(6, minmax(0, 1fr))",
            },
            gap: 1,
          }}
        >
          {kpis(stats, totals, unit, lens).map((kpi) => (
            <Kpi
              key={kpi.key}
              label={kpi.label}
              value={kpi.value}
              compare={kpi.compare}
              tone={kpi.tone}
            />
          ))}
        </Box>

        {(notes.length > 0 || stats.daily) && (
          <Stack
            direction={oneColumn ? "column" : "row"}
            spacing={oneColumn ? 2 : 3}
            alignItems="flex-start"
            sx={{ mt: 2 }}
          >
            <Box sx={{ flex: 1, minWidth: 0 }}>
              {notes.length > 0 ? (
                <>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    component="div"
                    sx={{ mb: 0.5 }}
                  >
                    Compared with the rest of the report
                  </Typography>
                  <NotableSentences notes={notes} />
                </>
              ) : (
                <Typography
                  variant="body2"
                  color="text.secondary"
                  sx={{ typography: "m3" }}
                >
                  Nothing here differs clearly from the rest of the report once
                  every comparison is accounted for.
                </Typography>
              )}
            </Box>
            <DailyBars
              daily={stats.daily}
              reportDaily={totals.daily}
              color={color}
            />
          </Stack>
        )}

        {category.insight?.root_cause && (
          <Box sx={{ mt: 2 }}>
            <RootCause insight={category.insight} />
          </Box>
        )}

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          useFlexGap
          flexWrap={oneColumn ? "wrap" : undefined}
          sx={{ mt: 3, mb: 1.25 }}
        >
          <ToggleButtonGroup
            exclusive
            size="small"
            value={view}
            onChange={(_, value) => value && setView(value)}
            aria-label="Show"
          >
            <ToggleButton value="summaries">Summaries</ToggleButton>
            <ToggleButton value="items">{humanizeKey(plural)}</ToggleButton>
          </ToggleButtonGroup>
          <Typography
            variant="caption"
            color="text.secondary"
            // Its own line in one column, above the list it is about.
            sx={oneColumn ? { flexBasis: "100%", order: 1 } : { flex: 1 }}
          >
            {view === "summaries" &&
              report.readOnce &&
              "Each is one AI reading, not checked again. "}
            {view === "summaries"
              ? "Click a row to read it with its evidence"
              : "Click a row to open it in Observe"}
          </Typography>
          <Tooltip
            arrow
            describeChild
            title={
              askDenied
                ? "Instant eval is an Enterprise feature."
                : `Opens Instant eval on ${plural} with this as a yes/no question, to measure it across all your traffic and keep tracking it.`
            }
          >
            <Button
              size="small"
              variant="outlined"
              startIcon={
                <Iconify icon="solar:magic-stick-3-linear" width={14} />
              }
              endIcon={askDenied ? <EnterpriseMark compact /> : undefined}
              onClick={measure}
            >
              Measure with Jev
            </Button>
          </Tooltip>
          <CategoryTracking
            projectId={report.projectId}
            configId={reportId}
            reportLens={reportLens || lens}
          >
            {(tracking) => (
              <MoreMenu
                disabled={!stats.count || collecting.state.status === "busy"}
                busy={collecting.state.status === "busy"}
                onPatterns={findPatterns}
                onGrid={openGrid}
                canGrid={unit !== "users"}
                track={
                  tracking && {
                    projectId: report.projectId,
                    reportId,
                    run,
                    category,
                    tracking,
                  }
                }
              />
            )}
          </CategoryTracking>
        </Stack>
        {collecting.state.status === "error" && (
          <Alert severity="error" onClose={collecting.reset} sx={{ mb: 1.25 }}>
            {collecting.state.error}
          </Alert>
        )}

        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            overflow: "hidden",
          }}
        >
          {units.isLoading ? (
            <Stack spacing={1} sx={{ p: 1.5 }}>
              {[0, 1, 2, 3, 4].map((i) => (
                <Skeleton key={i} variant="rounded" height={40} />
              ))}
            </Stack>
          ) : units.isError ? (
            <Box sx={{ p: 1.5 }}>
              <ErrorState
                message={`The ${plural} could not be loaded.`}
                onRetry={() => units.refetch()}
              />
            </Box>
          ) : !rows.length ? (
            <Typography variant="body2" color="text.secondary" sx={{ p: 2 }}>
              No {plural} in this category.
            </Typography>
          ) : (
            <Box
              sx={{
                opacity: units.isPlaceholderData ? 0.6 : 1,
                overflowX: "auto",
              }}
            >
              {view === "summaries" ? (
                <SummariesTable
                  units={rows}
                  onOpen={report.openExample}
                  oneColumn={oneColumn}
                />
              ) : (
                <ItemsTable
                  units={rows}
                  unit={unit}
                  onOpen={openItem}
                  oneColumn={itemsInWords}
                />
              )}
              <Pager
                offset={offset}
                count={rows.length}
                total={total}
                onOffset={setOffset}
              />
            </Box>
          )}
        </Box>
      </Box>
    </Box>
  );
}

CategoryExplorer.propTypes = {
  categoryId: PropTypes.string.isRequired,
  // The report (its config id), whose categories can be tracked as topics.
  reportId: PropTypes.string,
  reportName: PropTypes.string,
  run: PropTypes.object.isRequired,
  lens: PropTypes.string,
  // The report's lens: the Topics lens a tracked category goes to.
  reportLens: PropTypes.string,
  onBack: PropTypes.func.isRequired,
};
