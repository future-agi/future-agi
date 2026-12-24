import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  IconButton,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { REPLAY_ACTION, useWhyAction } from "./whyActions";
import { formatValue, niceTicks } from "./whyApi";

// Whether the number followed the change's rollout: one dot per day the
// change ran, its share of that day across and the number that day up, with
// the line fitted through them. The line is solid over the shares seen and
// dashed out to 0% and 100%, and its two ends are named as the design names
// them ("Others 91%", "All on v2.4 55%"). Beside its start, a bracket from
// Before marks the part the waterfall leaves not explained. What the x axis
// reads, each day's mean hourly rollout, is in the ⓘ and the chart's label:
// the end labels take the words a caption would, within the card's cap. A
// replay of the change, once one is available, sits on the title row.

const PLOT = 180;
const GUTTER = 48;
const X_TICKS = [0, 0.5, 1];

function lineColor(theme, worse) {
  if (worse === true) return theme.palette.status.danger.solid;
  if (worse === false) return theme.palette.status.success.solid;
  return theme.palette.text.primary;
}

/**
 * The y scale: `{ ticks, at }`, `at(value)` in percent from the bottom,
 * which is the lowest tick. It holds the fitted line's ends at 0% and 100%
 * too, so the line is never cut off, even where the fit runs past what the
 * metric can be.
 */
function scaleOf(model) {
  const { points, a, b, bracket } = model;
  const ends = bracket ? [bracket.from, bracket.to] : [];
  const values = [...points.map((p) => p.y), a, a + b, ...ends];
  const span = Math.max(...values) - Math.min(...values) || 1;
  let lo = Math.min(...values) - span * 0.08;
  let hi = Math.max(...values) + span * 0.08;
  const ticks = niceTicks(lo, hi);
  lo = Math.min(lo, ticks[0]);
  hi = Math.max(hi, ticks[2]);
  return { ticks, at: (value) => ((value - lo) / (hi - lo)) * 100 };
}

// The most decimals a tick is written with.
const TICK_MAX_DIGITS = 12;

/**
 * The y ticks' labels: as many decimals as the step between them needs,
 * more while two would still read alike, so a narrow range does not read
 * "80%" three times. A unit written as a word ("ms") is written once, on
 * the top tick.
 */
function tickLabels(ticks, unit) {
  const step = Math.abs(ticks[1] - ticks[0]) || 1;
  let digits = 0;
  while (
    digits < TICK_MAX_DIGITS &&
    Math.abs(Number(step.toFixed(digits)) - step) > step * 1e-9
  ) {
    digits += 1;
  }
  const write = () =>
    ticks.map((tick, i) => {
      if (unit !== "ms") return formatValue(tick, unit, digits);
      const text = formatValue(tick, "", digits);
      return i === ticks.length - 1 ? `${text} ms` : text;
    });
  let labels = write();
  while (digits < TICK_MAX_DIGITS && new Set(labels).size < labels.length) {
    digits += 1;
    labels = write();
  }
  return labels;
}

// What the metric cannot be, inside the scale: below 0 for any metric, and
// above 100 for a percentage. `[{ key, from, to }]`.
function outsideBands(lo, hi, unit) {
  const bands = [{ key: "below", from: lo, to: Math.min(0, hi) }];
  if (unit === "%") {
    bands.push({ key: "above", from: Math.max(100, lo), to: hi });
  }
  return bands.filter((band) => band.to > band.from);
}

const shareText = (x) => `${Math.round(x * 100)}%`;

// What the x axis reads: each day's mean hourly rollout, not its share of
// the day's requests, which the snapshot does not hold.
const DOSE_AXIS = "Mean hourly rollout";

export default function DoseChart({ model, worse = null, eventId = null }) {
  const theme = useTheme();
  const Replay = useWhyAction(REPLAY_ACTION);
  const { title, slopeText, points, a, b, minX, maxX, bracket, unit } = model;
  const { ends } = model;
  const { ticks, at } = scaleOf(model);
  const labels = tickLabels(ticks, unit);
  const color = lineColor(theme, worse);
  let endColor = "text.primary";
  if (worse === true) endColor = "status.danger.fg";
  else if (worse === false) endColor = "status.success.fg";
  // In the plot's own box, 0–100 both ways, y down.
  const px = (x) => x * 100;
  const py = (value) => 100 - at(value);
  const fit = (x) => a + b * x;
  const segment = (from, to) => ({
    x1: px(from),
    x2: px(to),
    y1: py(fit(from)),
    y2: py(fit(to)),
  });
  // The fitted line's way, not a claim that every day follows it.
  // Drawn from the same-days check, the line runs between its two levels.
  let tip =
    "Each dot is a day: across, its mean hourly rollout; up, the number. " +
    (model.fromCheck
      ? "The line runs from the runs without the change to the runs with " +
        "it, on the same days"
      : "The line is the straight fit through the dots");
  if (model.sign === 0) tip += ", and it is flat.";
  else tip += `: it ${model.sign < 0 ? "falls" : "rises"} as rollout grows.`;
  // Screen readers hear which part of the line is measured and which runs
  // past the days seen.
  const extrapolated = [
    minX > 0 && `0% to ${shareText(minX)}`,
    maxX < 1 && `${shareText(maxX)} to 100%`,
  ].filter(Boolean);
  const observed =
    `${points.length} days observed, ${shareText(minX)} to ` +
    `${shareText(maxX)} rollout` +
    (extrapolated.length ? `; ${extrapolated.join(" and ")} extrapolated` : "");
  const label = [
    `${title}: ${slopeText}, ${DOSE_AXIS.toLowerCase()}`,
    observed,
    bracket && `Not explained ${bracket.text}`,
  ]
    .filter(Boolean)
    .join(" · ");
  // The scale's bottom is its lowest tick; its top, read back from it.
  const top = ticks[0] + ((ticks[2] - ticks[0]) * 100) / at(ticks[2]);
  const outside = outsideBands(ticks[0], top, unit);
  const bracketLow = bracket ? Math.min(bracket.from, bracket.to) : 0;
  const bracketHigh = bracket ? Math.max(bracket.from, bracket.to) : 0;
  // The start's name sits above the line's start, and above the bracket.
  const startLevel = bracket ? Math.max(a, bracketHigh) : a;
  return (
    <Box
      data-testid="why-dose"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1}
        sx={{ px: 1.5, pt: 1 }}
      >
        <Typography variant="m3" component="h4" sx={{ fontWeight: 600 }}>
          {title}
        </Typography>
        <Tooltip title={tip} describeChild arrow>
          <IconButton
            size="small"
            aria-label="How to read this chart"
            sx={{ p: 0.25, color: "text.disabled" }}
          >
            <Iconify icon="solar:info-circle-linear" width={13} />
          </IconButton>
        </Tooltip>
        {Replay && (
          <>
            <Box sx={{ flex: 1 }} />
            <Replay eventId={eventId} />
          </>
        )}
      </Stack>
      <Box role="img" aria-label={label} sx={{ px: 1.5, pt: 2, pb: 1 }}>
        <Stack direction="row">
          <Box sx={{ width: GUTTER, height: PLOT, position: "relative" }}>
            {ticks.map((tick, i) => (
              <Typography
                key={tick}
                variant="s3"
                data-testid="why-dose-y-tick"
                sx={{
                  position: "absolute",
                  right: 8,
                  bottom: `${at(tick)}%`,
                  transform: "translateY(50%)",
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                  whiteSpace: "nowrap",
                }}
              >
                {labels[i]}
              </Typography>
            ))}
          </Box>
          <Box
            data-testid="why-dose-plot"
            sx={{ flex: 1, height: PLOT, position: "relative", minWidth: 0 }}
          >
            {ticks.map((tick) => (
              <Box
                key={tick}
                aria-hidden
                sx={{
                  position: "absolute",
                  left: 0,
                  right: 0,
                  bottom: `${at(tick)}%`,
                  borderTop: "1px dashed",
                  borderColor: "divider",
                }}
              />
            ))}
            <svg
              width="100%"
              height="100%"
              viewBox="0 0 100 100"
              preserveAspectRatio="none"
              aria-hidden
              style={{ position: "absolute", inset: 0, overflow: "hidden" }}
            >
              {/* Values the metric cannot take, shaded: where the line
                  runs into them, the fit has left what it can predict. */}
              {outside.map((band) => (
                <rect
                  key={band.key}
                  data-testid="why-dose-outside"
                  data-side={band.key}
                  x={0}
                  width={100}
                  y={py(band.to)}
                  height={py(band.from) - py(band.to)}
                  fill={theme.palette.action.hover}
                />
              ))}
              {minX > 0 && (
                <line
                  {...segment(0, minX)}
                  data-testid="why-dose-fit-out"
                  stroke={color}
                  strokeWidth={2}
                  strokeDasharray="4 4"
                  vectorEffect="non-scaling-stroke"
                />
              )}
              {maxX < 1 && (
                <line
                  {...segment(maxX, 1)}
                  data-testid="why-dose-fit-out"
                  stroke={color}
                  strokeWidth={2}
                  strokeDasharray="4 4"
                  vectorEffect="non-scaling-stroke"
                />
              )}
              <line
                {...segment(minX, maxX)}
                data-testid="why-dose-fit"
                stroke={color}
                strokeWidth={2.5}
                strokeLinecap="round"
                vectorEffect="non-scaling-stroke"
              />
            </svg>
            {points.map((point) => (
              <Box
                key={point.t}
                data-testid="why-dose-dot"
                data-share={point.x}
                data-value={point.y}
                sx={{
                  position: "absolute",
                  left: `${px(point.x)}%`,
                  bottom: `${at(point.y)}%`,
                  width: 4,
                  height: 4,
                  borderRadius: "50%",
                  transform: "translate(-50%, 50%)",
                  bgcolor: "text.tertiary",
                }}
              />
            ))}
            {ends && (
              <>
                {/* The line's ends named as the design does: the other
                    versions at 0%, everything on the change at 100%. */}
                <Typography
                  variant="s3"
                  data-testid="why-dose-end-start"
                  sx={{
                    position: "absolute",
                    left: bracket ? 36 : 10,
                    bottom: `calc(${at(startLevel)}% + 6px)`,
                    color: "text.secondary",
                    fontWeight: 500,
                    fontVariantNumeric: "tabular-nums",
                    whiteSpace: "nowrap",
                  }}
                >
                  {ends.start}
                </Typography>
                <Typography
                  variant="s3"
                  data-testid="why-dose-end-end"
                  sx={{
                    position: "absolute",
                    right: 0,
                    bottom: `calc(${at(a + b)}% + 6px)`,
                    color: endColor,
                    fontWeight: 600,
                    fontVariantNumeric: "tabular-nums",
                    whiteSpace: "nowrap",
                  }}
                >
                  {ends.end}
                </Typography>
              </>
            )}
            {bracket && (
              <>
                <Box
                  aria-hidden
                  data-testid="why-dose-bracket"
                  sx={{
                    position: "absolute",
                    left: 8,
                    width: 4,
                    bottom: `${at(bracketLow)}%`,
                    height: `${at(bracketHigh) - at(bracketLow)}%`,
                    // A pixel, not the `sx` 1 that means the whole plot.
                    minHeight: "1px",
                    boxSizing: "border-box",
                    border: "1px solid",
                    borderRight: "none",
                    borderColor: "text.secondary",
                  }}
                />
                {/* The number alone, as the design draws it; its name is in
                    the tooltip and the chart's own label. */}
                <Tooltip title={`Not explained ${bracket.text}`} arrow>
                  <Typography
                    variant="s3"
                    data-testid="why-dose-bracket-label"
                    sx={{
                      position: "absolute",
                      left: 16,
                      bottom: `${at((bracketLow + bracketHigh) / 2)}%`,
                      transform: "translateY(50%)",
                      color: "text.secondary",
                      fontVariantNumeric: "tabular-nums",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {bracket.text}
                  </Typography>
                </Tooltip>
              </>
            )}
          </Box>
        </Stack>
        <Box sx={{ ml: `${GUTTER}px`, height: 20, position: "relative" }}>
          {X_TICKS.map((x) => (
            <Typography
              key={x}
              variant="s3"
              data-testid="why-dose-x-tick"
              sx={{
                position: "absolute",
                top: 4,
                left: `${px(x)}%`,
                transform: `translateX(-${px(x)}%)`,
                color: "text.tertiary",
              }}
            >
              {shareText(x)}
            </Typography>
          ))}
        </Box>
        <Stack
          direction="row"
          alignItems="baseline"
          justifyContent="flex-end"
          flexWrap="wrap"
          gap={1}
          sx={{ ml: `${GUTTER}px`, mt: 0.5 }}
        >
          <Typography
            variant="s1"
            data-testid="why-dose-answer"
            sx={{ color: "text.secondary", fontVariantNumeric: "tabular-nums" }}
          >
            {slopeText}
          </Typography>
        </Stack>
      </Box>
    </Box>
  );
}

DoseChart.propTypes = {
  /** doseModel(result, eventId, waterfallModel, request). */
  model: PropTypes.shape({
    title: PropTypes.string.isRequired,
    slopeText: PropTypes.string.isRequired,
    sign: PropTypes.number.isRequired,
    points: PropTypes.arrayOf(
      PropTypes.shape({
        t: PropTypes.number.isRequired,
        x: PropTypes.number.isRequired,
        y: PropTypes.number.isRequired,
      }),
    ).isRequired,
    a: PropTypes.number.isRequired,
    b: PropTypes.number.isRequired,
    minX: PropTypes.number.isRequired,
    maxX: PropTypes.number.isRequired,
    bracket: PropTypes.shape({
      from: PropTypes.number.isRequired,
      to: PropTypes.number.isRequired,
      text: PropTypes.string.isRequired,
    }),
    unit: PropTypes.string,
    /** true when the line runs between the same-days check's levels. */
    fromCheck: PropTypes.bool,
    /** The line's two ends, named: `{ start, end }`. */
    ends: PropTypes.shape({
      start: PropTypes.string.isRequired,
      end: PropTypes.string.isRequired,
    }),
  }).isRequired,
  /** true for a line for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** The change, for the replay action. */
  eventId: PropTypes.string,
};
