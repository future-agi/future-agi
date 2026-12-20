import PropTypes from "prop-types";
import { useLayoutEffect, useRef, useState } from "react";
import { chartAxisColors, seriesColor } from "src/theme/data-colors";
import { useTheme } from "@mui/material/styles";
import { Box, Stack, Typography } from "@mui/material";

import { candidateNumber, hasTargetRate, pct, pts } from "./fixRunView";

const DEFAULT_W = 720;
const H = 190;
const PAD = { l: 36, r: 12, t: 28, b: 24 };
const num = { fontVariantNumeric: "tabular-nums" };

// The design's trial chart (RunsOverview in trial mode), hand-built SVG: the
// target pass rate after each trial, against the rate before the change.
function useWidth() {
  const ref = useRef(null);
  const [width, setWidth] = useState(DEFAULT_W);
  useLayoutEffect(() => {
    if (!ref.current || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.round(entry.contentRect.width);
      if (next > 0) setWidth(next);
    });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

export default function TrialChart({ candidates, finished = false }) {
  const theme = useTheme();
  const [ref, W] = useWidth();
  const trials = candidates
    .filter(hasTargetRate)
    .sort((a, b) => a.attempt - b.attempt);
  if (!trials.length || (finished && trials.length < 2)) return null;
  const rates = trials.map((c) => pct(c.verdict.target_pass_rate[1]));
  const before = pct(trials[0].verdict.target_pass_rate[0]);
  const best = Math.max(...rates);
  const n = trials.length;
  const iw = W - PAD.l - PAD.r;
  const ih = H - PAD.t - PAD.b;
  const inset = n > 1 ? 18 : 0;
  const x = (i) =>
    n === 1 ? PAD.l + iw / 2 : PAD.l + inset + (i / (n - 1)) * (iw - inset * 2);
  const y = (v) => PAD.t + ih - (v / 100) * ih;
  const axis = chartAxisColors(theme);
  const series = theme.palette.data?.length
    ? seriesColor(theme, 0)
    : theme.palette.primary.main;
  const sub = axis.foreColor;
  const baselineColor =
    theme.palette.text.tertiary ?? theme.palette.text.secondary;
  const tickFontSize = theme.typography.s3?.fontSize ?? 11;
  const winners = trials.filter((c) => c.outcome === "winner");
  const pick =
    winners[winners.length - 1] || (!finished && trials[rates.indexOf(best)]);
  const gain = pick && pts(pick.verdict.target_pass_rate);
  const versus = gain
    ? `${gain > 0 ? "▲" : "▼"} ${Math.abs(gain)} pts vs the agent before the change`
    : "· no change from the agent before the change";
  const lead =
    pick &&
    `pass rate on the target scenarios · Candidate ${candidateNumber(pick, candidates)} · ${
      pick.outcome === "winner" ? "winner" : "best so far"
    } ${versus}, on the same scenarios`;
  return (
    <Box
      sx={{
        mb: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {pick && (
        <Stack
          direction="row"
          alignItems="baseline"
          spacing={1}
          sx={{
            px: 2,
            py: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography sx={{ typography: "m2", fontWeight: 600, ...num }}>
            {pct(pick.verdict.target_pass_rate[1])}
            <Box
              component="span"
              sx={{ typography: "s2", color: "text.subtitle" }}
            >
              %
            </Box>
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {lead}
          </Typography>
        </Stack>
      )}
      <Stack direction="row" alignItems="center" sx={{ px: 2, pt: 1.5 }}>
        <Typography sx={{ typography: "s3", color: "text.subtitle", flex: 1 }}>
          {`Each point is one finished candidate, oldest to latest · ${n} ${n === 1 ? "candidate" : "candidates"}`}
        </Typography>
        <Stack direction="row" alignItems="center" spacing={2}>
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Box sx={{ width: 14, height: 2, bgcolor: series }} />
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              Target pass rate
            </Typography>
          </Stack>
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Box
              sx={{
                width: 14,
                height: 0,
                borderTop: "1.5px dashed",
                borderColor: "text.tertiary",
              }}
            />
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {`Before the change · ${before}%`}
            </Typography>
          </Stack>
        </Stack>
      </Stack>
      <Box ref={ref} sx={{ px: 2, pb: 1, width: "100%", minWidth: 0 }}>
        <svg
          width={W}
          height={H}
          role="img"
          aria-label="Target pass rate per candidate"
          style={{ display: "block" }}
        >
          {[100, 50, 0].map((t) => (
            <g key={t}>
              <line
                x1={PAD.l}
                x2={W - PAD.r}
                y1={y(t)}
                y2={y(t)}
                stroke={axis.gridColor}
              />
              <text
                x={PAD.l - 6}
                y={y(t) + 3.5}
                textAnchor="end"
                fill={axis.foreColor}
                style={{ ...num, fontSize: tickFontSize }}
              >
                {`${t}%`}
              </text>
            </g>
          ))}
          <line
            x1={PAD.l}
            x2={W - PAD.r}
            y1={y(before)}
            y2={y(before)}
            stroke={baselineColor}
            strokeDasharray="4 3"
          />
          <polyline
            points={rates.map((r, i) => `${x(i)},${y(r)}`).join(" ")}
            fill="none"
            stroke={series}
            strokeWidth={1.5}
            strokeLinejoin="round"
          />
          {trials.map((c, i) => {
            const top = finished ? c === pick : rates[i] === best;
            return (
              <g key={c.id} data-testid="trial-point">
                <circle
                  cx={x(i)}
                  cy={y(rates[i])}
                  r={top ? 5 : 3.5}
                  fill={top ? series : axis.surface}
                  stroke={series}
                  strokeWidth={1.5}
                />
                <text
                  x={x(i)}
                  y={H - 6}
                  textAnchor="middle"
                  fontSize="10.5"
                  fill={sub}
                  style={num}
                >
                  {candidateNumber(c, candidates)}
                </text>
              </g>
            );
          })}
        </svg>
      </Box>
    </Box>
  );
}

TrialChart.propTypes = {
  candidates: PropTypes.array.isRequired,
  finished: PropTypes.bool,
};
