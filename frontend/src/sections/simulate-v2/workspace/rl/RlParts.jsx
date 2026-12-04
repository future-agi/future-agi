import PropTypes from "prop-types";
import { useState } from "react";
import { Box, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";

/* Small pieces the RL access tab is made of: key-value rows, a text button,
   a sparkline, the pass-rate chart and the last-20 dots. */

/* Key-value rows inside a panel: a quiet key, the value, an optional action. */
export function KvRows({ rows, keyWidth = 120 }) {
  return (
    <Box>
      {rows.map((r, i) => (
        <Stack
          key={r.k}
          direction="row"
          alignItems="center"
          spacing={2}
          sx={{
            minHeight: 32,
            px: 1.5,
            py: 0.25,
            borderTop: i ? 1 : 0,
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              typography: "s2",
              color: "text.tertiary",
              width: keyWidth,
              flexShrink: 0,
            }}
          >
            {r.k}
          </Typography>
          <Box sx={{ flex: 1, minWidth: 0, typography: "s2" }}>{r.v}</Box>
          {r.action}
        </Stack>
      ))}
    </Box>
  );
}
KvRows.propTypes = {
  rows: PropTypes.array.isRequired,
  keyWidth: PropTypes.number,
};

/* A text-only button: the quiet way to say See checks, View, Review split. */
export function TextLink({ children, onClick, disabled, sx }) {
  return (
    <Box
      component="button"
      type="button"
      disabled={disabled}
      onClick={onClick}
      sx={{
        border: 0,
        p: 0,
        background: "none",
        cursor: disabled ? "default" : "pointer",
        font: "inherit",
        typography: "s2",
        fontWeight: 500,
        color: disabled ? "text.disabled" : "text.primary",
        textDecoration: "underline",
        flexShrink: 0,
        ...sx,
      }}
    >
      {children}
    </Box>
  );
}
TextLink.propTypes = {
  children: PropTypes.node,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
  sx: PropTypes.object,
};

const pathOf = (series, w, h, pad = 1) => {
  if (!series.length) return "";
  const step = series.length > 1 ? (w - pad * 2) / (series.length - 1) : 0;
  return series
    .map(
      (v, i) =>
        `${i ? "L" : "M"}${(pad + i * step).toFixed(1)},${(pad + (1 - v) * (h - pad * 2)).toFixed(1)}`,
    )
    .join(" ");
};

/* A tiny line of pass rate over the run's attempts. */
export function Sparkline({ series, width = 64, height = 16 }) {
  const theme = useTheme();
  if (!series?.length) return null;
  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="Pass rate trend"
      style={{ display: "block" }}
    >
      <path
        d={pathOf(series, width, height)}
        fill="none"
        stroke={theme.palette.text.secondary}
        strokeWidth="1.4"
        strokeLinejoin="round"
        strokeLinecap="round"
      />
    </svg>
  );
}
Sparkline.propTypes = {
  series: PropTypes.array,
  width: PropTypes.number,
  height: PropTypes.number,
};

const W = 640;
const H = 160;
const L = 36;
const B = 20;

/* Pass rate over a run, with other runs dashed behind it. `lines` is
   [{ name, series, dashed }]; the first is drawn in the strongest colour. */
export function PassRateChart({ lines }) {
  const theme = useTheme();
  const colors = [
    theme.palette.text.primary,
    theme.palette.text.tertiary,
    theme.palette.text.disabled,
  ];
  const x = (i, n) => L + (n > 1 ? (i / (n - 1)) * (W - L - 8) : 0);
  const y = (v) => 8 + (1 - v) * (H - B - 8);
  return (
    <Box>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width="100%"
        role="img"
        aria-label="Pass rate over time"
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
            <text
              x={L - 6}
              y={y(g) + 3}
              textAnchor="end"
              fontSize="10"
              fill={theme.palette.text.tertiary}
            >
              {`${g * 100}%`}
            </text>
          </g>
        ))}
        <text x={L} y={H - 4} fontSize="10" fill={theme.palette.text.tertiary}>
          First attempts
        </text>
        <text
          x={W - 8}
          y={H - 4}
          textAnchor="end"
          fontSize="10"
          fill={theme.palette.text.tertiary}
        >
          Latest
        </text>
        {[...lines].reverse().map((l) => {
          const idx = lines.indexOf(l);
          const pts = l.series.map((v, i) => [x(i, l.series.length), y(v)]);
          return (
            <g key={l.name}>
              <path
                d={pts
                  .map(
                    (p, i) =>
                      `${i ? "L" : "M"}${p[0].toFixed(1)},${p[1].toFixed(1)}`,
                  )
                  .join(" ")}
                fill="none"
                stroke={colors[Math.min(idx, colors.length - 1)]}
                strokeWidth={idx === 0 ? 1.8 : 1.4}
                strokeDasharray={l.dashed ? "4 3" : undefined}
                strokeLinejoin="round"
                strokeLinecap="round"
              />
              {idx === 0 &&
                pts.map((p) => (
                  <circle
                    key={`${p[0]}`}
                    cx={p[0]}
                    cy={p[1]}
                    r="2.2"
                    fill={colors[0]}
                  />
                ))}
            </g>
          );
        })}
      </svg>
      <Stack direction="row" spacing={2} sx={{ mt: 0.5 }}>
        {lines.map((l, i) => (
          <Stack
            key={l.name}
            direction="row"
            alignItems="center"
            spacing={0.75}
          >
            <svg width="16" height="6" aria-hidden>
              <line
                x1="0"
                x2="16"
                y1="3"
                y2="3"
                stroke={colors[Math.min(i, colors.length - 1)]}
                strokeWidth="1.6"
                strokeDasharray={l.dashed ? "4 3" : undefined}
              />
            </svg>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {l.name}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}
PassRateChart.propTypes = { lines: PropTypes.array.isRequired };

/* The last attempts on a scenario: filled = passed, open = failed, dash = not scored. */
export function Dots({ values }) {
  const theme = useTheme();
  return (
    <Stack
      direction="row"
      alignItems="center"
      sx={{ gap: "3px" }}
      aria-label="Last attempts"
    >
      {values.map((v, i) => {
        const color =
          v === 1
            ? theme.palette.status.success.fg
            : v === 0
              ? theme.palette.status.danger.fg
              : theme.palette.text.disabled;
        return v == null ? (
          <Box
            // eslint-disable-next-line react/no-array-index-key
            key={i}
            sx={{ width: 6, height: 2, bgcolor: color, borderRadius: 1 }}
          />
        ) : (
          <Box
            // eslint-disable-next-line react/no-array-index-key
            key={i}
            sx={{ width: 6, height: 6, borderRadius: "50%", bgcolor: color }}
          />
        );
      })}
    </Stack>
  );
}
Dots.propTypes = { values: PropTypes.array.isRequired };

/* Copies a value; the icon says so for a moment. */
export function CopyButton({ value, label = "Copy" }) {
  const [copied, setCopied] = useState(false);
  return (
    <Tooltip title={copied ? "Copied" : label} arrow>
      <IconButton
        size="small"
        aria-label={label}
        onClick={() => {
          navigator.clipboard?.writeText(value);
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        }}
        sx={{ p: 0.5 }}
      >
        <Iconify
          icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
          width={16}
          sx={{ color: "text.secondary" }}
        />
      </IconButton>
    </Tooltip>
  );
}
CopyButton.propTypes = {
  value: PropTypes.string.isRequired,
  label: PropTypes.string,
};
