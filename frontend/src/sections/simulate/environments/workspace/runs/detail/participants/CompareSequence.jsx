import { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { cellBad, cellWords, compareRowsOf } from "./compareUtils";
import {
  CH,
  SVG_TYPE,
  coloursOf,
  cut,
  onEnter,
  useWidth,
} from "./sequenceLayout";
import { Toggle } from "./SequenceParts";

const GUT = 170;
const PAD = 64;
const ROW = 44;
const TWO = 62;
const TOP = 76;

/*
  Two trials of one scenario side by side, as the trial-routes endpoint lines them up: one row per caller turn, hand-off
  or tool call either trial made, each trial's end in the gutter and its own arrow (trial A in ink, trial B in the
  accent), rows the server says went differently shaded and rows it can't tell apart greyed. Red keeps meaning a
  problem in either trial.
*/
export default function CompareSequence({ routes, onStop, onPick }) {
  const theme = useTheme();
  const ref = useRef(null);
  const width = useWidth(ref);
  const [onlyDiff, setOnlyDiff] = useState(false);
  const [a, b] = routes.comparison.trials;
  const c = {
    ...coloursOf(theme),
    // The brand purple in both themes: the dark theme's primary is near white, the ink trial A is drawn in.
    accent: theme.palette.purple[theme.palette.mode === "dark" ? 300 : 500],
    tint: alpha(theme.palette.warning.main, 0.08),
    unknown: alpha(theme.palette.text.disabled, 0.08),
  };
  const { lanes, rows: all } = useMemo(() => compareRowsOf(routes), [routes]);
  const rows = onlyDiff ? all.filter((r) => r.same !== true) : all;
  const hidden = onlyDiff ? all.length - rows.length : 0;

  const gap = Math.max(
    110,
    Math.min(
      230,
      (Math.max(240, width - GUT) - 2 * PAD) / Math.max(1, lanes.length - 1),
    ),
  );
  const X = Object.fromEntries(
    lanes.map((l, i) => [l.id, GUT + PAD + i * gap]),
  );
  const svgW = Math.max(width, GUT + 2 * PAD + gap * (lanes.length - 1));
  const headW = Math.min(150, gap - 8);
  // A row the trials did not take the same way draws each trial's own step, one above the other.
  let next = TOP;
  const placed = rows.map((r) => {
    const two = r.same !== true && r.a.count > 0 && r.b.count > 0;
    const out = { ...r, top: next, h: two ? TWO : ROW, two };
    next += out.h;
    return out;
  });
  const H = next + 8;

  const marker = (id, fill) => (
    <marker
      id={id}
      viewBox="0 0 8 8"
      refX="7"
      refY="4"
      markerWidth="7"
      markerHeight="7"
      orient="auto"
    >
      <path d="M0,0 L8,4 L0,8 z" fill={fill} />
    </marker>
  );

  // One trial's step at height y in its colour: an arrow for a message or hand-off (dashed for a reply), a loop on the
  // calling lane for a tool call. A problem draws red.
  const step = (r, cell, y, base, mk) => {
    const bad = cellBad(cell);
    const col = bad ? c.bad : base;
    const x1 = X[r.from];
    if (r.kind !== "tool_call") {
      const x2 = X[r.to];
      const dir = x2 > x1 ? 1 : -1;
      return (
        <line
          x1={x1}
          y1={y}
          x2={x2 - dir * 3}
          y2={y}
          stroke={col}
          strokeWidth="1.5"
          strokeDasharray={r.kind === "reply" ? "4 3" : undefined}
          markerEnd={`url(#${bad ? "cq-bad" : mk})`}
        />
      );
    }
    // The loop and name sit right of the lane, or left of it when the right edge is too close, never over a lane head.
    const right = svgW - x1 - 28;
    const left = right < r.tool.length * CH && x1 - GUT - 28 > right;
    const name = cut(
      r.tool,
      Math.floor(Math.max(left ? x1 - GUT - 28 : right, 80) / CH),
    );
    return (
      <g>
        <path
          d={
            left
              ? `M${x1},${y - 5} h-12 a5,5 0 0 0 0,10 h9`
              : `M${x1},${y - 5} h12 a5,5 0 0 1 0,10 h-9`
          }
          fill="none"
          stroke={col}
          strokeWidth="1.3"
        />
        <text
          x={left ? x1 - 22 : x1 + 22}
          y={y + 4}
          textAnchor={left ? "end" : "start"}
          fontSize={SVG_TYPE.sm}
          fill={col}
          fontFamily={SVG_TYPE.mono}
        >
          {name}
        </text>
      </g>
    );
  };

  return (
    <Stack ref={ref} data-testid="compare-sequence">
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        useFlexGap
        flexWrap="wrap"
        sx={{
          px: 1.5,
          py: 1,
          border: "1px solid",
          borderColor: "divider",
          borderBottom: 0,
          borderRadius: "6px 6px 0 0",
          bgcolor: "background.neutral",
        }}
      >
        <Box sx={{ flex: 1, minWidth: 240 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {C.comparing(a)}
            <Box
              component="span"
              sx={{ color: "text.tertiary", fontWeight: 400 }}
            >
              {C.with}
            </Box>
            <Box component="span" sx={{ color: c.accent }}>
              {C.other(b)}
            </Box>
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {C.legend(a, b, hidden)}
          </Typography>
        </Box>
        <Toggle on={onlyDiff} onClick={() => setOnlyDiff(!onlyDiff)}>
          {C.onlyDifferences}
        </Toggle>
        <Toggle on={false} onClick={onStop}>
          {C.stop}
        </Toggle>
      </Stack>
      <Box
        sx={{ overflowX: "auto", border: "1px solid", borderColor: "divider" }}
      >
        <svg
          width={svgW}
          height={H}
          viewBox={`0 0 ${svgW} ${H}`}
          style={{ display: "block", fontFamily: SVG_TYPE.family }}
          role="img"
          aria-label={C.aria(a, b)}
        >
          <defs>
            {marker("cq-fg", c.fg)}
            {marker("cq-acc", c.accent)}
            {marker("cq-bad", c.bad)}
          </defs>
          <text
            x={14}
            y={64}
            fontSize={SVG_TYPE.sm}
            fontWeight="600"
            fill={c.faint}
          >
            {C.trialLabel(a)}
          </text>
          <text
            x={90}
            y={64}
            fontSize={SVG_TYPE.sm}
            fontWeight="600"
            fill={c.accent}
          >
            {C.trialLabel(b)}
          </text>
          {lanes.map((l) => (
            <g key={l.id}>
              <line
                x1={X[l.id]}
                y1={52}
                x2={X[l.id]}
                y2={H - 4}
                stroke={c.line}
                strokeWidth="1.2"
              />
              <rect
                x={X[l.id] - headW / 2}
                y={10}
                width={headW}
                height={40}
                rx={6}
                fill={c.paper}
                stroke={c.line}
              />
              <text
                x={X[l.id]}
                y={34}
                textAnchor="middle"
                fontSize={SVG_TYPE.md}
                fontWeight="600"
                fill={c.fg}
              >
                {cut(l.name, Math.floor((headW - 12) / 6.6))}
              </text>
            </g>
          ))}
          {placed.map((r) => {
            const y = r.top + r.h / 2;
            const open = r.a.step !== null;
            const tint =
              r.same === false
                ? c.tint
                : r.same === null
                  ? c.unknown
                  : "transparent";
            return (
              <g
                key={r.column}
                data-testid="compare-row"
                data-same={String(r.same)}
                {...(open
                  ? {
                      role: "button",
                      tabIndex: 0,
                      "aria-label": C.openStep(a),
                      onClick: () => onPick(r.a.step),
                      onKeyDown: onEnter(() => onPick(r.a.step)),
                    }
                  : {})}
                style={{ cursor: open ? "pointer" : "default" }}
              >
                <rect x={0} y={r.top} width={svgW} height={r.h} fill={tint} />
                <text
                  x={14}
                  y={y + 4}
                  fontSize={SVG_TYPE.sm}
                  fill={cellBad(r.a) ? c.bad : c.muted}
                >
                  {cellWords(r.a)}
                </text>
                <text
                  x={90}
                  y={y + 4}
                  fontSize={SVG_TYPE.sm}
                  fill={cellBad(r.b) ? c.bad : c.accent}
                >
                  {cellWords(r.b)}
                </text>
                {r.a.count > 0 &&
                  step(r, r.a, r.two ? y - 10 : y, c.fg, "cq-fg")}
                {r.b.count > 0 &&
                  (r.two || r.a.count === 0) &&
                  step(r, r.b, r.two ? y + 12 : y, c.accent, "cq-acc")}
              </g>
            );
          })}
        </svg>
      </Box>
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          px: 1.5,
          py: 1,
          border: "1px solid",
          borderColor: "divider",
          borderTop: 0,
          borderRadius: "0 0 6px 6px",
        }}
      >
        {C.footer(a)}
      </Typography>
    </Stack>
  );
}

CompareSequence.propTypes = {
  // The trial-routes response for two trials put side by side (`compare`): its `comparison` decides each row.
  routes: PropTypes.shape({
    trials: PropTypes.array.isRequired,
    columns: PropTypes.array.isRequired,
    comparison: PropTypes.shape({
      trials: PropTypes.arrayOf(PropTypes.number).isRequired,
      rows: PropTypes.array.isRequired,
    }).isRequired,
  }).isRequired,
  onStop: PropTypes.func.isRequired,
  // A step key in the open trial's record → that step, with the comparison closed.
  onPick: PropTypes.func.isRequired,
};
