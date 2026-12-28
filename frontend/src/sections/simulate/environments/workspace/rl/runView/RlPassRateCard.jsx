import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Collapse,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import SectionCard from "../../../components/SectionCard";
import { RL_RUN_VIEW_COPY, labelledPoints } from "../rl.constants";

const COPY = RL_RUN_VIEW_COPY.chart;

// The card's frame: its title and fold chevron, the body folding in and out.
export function RlChartFrame({ children }) {
  const [folded, setFolded] = useState(false);
  const label = folded ? COPY.show : COPY.hide;
  return (
    <SectionCard
      dense
      title={COPY.title}
      // Folded, the header line would sit on the card's own bottom border.
      sx={folded ? { "& > :first-of-type": { borderBottom: 0 } } : undefined}
      action={
        <Tooltip arrow title={label}>
          <IconButton
            size="small"
            aria-expanded={!folded}
            aria-label={label}
            onClick={() => setFolded((current) => !current)}
          >
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={14}
              sx={{
                color: "text.secondary",
                transform: folded ? "rotate(-90deg)" : "none",
                transition: "transform 150ms ease",
              }}
            />
          </IconButton>
        </Tooltip>
      }
    >
      <Collapse in={!folded}>
        <Box sx={{ p: 1.5 }}>{children}</Box>
      </Collapse>
    </SectionCard>
  );
}
RlChartFrame.propTypes = { children: PropTypes.node };

// Drawn at the card's measured width and a fixed height, so the labels stay 11px (the
// design's chart): grid at 0, 50 and 100%, the run's line with a dot per round.
const H = 140;
const FONT = 11;
const L = 36;
const B = 20;
const pct = (rate) => `${Math.round(rate * 100)}%`;

// Pass rate by round, from the run read's by_round rows that carry a round. A round with
// no score breaks the line.
export default function RlPassRateCard({ name, byRound }) {
  const theme = useTheme();
  const boxRef = useRef(null);
  const [W, setW] = useState(600);
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return undefined;
    const read = () => setW(Math.max(240, Math.round(el.clientWidth)));
    read();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(read);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const rows = byRound.filter((row) => row.round != null);
  const color = theme.palette.text.primary;
  const x = (i) =>
    L + (rows.length > 1 ? (i / (rows.length - 1)) * (W - L - 8) : 0);
  const y = (rate) => 8 + (1 - rate) * (H - B - 8);
  const points = rows.map((row, i) =>
    row.passRate == null ? null : { x: x(i), y: y(row.passRate), row },
  );
  const path = points
    .map((p, i) =>
      p
        ? `${points[i - 1] ? "L" : "M"}${p.x.toFixed(1)},${p.y.toFixed(1)}`
        : "",
    )
    .join(" ");
  const roundLabels = rows.map((row) => COPY.round(row.round));
  const lastIndex = rows.length - 1;
  const labelAnchor = (index) => {
    if (index === 0) return "start";
    return index === lastIndex ? "end" : "middle";
  };
  const axis = { fontSize: FONT, fill: theme.palette.text.tertiary };
  return (
    <RlChartFrame>
      <Box ref={boxRef}>
        <svg
          viewBox={`0 0 ${W} ${H}`}
          width={W}
          height={H}
          role="img"
          aria-label={COPY.title}
          style={{ display: "block", overflow: "visible" }}
        >
          {[0, 0.5, 1].map((g) => (
            <g key={g}>
              <line
                x1={L}
                x2={W - 8}
                y1={y(g)}
                y2={y(g)}
                stroke={theme.palette.divider}
                strokeWidth="1"
              />
              <text x={L - 6} y={y(g) + 3} textAnchor="end" {...axis}>
                {pct(g)}
              </text>
            </g>
          ))}
          {labelledPoints(roundLabels, x(1) - L).map((index) => (
            <text
              key={rows[index].round}
              x={x(index)}
              y={H - 4}
              textAnchor={labelAnchor(index)}
              {...axis}
            >
              {roundLabels[index]}
            </text>
          ))}
          <path
            d={path}
            fill="none"
            stroke={color}
            strokeWidth={1.8}
            strokeLinejoin="round"
            strokeLinecap="round"
          />
          {points.map(
            (p) =>
              p && (
                <circle
                  key={p.row.round}
                  cx={p.x}
                  cy={p.y}
                  r="2.2"
                  fill={color}
                >
                  <title>{`${COPY.round(p.row.round)} · ${pct(p.row.passRate)}`}</title>
                </circle>
              ),
          )}
        </svg>
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ mt: 0.5, minWidth: 0 }}
        >
          <svg width="16" height="6" aria-hidden style={{ flexShrink: 0 }}>
            <line
              x1="0"
              x2="16"
              y1="3"
              y2="3"
              stroke={color}
              strokeWidth="1.6"
            />
          </svg>
          <OverflowTooltip title={name}>
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.secondary", minWidth: 0 }}
            >
              {name}
            </Typography>
          </OverflowTooltip>
        </Stack>
      </Box>
    </RlChartFrame>
  );
}
RlPassRateCard.propTypes = {
  name: PropTypes.string.isRequired,
  byRound: PropTypes.arrayOf(
    PropTypes.shape({ round: PropTypes.number, passRate: PropTypes.number }),
  ).isRequired,
};
