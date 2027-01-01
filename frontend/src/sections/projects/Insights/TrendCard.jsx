import Section from "src/components/section";
import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { OTHER_ID, REST_ID, buildAreaSeries } from "./insightsDistribution";
import { formatCount, formatPercent, formatWhen } from "./insightsFormat";
import { nearestIndex, tickLabels, trendGeometry } from "./insightsTrend";
import { StackedBar, Swatch } from "./parts";

const CHART_HEIGHT = 176;
const DAY_MS = 24 * 3600 * 1000;
const TOOLTIP_WIDTH = 260;

// Width of an element, kept current as it resizes.
function useWidth(ref) {
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const element = ref.current;
    if (!element) return undefined;
    const measure = () =>
      setWidth(element.getBoundingClientRect().width || 640);
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref]);
  return width;
}

function TrendTooltip({ row, series, afresh }) {
  const total = Object.values(row.counts).reduce((a, b) => a + b, 0) || 1;
  const items = [...series].reverse().filter((s) => row.counts?.[s.id] > 0);
  return (
    <Section
      variant="panel"
      sx={{
        bgcolor: "background.paper",
        p: 1.25,
        width: TOOLTIP_WIDTH,

        borderColor: "divider",

        boxShadow: (theme) => theme.customShadows?.dropdown,
        pointerEvents: "none",
      }}
    >
      <Typography variant="caption" fontWeight={600} component="div">
        {formatWhen(row.time)}
      </Typography>
      <Typography
        variant="caption"
        color="text.secondary"
        component="div"
        sx={{ mb: 0.75 }}
      >
        {formatCount(row.n)} in the report · click to open this run
      </Typography>
      {afresh && (
        <Typography
          variant="caption"
          color="text.secondary"
          component="div"
          sx={{ mb: 0.75 }}
        >
          Found its categories afresh: its shares don&apos;t compare with
          earlier runs.
        </Typography>
      )}
      <Stack spacing={0.5}>
        {items.map((s) => (
          <Stack key={s.id} direction="row" spacing={0.75} alignItems="center">
            <Swatch color={s.color} size={8} />
            <Typography variant="caption" noWrap sx={{ flex: 1, minWidth: 0 }}>
              {s.name}
            </Typography>
            <Typography
              variant="caption"
              sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
            >
              {formatPercent(row.counts[s.id] / total)}
              <Box
                component="span"
                sx={{
                  color: "text.secondary",
                  ml: 0.75,
                  display: "inline-block",
                  minWidth: 20,
                  textAlign: "right",
                }}
              >
                {formatCount(row.counts[s.id])}
              </Box>
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Section>
  );
}

TrendTooltip.propTypes = {
  row: PropTypes.object.isRequired,
  series: PropTypes.array.isRequired,
  afresh: PropTypes.bool,
};

/** The 100% stacked area, with a crosshair and tooltip on hover. */
function TrendChart({ rows, series, runId, onSelectRun }) {
  const theme = useTheme();
  const box = useRef(null);
  const width = useWidth(box);
  const [hover, setHover] = useState(-1);
  const geometry = useMemo(
    () =>
      width
        ? trendGeometry({ rows, series, width, height: CHART_HEIGHT })
        : null,
    [rows, series, width],
  );
  const current = rows.findIndex((row) => row.runId === runId);
  const span = rows.length > 1 ? rows[rows.length - 1].time - rows[0].time : 0;
  const tick = (value) =>
    span < 2 * DAY_MS
      ? new Date(value).toLocaleTimeString("en-US", {
          hour: "numeric",
          minute: "2-digit",
        })
      : new Date(value).toLocaleDateString("en-US", {
          month: "short",
          day: "numeric",
        });
  const ticks = geometry
    ? tickLabels({
        xs: geometry.xs,
        texts: rows.map((row) => tick(row.time)),
        current,
        left: 0,
        right: width,
      })
    : [];
  const pick = (event) => {
    if (!geometry) return -1;
    const rect = event.currentTarget.getBoundingClientRect();
    return nearestIndex(geometry.xs, event.clientX - rect.left);
  };
  const surface = theme.palette.background.paper;
  const axisText = {
    fill: theme.palette.text.secondary,
    fontSize: theme.typography.s2.fontSize,
    fontFamily: theme.typography.fontFamily,
  };
  const hoverX = geometry && hover >= 0 ? geometry.xs[hover] : null;
  const tipLeft =
    hoverX === null
      ? 0
      : hoverX + 12 + TOOLTIP_WIDTH > width
        ? Math.max(0, hoverX - 12 - TOOLTIP_WIDTH)
        : hoverX + 12;

  return (
    <Box
      ref={box}
      sx={{ position: "relative", height: CHART_HEIGHT }}
      role="img"
      aria-label={`Share of each category in ${rows.length} runs`}
    >
      {geometry && (
        <svg
          width={width}
          height={CHART_HEIGHT}
          style={{ display: "block", cursor: "pointer" }}
          onMouseMove={(event) => setHover(pick(event))}
          onMouseLeave={() => setHover(-1)}
          onClick={(event) => {
            const index = pick(event);
            if (index >= 0 && rows[index].runId !== runId)
              onSelectRun(rows[index].runId);
          }}
        >
          {[0, 0.5, 1].map((share) => (
            <g key={share}>
              <line
                x1={geometry.inner.left}
                x2={geometry.inner.right}
                y1={geometry.yOf(share)}
                y2={geometry.yOf(share)}
                stroke={theme.palette.divider}
                strokeWidth={1}
              />
              <text
                x={geometry.inner.left - 8}
                y={geometry.yOf(share)}
                textAnchor="end"
                dominantBaseline="middle"
                style={axisText}
              >
                {Math.round(share * 100)}%
              </text>
            </g>
          ))}
          {geometry.bands.map((band) => (
            <path
              key={band.id}
              d={band.d}
              fill={band.color}
              fillOpacity={0.92}
              stroke={surface}
              strokeWidth={1.5}
              strokeLinejoin="round"
            />
          ))}
          {geometry.breaks.map((item) => (
            <line
              key={`break-${rows[item.index].runId}`}
              data-break={rows[item.index].runId}
              x1={item.x}
              x2={item.x}
              y1={geometry.inner.top - 4}
              y2={geometry.inner.bottom}
              stroke={theme.palette.text.secondary}
              strokeWidth={1.25}
              strokeDasharray="4 3"
            />
          ))}
          {ticks.map(({ index, anchor }) => (
            <text
              key={rows[index].runId}
              x={geometry.xs[index]}
              y={CHART_HEIGHT - 6}
              textAnchor={anchor}
              style={{
                ...axisText,
                fontWeight: index === current ? 600 : 400,
                fill:
                  index === current
                    ? theme.palette.text.primary
                    : theme.palette.text.secondary,
              }}
            >
              {tick(rows[index].time)}
            </text>
          ))}
          {current >= 0 && (
            <line
              x1={geometry.xs[current]}
              x2={geometry.xs[current]}
              y1={geometry.inner.top - 4}
              y2={geometry.inner.bottom}
              stroke={theme.palette.text.primary}
              strokeWidth={2}
            />
          )}
          {hoverX !== null && hover !== current && (
            <line
              x1={hoverX}
              x2={hoverX}
              y1={geometry.inner.top}
              y2={geometry.inner.bottom}
              stroke={theme.palette.text.secondary}
              strokeWidth={1}
            />
          )}
        </svg>
      )}
      {hover >= 0 && (
        <Box
          sx={{
            position: "absolute",
            top: 0,
            left: tipLeft,
            zIndex: 2,
            pointerEvents: "none",
          }}
        >
          <TrendTooltip
            row={rows[hover]}
            series={series}
            afresh={hover > 0 && Boolean(rows[hover].fresh)}
          />
        </Box>
      )}
    </Box>
  );
}

TrendChart.propTypes = {
  rows: PropTypes.array.isRequired,
  series: PropTypes.array.isRequired,
  runId: PropTypes.string,
  onSelectRun: PropTypes.func.isRequired,
};

/**
 * The categories folded into the legend's "N more", each with its share of
 * the run, largest first; [] for any other item.
 */
function restMembers(item) {
  if (item?.id !== REST_ID || !Array.isArray(item.members)) return [];
  const total = item.share > 0 ? item.count / item.share : 0;
  return item.members
    .map((member) => ({
      ...member,
      color: member.color || item.color,
      share: total ? (member.count || 0) / total : undefined,
    }))
    .sort((a, b) => (b.count || 0) - (a.count || 0));
}

function RestItem({ item, open, onToggle }) {
  const members = restMembers(item);
  const tip = members
    .map((member) =>
      Number.isFinite(member.share)
        ? `${member.name} · ${formatPercent(member.share)}`
        : member.name,
    )
    .join("\n");
  return (
    <Stack component="li" direction="row" spacing={0.75} alignItems="center">
      <Swatch color={item.color} size={8} />
      <Tooltip
        title={<Box sx={{ whiteSpace: "pre-line" }}>{tip}</Box>}
        arrow
        describeChild
      >
        <Typography
          variant="caption"
          component="button"
          type="button"
          aria-expanded={open}
          onClick={onToggle}
          sx={{
            p: 0,
            border: 0,
            bgcolor: "transparent",
            font: "inherit",
            typography: "s1",
            color: "text.secondary",
            cursor: "pointer",
            "&:hover": { color: "text.primary" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        >
          {open ? "Show fewer" : item.name}
        </Typography>
      </Tooltip>
      {!open && item.share !== undefined && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
        >
          {formatPercent(item.share)}
        </Typography>
      )}
    </Stack>
  );
}

RestItem.propTypes = {
  item: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
};

function TrendLegend({ items, onCategory, expandRest = false }) {
  // The run's bar: its "N more" opens into the categories it holds, each
  // one clickable.
  const [restOpen, setRestOpen] = useState(false);
  const opens = (item) =>
    expandRest && item.id === REST_ID && restMembers(item).length > 0;
  const shown = restOpen
    ? items.flatMap((item) =>
        opens(item) ? [...restMembers(item), item] : [item],
      )
    : items;
  return (
    <Stack
      direction="row"
      useFlexGap
      flexWrap="wrap"
      columnGap={2}
      rowGap={0.5}
      component="ul"
      sx={{ m: 0, p: 0, listStyle: "none" }}
    >
      {shown.map((item) => {
        if (opens(item))
          return (
            <RestItem
              key={item.id}
              item={item}
              open={restOpen}
              onToggle={() => setRestOpen((value) => !value)}
            />
          );
        const clickable =
          onCategory && item.id !== OTHER_ID && !item.muted && !item.absent;
        return (
          <Stack
            key={item.id}
            component="li"
            direction="row"
            spacing={0.75}
            alignItems="center"
            sx={{ minWidth: 0, maxWidth: 300 }}
          >
            <Swatch color={item.color} size={8} />
            <Typography
              variant="caption"
              noWrap
              component={clickable ? "button" : "span"}
              type={clickable ? "button" : undefined}
              onClick={clickable ? () => onCategory(item.id) : undefined}
              sx={{
                minWidth: 0,
                p: 0,
                border: 0,
                bgcolor: "transparent",
                font: "inherit",
                typography: "s1",
                color: item.absent ? "text.disabled" : "text.primary",
                cursor: clickable ? "pointer" : "default",
                "&:hover": clickable
                  ? { textDecoration: "underline" }
                  : undefined,
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              {item.name}
            </Typography>
            {item.absent ? (
              <Typography
                variant="caption"
                color="text.disabled"
                sx={{ flexShrink: 0 }}
              >
                not in this run
              </Typography>
            ) : (
              item.share !== undefined && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
                >
                  {formatPercent(item.share)}
                </Typography>
              )
            )}
          </Stack>
        );
      })}
    </Stack>
  );
}

TrendLegend.propTypes = {
  items: PropTypes.array.isRequired,
  onCategory: PropTypes.func,
  // The one run's bar: "N more" names and opens the categories it holds.
  expandRest: PropTypes.bool,
};

function RunPager({ run, onSelectRun }) {
  const olderId = run?.previous_run_id ?? null;
  const newerId = run?.next_run_id ?? null;
  const hasCounts =
    run &&
    typeof run.run_number === "number" &&
    typeof run.run_count === "number";
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      aria-label="Runs of this report"
      component="nav"
    >
      <Button
        size="small"
        color="inherit"
        disabled={!olderId}
        onClick={() => olderId && onSelectRun(olderId)}
        startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
        sx={{ color: "text.secondary" }}
      >
        Older
      </Button>
      {hasCounts ? (
        <Typography
          variant="body2"
          sx={{ fontVariantNumeric: "tabular-nums", typography: "m3" }}
        >
          {formatWhen(run.finished_at || run.created_at)}
          <Box component="span" sx={{ color: "text.secondary" }}>
            {" "}
            · Run {formatCount(run.run_number)} of {formatCount(run.run_count)}
          </Box>
        </Typography>
      ) : (
        <Skeleton width={160} height={20} />
      )}
      <Button
        size="small"
        color="inherit"
        disabled={!newerId}
        onClick={() => newerId && onSelectRun(newerId)}
        endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
        sx={{ color: "text.secondary" }}
      >
        Newer
      </Button>
    </Stack>
  );
}

RunPager.propTypes = {
  run: PropTypes.shape({
    id: PropTypes.string,
    created_at: PropTypes.string,
    finished_at: PropTypes.string,
    previous_run_id: PropTypes.string,
    next_run_id: PropTypes.string,
    run_number: PropTypes.number,
    run_count: PropTypes.number,
  }),
  onSelectRun: PropTypes.func.isRequired,
};

/**
 * Share of each top-level category across the report's runs: a 100% stacked
 * area over run time, its legend, and the run pager. With one run, a single
 * stacked bar stands in for the chart.
 */
/**
 * Share of each top-level category across the report's runs: a 100% stacked
 * area over run time, its legend, and the run pager. With one run, a single
 * stacked bar stands in for the chart.
 */
export default function TrendCard({
  runs,
  run,
  runId,
  order,
  taxonomy,
  currentSegments,
  sharedTaxonomy,
  onSelectRun,
  onCategory,
  onRunNow,
}) {
  const theme = useTheme();
  const mode = theme.palette.mode;
  const { inHub } = useInsightsHub();
  // The report's colour order and saved categories decide which categories
  // the chart names, so each keeps its name and colour from the report. In
  // the hub the ones it doesn't name are a series of their own, as the bar's
  // "N more" is, so Other is only what matched no category.
  const { series, rows } = useMemo(
    () => buildAreaSeries(runs, { order, mode, taxonomy, foldRest: inHub }),
    [runs, order, mode, taxonomy, inHub],
  );
  const current = rows.find((row) => row.runId === runId);
  const chart = rows.length >= 2;
  const breaks = rows.filter((row, i) => i > 0 && row.fresh).length;
  const shown = run?.id === runId ? run : null;
  // The sentence covers the runs on the chart (newest window), while the
  // pager below covers every run. A completed run can show none when its
  // lens left every unit out.
  const completed = runs.filter((r) => r.status === "completed").length;
  const soFar =
    completed > 1
      ? "Only one run has categories so far."
      : runs.length > 1
        ? `Only one of the last ${formatCount(runs.length)} runs completed so far.`
        : "One run so far.";

  if (!chart && !currentSegments?.length) return null;

  return (
    <Box
      component="section"
      aria-label="Category share across runs"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        px: 2,
        pt: 2,
        pb: 1,
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="baseline"
        justifyContent="space-between"
        spacing={2}
        sx={{ mb: 1.25 }}
      >
        <Typography variant="m3" component="h2" fontWeight={500}>
          {chart ? "Category share across runs" : "Category share"}
        </Typography>
        {chart && (
          <Typography variant="caption" color="text.secondary" noWrap>
            {breaks
              ? `Categories were found afresh at ${breaks === 1 ? "the dashed line" : "each dashed line"}`
              : sharedTaxonomy
                ? "Every run uses the same categories, so shares compare"
                : "Some runs found their own categories"}
          </Typography>
        )}
      </Stack>

      {chart ? (
        <TrendChart
          rows={rows}
          series={series}
          runId={runId}
          onSelectRun={onSelectRun}
        />
      ) : (
        <Stack spacing={1}>
          <StackedBar
            segments={currentSegments}
            height={20}
            onSegmentClick={onCategory}
          />
          <Typography variant="caption" color="text.secondary">
            {soFar}{" "}
            {onRunNow ? (
              <Box
                component="button"
                type="button"
                onClick={onRunNow}
                sx={{
                  p: 0,
                  border: 0,
                  bgcolor: "transparent",
                  font: "inherit",
                  color: "text.link",
                  cursor: "pointer",
                  "&:hover": { textDecoration: "underline" },
                }}
              >
                Run it again
              </Box>
            ) : (
              "Run it again"
            )}{" "}
            to see how this moves.
          </Typography>
        </Stack>
      )}

      <Box sx={{ mt: 1.25 }}>
        <TrendLegend
          items={
            chart
              ? series
                  .map((s) => {
                    // A category of other runs only (categories found afresh)
                    // is not one this run sorted into: never "0%".
                    const absent =
                      Boolean(current) && !(s.id in current.counts);
                    return {
                      ...s,
                      absent,
                      share:
                        current && !absent
                          ? current.shares[s.id] || 0
                          : undefined,
                    };
                  })
                  // Largest first in the run on screen; the categories it
                  // doesn't name and Other after them, Other last, and other
                  // runs' categories at the end.
                  .sort(
                    (a, b) =>
                      Number(a.absent) - Number(b.absent) ||
                      Number(Boolean(a.muted)) - Number(Boolean(b.muted)) ||
                      Number(a.id === OTHER_ID) - Number(b.id === OTHER_ID) ||
                      (b.share || 0) - (a.share || 0),
                  )
              : currentSegments
          }
          onCategory={onCategory}
          expandRest={!chart}
        />
      </Box>

      {runs.length > 1 && (
        <Box
          sx={{
            mt: 1,
            pt: 0.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <RunPager run={shown} onSelectRun={onSelectRun} />
        </Box>
      )}
    </Box>
  );
}

TrendCard.propTypes = {
  runs: PropTypes.array.isRequired,
  run: PropTypes.shape({
    id: PropTypes.string,
    created_at: PropTypes.string,
    finished_at: PropTypes.string,
    previous_run_id: PropTypes.string,
    next_run_id: PropTypes.string,
    run_number: PropTypes.number,
    run_count: PropTypes.number,
  }),
  runId: PropTypes.string,
  order: PropTypes.array.isRequired,
  taxonomy: PropTypes.shape({ tops: PropTypes.array }),
  currentSegments: PropTypes.array,
  sharedTaxonomy: PropTypes.bool,
  onSelectRun: PropTypes.func.isRequired,
  onCategory: PropTypes.func,
  onRunNow: PropTypes.func,
};
