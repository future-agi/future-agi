import { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { cellBad, cellWords, compareRowsOf } from "./compareUtils";
import { SVG_TYPE, coloursOf, onEnter, useWidth } from "./sequenceLayout";
import CompareLanes from "./CompareLanes";
import CompareStep from "./CompareStep";
import { Toggle } from "./SequenceParts";

const GUT = 170;
const PAD = 64;
// Room right of the last lane for its head, so the head is never cut.
const RPAD = 84;
const ROW = 44;
const TWO = 62;
const TOP = 76;

/*
  Two trials side by side as the trial-routes endpoint lines them up: one row per caller turn, hand-off or tool call
  either made, each trial's end and own arrow (A in ink, B in the accent, a problem red), rows the server says went
  differently shaded and rows it can't tell apart greyed.
*/
export default function CompareSequence({
  routes,
  callerName = null,
  onStop,
  onPick,
}) {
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
  const { lanes, rows: all } = useMemo(
    () => compareRowsOf(routes, callerName),
    [routes, callerName],
  );
  const rows = onlyDiff ? all.filter((r) => r.same !== true) : all;
  const hidden = onlyDiff ? all.length - rows.length : 0;

  const gap = Math.max(
    110,
    Math.min(
      230,
      (Math.max(240, width - GUT) - PAD - RPAD) / Math.max(1, lanes.length - 1),
    ),
  );
  const X = Object.fromEntries(
    lanes.map((l, i) => [l.id, GUT + PAD + i * gap]),
  );
  const svgW = Math.max(width, GUT + PAD + RPAD + gap * (lanes.length - 1));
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
          <CompareLanes lanes={lanes} X={X} headW={headW} height={H} c={c} />
          {placed.map((r) => {
            const y = r.top + r.h / 2;
            const drawn = { r, X, svgW, gut: GUT, c };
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
                {r.differs === "input" && (
                  <text x={14} y={y + 20} fontSize={SVG_TYPE.sm} fill={c.warn}>
                    {C.differentInput}
                  </text>
                )}
                {r.a.count > 0 && (
                  <CompareStep
                    {...drawn}
                    cell={r.a}
                    y={r.two ? y - 10 : y}
                    base={c.fg}
                    mk="cq-fg"
                  />
                )}
                {r.b.count > 0 && (r.two || r.a.count === 0) && (
                  <CompareStep
                    {...drawn}
                    cell={r.b}
                    y={r.two ? y + 12 : y}
                    base={c.accent}
                    mk="cq-acc"
                  />
                )}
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
  // The scenario persona's name, for the caller's lane.
  callerName: PropTypes.string,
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
