import React from "react";
import PropTypes from "prop-types";
import { Stack, Typography, useTheme } from "@mui/material";

// The proof for a tool change: the tool's own number per hour (the slowest
// 1 in 20 calls, or the share that failed), stepping up where it changed,
// and, when the run ruled the change out on it, the sessions without the
// leading change beside it as they were observed, with the level they held
// at after the step. Both lines are greyed, as a change that is not the
// cause is. With fewer than two hours to draw, the measured change and the
// level that held are words alone.

const H = 36;
const PAD = 4;
const HOUR_MS = 60 * 60 * 1000;

/**
 * A small line over `points` ({ x, y }, oldest first, two hours or more),
 * the change's hour dashed. Hours more than an hour apart are not joined, so
 * hours left out read as a gap, and an hour with no neighbour is a dot. The
 * height spans at least `range`, so a small shift is drawn small.
 */
function Sparkline({
  points,
  at,
  width,
  label,
  range = null,
  joinGaps = false,
}) {
  const theme = useTheme();
  const first = points[0].x;
  const last = points[points.length - 1].x;
  const values = points.map((p) => p.y);
  let lo = Math.min(...values);
  let hi = Math.max(...values);
  // A line with one value takes a span of 2, so it sits mid-height.
  const spread = Math.max(range ?? 0, hi - lo) || 2;
  lo -= (spread - (hi - lo)) / 2;
  hi = lo + spread;
  const x = (t) => PAD + ((t - first) / (last - first)) * (width - 2 * PAD);
  const y = (v) => PAD + (1 - (v - lo) / (hi - lo)) * (H - 2 * PAD);
  // Whether point `i` joins the one before it: no more than an hour apart.
  // With `joinGaps`, every point joins the one before it.
  const joined = (i) =>
    i > 0 && (joinGaps || points[i].x - points[i - 1].x <= HOUR_MS);
  const path = points
    .map(
      (p, i) =>
        `${joined(i) ? "L" : "M"}${x(p.x).toFixed(1)},${y(p.y).toFixed(1)}`,
    )
    .join("");
  const dots = points.filter(
    (p, i) => !joined(i) && !(i + 1 < points.length && joined(i + 1)),
  );
  const inside = at !== null && at >= first && at <= last;
  const ink = theme.palette.text.secondary;
  return (
    <svg
      width={width}
      height={H}
      viewBox={`0 0 ${width} ${H}`}
      role="img"
      aria-label={label}
    >
      {inside && (
        <line
          data-testid="why-tool-step"
          x1={x(at)}
          x2={x(at)}
          y1={0}
          y2={H}
          stroke={theme.palette.text.disabled}
          strokeDasharray="2 2"
        />
      )}
      <path
        d={path}
        fill="none"
        stroke={ink}
        strokeWidth={1.5}
        strokeLinejoin="round"
        strokeLinecap="round"
      />
      {dots.map((p) => (
        <circle key={p.x} cx={x(p.x)} cy={y(p.y)} r={2} fill={ink} />
      ))}
    </svg>
  );
}

Sparkline.propTypes = {
  points: PropTypes.arrayOf(
    PropTypes.shape({ x: PropTypes.number, y: PropTypes.number }),
  ).isRequired,
  at: PropTypes.number,
  width: PropTypes.number.isRequired,
  label: PropTypes.string.isRequired,
  /** The least span of values the height covers. */
  range: PropTypes.number,
  /** Join points however far apart, into one line. */
  joinGaps: PropTypes.bool,
};

export default function ToolSpeedProof({ proof, width = 180 }) {
  if (!proof) return null;
  const { points, at, held } = proof;
  const heldPoints = held?.points ?? [];
  return (
    <Stack
      direction="row"
      flexWrap="wrap"
      alignItems="flex-start"
      sx={{ columnGap: 2, rowGap: 1 }}
      data-testid="why-tool-proof"
    >
      <Stack gap={0.5} sx={{ width }} data-testid="why-tool-speed">
        <Typography variant="s3" sx={{ color: "text.tertiary" }}>
          {proof.title}
        </Typography>
        {points.length > 1 && (
          <Sparkline
            points={points}
            at={at}
            width={width}
            label={
              proof.metric === "latency"
                ? "The tool's speed per hour"
                : "Percentage of tool calls that failed each hour"
            }
          />
        )}
        {proof.change && (
          <Typography
            variant="s3"
            sx={{ fontVariantNumeric: "tabular-nums" }}
            data-testid="why-tool-change"
          >
            {proof.change}
          </Typography>
        )}
      </Stack>
      {held && (
        <Stack gap={0.5} sx={{ width }} data-testid="why-tool-held">
          <Typography variant="s3" sx={{ color: "text.tertiary" }}>
            {held.caption ?? held.label}
          </Typography>
          {/* Only hours they were observed in, joined into the flat line
              the design draws: a group too small to be seen every hour
              would otherwise read as scattered dots. */}
          {heldPoints.length > 1 && (
            <Sparkline
              points={heldPoints}
              at={at}
              width={width}
              range={held.range}
              label={`${held.label}, holding`}
              joinGaps
            />
          )}
          <Typography variant="s3" sx={{ fontVariantNumeric: "tabular-nums" }}>
            {held.text}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}

ToolSpeedProof.propTypes = {
  /** toolProofOf(result, eventId), or null. */
  proof: PropTypes.shape({
    metric: PropTypes.string,
    title: PropTypes.string.isRequired,
    points: PropTypes.array.isRequired,
    at: PropTypes.number,
    change: PropTypes.string,
    held: PropTypes.shape({
      label: PropTypes.string.isRequired,
      /** The group and the measure: "Earlier versions, resolution rate". */
      caption: PropTypes.string,
      text: PropTypes.string.isRequired,
      points: PropTypes.array,
      range: PropTypes.number,
    }),
  }),
  /** Each picture's width. */
  width: PropTypes.number,
};
