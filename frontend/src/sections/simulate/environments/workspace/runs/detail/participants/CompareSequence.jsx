import { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { alignTrials } from "./alignTrials";
import {
  CH,
  SVG_TYPE,
  coloursOf,
  cut,
  onEnter,
  useWidth,
} from "./sequenceLayout";
import { Toggle } from "./SequenceParts";

const GUT = 150;
const PAD = 64;

/*
  Two trials of one scenario side by side: the same lanes, rows lined up by who asked whom. A row both trials share
  is drawn once; a row that went differently is shaded with both arrows, trial A in ink and trial B in the accent; a
  row only one trial has says so. Red keeps meaning a problem in either trial.
*/
export default function CompareSequence({ seqA, seqB, a, b, onStop, onPick }) {
  const theme = useTheme();
  const ref = useRef(null);
  const width = useWidth(ref);
  const [onlyDiff, setOnlyDiff] = useState(false);
  const c = {
    ...coloursOf(theme),
    // The brand purple in both themes: the dark theme's primary is near white, the ink trial A is drawn in.
    accent: theme.palette.purple[theme.palette.mode === "dark" ? 300 : 500],
    tint: alpha(theme.palette.warning.main, 0.08),
  };
  const all = useMemo(() => alignTrials(seqA, seqB), [seqA, seqB]);

  // Lanes: trial A's, then any only trial B has.
  const lanes = [...seqA.lanes];
  seqB.lanes.forEach((l) => {
    if (!lanes.some((x) => x.id === l.id)) lanes.push(l);
  });
  const L = lanes.length;
  const laneW = Math.max(240, width - GUT);
  const gap = Math.max(
    110,
    Math.min(230, (laneW - 2 * PAD) / Math.max(1, L - 1)),
  );
  const X = Object.fromEntries(
    lanes.map((l, i) => [l.id, GUT + PAD + i * gap]),
  );
  const svgW = Math.max(width, GUT + 2 * PAD + gap * (L - 1));
  const headW = Math.min(150, gap - 8);

  const rows = onlyDiff ? all.filter((r) => !r.same) : all;
  const sameCount = all.filter((r) => r.same).length;
  let y = 76;
  const placed = rows.map((r) => {
    const h = r.a && r.b && !r.same ? 60 : 42;
    const out = { ...r, y: y + h / 2, h, top: y };
    y += h;
    return out;
  });
  const H = y + 8;

  const mk = (id, fill) => (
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

  // One trial's row at height yy, in its colour; trial B's label sits below its arrow.
  const unit = (u, yy, base, mkBase, below) => {
    const s = u.step;
    const r = u.row;
    const ly = below ? yy + 14 : yy - 4;
    if (r.type === "go") {
      const x1 = X[s.from];
      const x2 = X[s.to];
      const dir = x2 > x1 ? 1 : -1;
      const room = Math.floor(Math.max(Math.abs(x2 - x1) - 14, 190) / CH);
      return [
        <line
          key="l"
          x1={x1}
          y1={yy}
          x2={x2 - dir * 3}
          y2={yy}
          stroke={s.bad ? c.bad : base}
          strokeWidth="1.5"
          markerEnd={`url(#${s.bad ? "cq-bad" : mkBase})`}
        />,
        <text
          key="t"
          x={(x1 + x2) / 2}
          y={ly}
          textAnchor="middle"
          fontSize={SVG_TYPE.sm}
          fontWeight="500"
          fill={s.bad ? c.bad : base}
        >
          {cut(s.label, room)}
        </text>,
      ];
    }
    if (r.type === "tool") {
      // A loop on the lane that ran it, then one line; left of the lane near the right edge.
      const x = X[s.from];
      const right = svgW - x - 28;
      const leftSide = right < Math.min(240, x - GUT - 28);
      const room = leftSide ? x - GUT - 28 : right;
      const col = s.bad ? c.bad : base;
      const name = cut(s.tool, Math.floor((room * 0.55) / CH));
      const res = cut(
        `→ ${s.result || ""}`,
        Math.floor((room - name.length * CH - 16) / 6),
      );
      const textW = name.length * CH + 8 + res.length * 6;
      const tx = leftSide ? x - 22 - textW : x + 22;
      return [
        <rect
          key="bg"
          x={tx - 4}
          y={yy - 9}
          width={textW + 8}
          height={18}
          rx={4}
          fill={c.paper}
        />,
        <path
          key="loop"
          d={
            leftSide
              ? `M${x},${yy - 5} h-12 a5,5 0 0 0 0,10 h9`
              : `M${x},${yy - 5} h12 a5,5 0 0 1 0,10 h-9`
          }
          fill="none"
          stroke={col}
          strokeWidth="1.3"
        />,
        <text
          key="n"
          x={tx}
          y={yy + 4}
          fontSize={SVG_TYPE.sm}
          fill={col}
          fontFamily={SVG_TYPE.mono}
        >
          {name}
        </text>,
        <text
          key="r"
          x={tx + name.length * CH + 8}
          y={yy + 4}
          fontSize={SVG_TYPE.sm}
          fill={col}
          opacity={0.85}
        >
          {res}
        </text>,
      ];
    }
    // An answer coming back, a worker that took over the call, or no answer at all.
    const x1 = X[s.to];
    const x2 = r.type === "took" ? X[lanes[0].id] : X[s.from];
    const dir = x2 > x1 ? 1 : -1;
    const bad = !!s.answer?.bad;
    const ink = base === c.fg;
    const col = bad ? c.bad : ink ? c.muted : base;
    const room = Math.floor(Math.max(Math.abs(x2 - x1) - 14, 190) / CH);
    return [
      <line
        key="l"
        x1={x1}
        y1={yy}
        x2={x2 - dir * 3}
        y2={yy}
        stroke={col}
        strokeWidth="1.3"
        strokeDasharray={r.type === "none" ? "5 3" : "4 3"}
        markerEnd={`url(#${bad ? "cq-bad" : ink ? "cq-muted" : mkBase})`}
      />,
      <text
        key="t"
        x={(x1 + x2) / 2}
        y={ly}
        textAnchor="middle"
        fontSize={SVG_TYPE.sm}
        fontWeight={r.type === "none" ? 600 : 400}
        fill={bad ? c.bad : ink ? c.sub : base}
      >
        {cut(s.answer?.label, room)}
      </text>,
    ];
  };

  // The missing side: the same step at another moment (above is earlier, below is later), or not asked.
  const missingText = (r) => {
    if (!r.partner) return C.notAsked;
    const here = all.findIndex((x) => x.a === r.a && x.b === r.b);
    const there = all.findIndex((x) => x.a === r.partner || x.b === r.partner);
    return there < here ? C.earlier : C.later;
  };
  const gutterText = (u) =>
    u.row.type === "go" || u.row.type === "tool"
      ? C.step(u.step.n)
      : C.replyTo(u.step.n);
  const gutterBad = (u) =>
    u.step.bad || (u.row.type === "none" && u.step.answer?.bad);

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
            {C.legend(a, b, onlyDiff ? sameCount : 0)}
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
            {mk("cq-fg", c.fg)}
            {mk("cq-muted", c.muted)}
            {mk("cq-acc", c.accent)}
            {mk("cq-bad", c.bad)}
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
            x={80}
            y={64}
            fontSize={SVG_TYPE.sm}
            fontWeight="600"
            fill={c.accent}
          >
            {C.trialLabel(b)}
          </text>
          {placed.map((r) =>
            r.same ? null : (
              <rect
                key={`bg-${r.top}`}
                x={0}
                y={r.top}
                width={svgW}
                height={r.h}
                fill={c.tint}
              />
            ),
          )}
          {lanes.map((l) => (
            <line
              key={`ln-${l.id}`}
              x1={X[l.id]}
              y1={52}
              x2={X[l.id]}
              y2={H - 4}
              stroke={c.line}
              strokeWidth="1.2"
            />
          ))}
          {lanes.map((l) => (
            <g key={`h-${l.id}`}>
              <title>{`${l.name} · ${l.role}`}</title>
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
                y={27}
                textAnchor="middle"
                fontSize={SVG_TYPE.md}
                fontWeight="600"
                fill={c.fg}
              >
                {cut(l.name, Math.floor((headW - 12) / 6.6))}
              </text>
              <text
                x={X[l.id]}
                y={42}
                textAnchor="middle"
                fontSize={SVG_TYPE.sm}
                fill={c.muted}
              >
                {cut(l.role, Math.floor((headW - 12) / 5.8))}
              </text>
            </g>
          ))}
          {placed.map((r) => {
            const both = r.a && r.b;
            const yA = both && !r.same ? r.y - 10 : r.y + 4;
            const yB = both && !r.same ? r.y + 12 : r.y + 4;
            return (
              <g
                key={`r-${r.top}`}
                data-testid="compare-row"
                data-same={r.same}
                {...(r.a
                  ? {
                      role: "button",
                      tabIndex: 0,
                      "aria-label": C.openStep(a, gutterText(r.a)),
                      onClick: () => onPick(r.a.step.n),
                      onKeyDown: onEnter(() => onPick(r.a.step.n)),
                    }
                  : {})}
                style={{ cursor: r.a ? "pointer" : "default" }}
              >
                <rect
                  x={0}
                  y={r.top}
                  width={svgW}
                  height={r.h}
                  fill="transparent"
                />
                <text
                  x={14}
                  y={r.y + 4}
                  fontSize={SVG_TYPE.sm}
                  fill={
                    r.a
                      ? gutterBad(r.a)
                        ? c.bad
                        : c.muted
                      : r.partner
                        ? c.muted
                        : c.warn
                  }
                  style={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {r.a ? gutterText(r.a) : missingText(r)}
                </text>
                <text
                  x={80}
                  y={r.y + 4}
                  fontSize={SVG_TYPE.sm}
                  fill={r.b || r.partner ? c.accent : c.warn}
                  style={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {r.b ? gutterText(r.b) : missingText(r)}
                </text>
                {r.a && unit(r.a, yA, c.fg, "cq-fg", false)}
                {r.b &&
                  (!r.a || !r.same) &&
                  unit(r.b, yB, c.accent, "cq-acc", !!r.a)}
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
  // The open trial's sequence and the other trial's, from `sequenceOf`.
  seqA: PropTypes.object.isRequired,
  seqB: PropTypes.object.isRequired,
  // The two trials' numbers, as the run lists them.
  a: PropTypes.number.isRequired,
  b: PropTypes.number.isRequired,
  onStop: PropTypes.func.isRequired,
  // A step number in trial A → that step, with the comparison closed.
  onPick: PropTypes.func.isRequired,
};
