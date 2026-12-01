import { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { alpha, keyframes, useTheme } from "@mui/material/styles";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { compareRowsOf } from "./compareUtils";
import { SVG_TYPE, coloursOf, useWidth } from "./sequenceLayout";
import CompareLanes from "./CompareLanes";
import CompareLoading from "./CompareLoading";
import CompareRow from "./CompareRow";
import { Action, Toggle } from "./SequenceParts";
import { GUT, ROW } from "./compareLayout";

const PAD = 64;
// Room right of the last lane for its head, so the head is never cut.
const RPAD = 84;
const TWO = 62;
const TOP = 76;

const fadeIn = keyframes`
  from { opacity: 0; }
  to { opacity: 1; }
`;

// Each row's top and height for the rows on show; a row the trials took differently draws two steps.
const placeOf = (list) => {
  let next = TOP;
  const at = new Map();
  list.forEach((r) => {
    const two = r.same !== true && r.a.count > 0 && r.b.count > 0;
    const h = two ? TWO : ROW;
    at.set(r.column, { top: next, h, two });
    next += h;
  });
  return { at, H: next + 8 };
};

/*
  Two trials side by side as the trial-routes endpoint lines them up: one row per caller turn, hand-off or tool call
  either made, each trial's end and own arrow (A in ink, B in the accent, a problem red), rows the server says went
  differently shaded and rows it can't tell apart greyed.
*/
export default function CompareSequence({
  pair,
  routes = null,
  isError = false,
  onRetry,
  callerName = null,
  onStop,
  onPick,
}) {
  const theme = useTheme();
  const ref = useRef(null);
  const width = useWidth(ref);
  const [onlyDiff, setOnlyDiff] = useState(false);
  const [a, b] = pair;
  const dark = theme.palette.mode === "dark";
  const c = {
    ...coloursOf(theme),
    // The brand purple in both themes: the dark theme's primary is near white, the ink trial A is drawn in.
    accent: theme.palette.purple[dark ? 300 : 500],
    tint: alpha(theme.palette.warning.main, 0.08),
    // Stronger in dark, where 8% of a grey is lost on the paper.
    unknown: alpha(theme.palette.text.disabled, dark ? 0.2 : 0.08),
  };
  const { lanes, rows: all } = useMemo(
    () =>
      routes ? compareRowsOf(routes, callerName) : { lanes: [], rows: [] },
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
  // Rows keep their place in the full list and slide to where they show, so Only differences moves them.
  const full = placeOf(all);
  const shown = placeOf(rows);
  const nameOf = Object.fromEntries(lanes.map((l) => [l.id, l.name]));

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
          borderTop: "1px solid",
          borderColor: "divider",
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
        <Toggle
          on={onlyDiff}
          disabled={!routes}
          onClick={() => setOnlyDiff(!onlyDiff)}
        >
          {C.onlyDifferences}
        </Toggle>
        <Action onClick={onStop}>{C.stop}</Action>
      </Stack>
      {!routes && isError ? (
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ px: 1.5, py: 1.5 }}
        >
          <Typography sx={{ typography: "s3", color: "error.main" }}>
            {C.unreadable}
          </Typography>
          <Typography
            component="button"
            type="button"
            onClick={onRetry}
            sx={{
              typography: "s3",
              fontWeight: 500,
              color: "text.primary",
              p: 0,
              border: 0,
              bgcolor: "transparent",
              cursor: "pointer",
              textDecoration: "underline",
              textUnderlineOffset: "2px",
            }}
          >
            {C.retry}
          </Typography>
        </Stack>
      ) : null}
      {!routes && !isError ? <CompareLoading a={a} b={b} /> : null}
      {routes ? (
        <Box
          sx={{
            overflowX: "auto",
            animation: `${fadeIn} 200ms ease-out`,
            "& > svg": { transition: "height 200ms ease-out" },
            "& [data-testid=compare-row]": {
              transition: "transform 200ms ease-out",
              animation: `${fadeIn} 200ms ease-out`,
            },
            "& [role=button]": { outline: "none" },
            // The same hover tint as the call diagram's rows.
            "& [role=button]:hover .hit": { fill: c.hover },
            "& [role=button]:focus-visible .hit": {
              stroke: c.selLine,
              strokeWidth: 1.5,
            },
            "@media (prefers-reduced-motion: reduce)": {
              animation: "none",
              "& > svg, & [data-testid=compare-row]": {
                transition: "none",
                animation: "none",
              },
            },
          }}
        >
          {/* No viewBox: its height would jump while the CSS height eases, squeezing the drawing mid-slide. */}
          <svg
            width={svgW}
            style={{
              display: "block",
              height: shown.H,
              fontFamily: SVG_TYPE.family,
            }}
            role="group"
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
              fill={c.muted}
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
            <CompareLanes
              lanes={lanes}
              X={X}
              headW={headW}
              height={full.H}
              c={c}
            />
            {rows.map((one) => {
              const r = { ...one, ...full.at.get(one.column) };
              return (
                <CompareRow
                  key={r.column}
                  r={r}
                  dy={shown.at.get(one.column).top - r.top}
                  pair={pair}
                  what={
                    r.kind === "tool_call"
                      ? C.called(nameOf[r.from], r.tool)
                      : C.asked(nameOf[r.from], nameOf[r.to])
                  }
                  X={X}
                  svgW={svgW}
                  gut={GUT}
                  c={c}
                  onPick={onPick}
                />
              );
            })}
          </svg>
        </Box>
      ) : null}
      {routes ? (
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            px: 1.5,
            py: 1,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {C.footer(a)}
        </Typography>
      ) : null}
    </Stack>
  );
}

CompareSequence.propTypes = {
  // The open trial's number and the other's, as asked for.
  pair: PropTypes.arrayOf(PropTypes.number).isRequired,
  // The trial-routes response for two trials put side by side (`compare`): its `comparison` decides each row.
  // Null while it is read.
  routes: PropTypes.shape({
    trials: PropTypes.array.isRequired,
    columns: PropTypes.array.isRequired,
    comparison: PropTypes.shape({
      trials: PropTypes.arrayOf(PropTypes.number).isRequired,
      rows: PropTypes.array.isRequired,
    }).isRequired,
  }),
  isError: PropTypes.bool,
  onRetry: PropTypes.func,
  // The scenario persona's name, for the caller's lane.
  callerName: PropTypes.string,
  onStop: PropTypes.func.isRequired,
  // A step key in the open trial's record → that step, with the comparison closed.
  onPick: PropTypes.func.isRequired,
};
