import React, { useId } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Popover,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  LANE_ICON,
  LANE_LABEL,
  STATE,
  STATE_WORD,
  comparisonFor,
  eventById,
  formatValue,
  formatWhen,
  timeOf,
  unitOf,
} from "./whyApi";

// What one chip of the Checked strip stands for, in a 320px popover: the
// change and when it landed, a picture (the two groups side by side when
// they were compared, otherwise a mini timeline of when it landed against
// when the number started to move), where the data came from, and for a
// change nobody checked yet a "Check it" action.

const DAY_MS = 24 * 60 * 60 * 1000;

// The time span the mini timeline covers: the window the events were read
// over, else the explanation's window, else the series.
function spanOf(explanation) {
  const result = explanation?.result;
  const read = result?.events_window;
  const asked = explanation?.request?.window;
  for (const w of [read, asked]) {
    const start = timeOf(w?.start);
    const end = timeOf(w?.end);
    if (start !== null && end !== null && end > start) return [start, end];
  }
  const series = result?.series?.points;
  const points = (Array.isArray(series) ? series : [])
    .map((p) => timeOf(p?.t))
    .filter((t) => t !== null);
  if (points.length > 1) return [Math.min(...points), Math.max(...points)];
  return null;
}

const W = 280;
const H = 28;

/** 280 × 28: a tick per day, the onset dashed, the change as a diamond. */
function MiniTimeline({ explanation, event }) {
  const theme = useTheme();
  const span = spanOf(explanation);
  if (!span) return null;
  const [start, end] = span;
  const x = (t) => 6 + ((t - start) / (end - start)) * (W - 12);
  const firstDay = Math.ceil(start / DAY_MS) * DAY_MS;
  const ticks = [];
  for (let t = firstDay; t <= end && ticks.length < 62; t += DAY_MS) {
    ticks.push(t);
  }
  const onset = timeOf(explanation?.result?.change?.onset?.t);
  const at = timeOf(event?.at);
  const inside = (t) => t !== null && t >= start && t <= end;
  return (
    <svg
      width={W}
      height={H}
      viewBox={`0 0 ${W} ${H}`}
      role="img"
      aria-label="When it landed, against when the number started to move"
      data-testid="why-mini-timeline"
    >
      <line
        x1={6}
        x2={W - 6}
        y1={18}
        y2={18}
        stroke={theme.palette.divider}
      />
      {ticks.map((t) => (
        <line
          key={t}
          x1={x(t)}
          x2={x(t)}
          y1={15}
          y2={21}
          stroke={theme.palette.text.disabled}
        />
      ))}
      {inside(onset) && (
        <line
          x1={x(onset)}
          x2={x(onset)}
          y1={2}
          y2={26}
          stroke={theme.palette.text.secondary}
          strokeDasharray="2 2"
        />
      )}
      {inside(at) && (
        <path
          d={`M${x(at)},12 l5,6 l-5,6 l-5,-6 Z`}
          fill={theme.palette.text.primary}
        />
      )}
    </svg>
  );
}

MiniTimeline.propTypes = {
  explanation: PropTypes.object,
  event: PropTypes.object,
};

// The other side of a comparison, named for the lane.
const OTHERS = {
  prompt: "Other versions",
  model: "Other models",
};

/** The two groups on the same days, as two bars with their values. */
function PairedBars({ lane, label, comparison, unit }) {
  const rows = [
    { key: "with", name: label, value: comparison.withValue, strong: true },
    {
      key: "without",
      name: OTHERS[lane] ?? "The rest",
      value: comparison.withoutValue,
      strong: false,
    },
  ];
  const top = Math.max(...rows.map((r) => Math.abs(r.value)), 1e-9);
  return (
    <Stack gap={0.5} sx={{ width: W }}>
      {rows.map((row) => (
        <Stack key={row.key} direction="row" alignItems="center" gap={1}>
          <Typography
            variant="s3"
            noWrap
            sx={{ width: 96, color: "text.secondary" }}
          >
            {row.name}
          </Typography>
          <Box sx={{ flex: 1, height: 8 }}>
            <Box
              sx={{
                height: 1,
                width: `${(Math.abs(row.value) / top) * 100}%`,
                borderRadius: 0.5,
                bgcolor: row.strong ? "text.primary" : "text.disabled",
              }}
            />
          </Box>
          <Typography
            variant="s3"
            sx={{
              width: 56,
              textAlign: "right",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {formatValue(row.value, unit)}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}

PairedBars.propTypes = {
  lane: PropTypes.string,
  label: PropTypes.string,
  comparison: PropTypes.object.isRequired,
  unit: PropTypes.string,
};

const CHECK_IT_TIP = "A same-day check from here is not available yet.";

export default function ChipPopover({
  anchorEl,
  source,
  explanation,
  onClose,
}) {
  const titleId = useId();
  const result = explanation?.result;
  const open = Boolean(anchorEl && source);
  const event = source ? eventById(result, source.eventId) : null;
  const comparison = source ? comparisonFor(result, source.eventId) : null;
  const compared =
    comparison &&
    [STATE.CAUSE, STATE.PARTLY, STATE.NOT_IT].includes(source?.state);
  const unconnected = source?.state === STATE.NOT_CONNECTED;
  const title = event
    ? [event.label, formatWhen(event.at)].filter(Boolean).join(" · ")
    : source
      ? `${LANE_LABEL[source.lane]} · ${STATE_WORD[source.state]}`
      : "";
  const origin = event?.origin || source?.origin || "";
  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-labelledby": titleId,
          sx: { width: 320, p: 1.5 },
        },
      }}
    >
      {source && (
        <Stack gap={1} data-testid="why-chip-popover">
          <Stack direction="row" alignItems="center" gap={0.75}>
            <Iconify icon={LANE_ICON[source.lane]} width={14} />
            <Typography id={titleId} variant="m3" noWrap>
              {title}
            </Typography>
          </Stack>
          {compared ? (
            <PairedBars
              lane={source.lane}
              label={event?.label || LANE_LABEL[source.lane]}
              comparison={comparison}
              unit={unitOf(result)}
            />
          ) : (
            !unconnected && (
              <MiniTimeline explanation={explanation} event={event} />
            )
          )}
          <Typography variant="s3" sx={{ color: "text.tertiary" }}>
            {unconnected
              ? "No data source is connected for this yet."
              : [source.word, origin].filter(Boolean).join(" · ")}
          </Typography>
          {source.state === STATE.NOT_TESTED && (
            <Box>
              {/* Focusable, so the reason shows from the keyboard too. */}
              <Tooltip title={CHECK_IT_TIP} arrow>
                <span tabIndex={0} data-testid="why-check-it">
                  <Button size="small" variant="outlined" disabled>
                    Check it
                  </Button>
                </span>
              </Tooltip>
            </Box>
          )}
        </Stack>
      )}
    </Popover>
  );
}

ChipPopover.propTypes = {
  anchorEl: PropTypes.object,
  source: PropTypes.shape({
    lane: PropTypes.string.isRequired,
    state: PropTypes.string.isRequired,
    word: PropTypes.string,
    origin: PropTypes.string,
    eventId: PropTypes.string,
  }),
  /** The explanation: `{ request, result }`. */
  explanation: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
