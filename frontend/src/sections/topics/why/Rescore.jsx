import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import {
  Box,
  Button,
  LinearProgress,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { chartAxisColors, seriesColor } from "src/theme/data-colors";
import {
  RESCORE_STATUS,
  RULERS_CAPTION,
  gridNote,
  quoteRows,
  quoteText,
  requestRescore,
} from "./whyRescore";
import { formatValue } from "./whyApi";

// Re-scoring a change in how the number is measured, as the design shows
// it: a confirmation with the estimate before anything is spent; then, as
// the run's answers land, the two rulers (the same sessions scored by the
// version before and the version after) under the line the chart reported,
// and the grid of each side scored both ways.

const UNIT = "%";
const AXIS_DATES = { year: "yyyy", month: "MMM", day: "MMM d", hour: "HH:mm" };

// The toast once the run started: what it scores, and about how long.
function startedText(asked) {
  const rows = quoteRows(asked.quote);
  const lead = `Re-scoring ${rows} sessions with ${asked.old} and ${asked.new}.`;
  const minutes = asked.quote.minutes;
  return minutes ? `${lead} About ${minutes} min.` : lead;
}

const timeOf = (value) => {
  const t = Date.parse(value ?? "");
  return Number.isFinite(t) ? t : null;
};

// The reported line: the series' points that read.
function reportedLine(result) {
  const points = result?.series?.points;
  const read = Array.isArray(points) ? points : [];
  return read
    .map((point) => [timeOf(point?.t), point?.value])
    .filter(([t, value]) => t !== null && Number.isFinite(value));
}

/**
 * "Re-score with v4": reads the estimate when it opens, says what it
 * scores and what it costs, and starts the run once confirmed.
 */
export function RescoreDialog({
  open,
  explanationId,
  label,
  onClose,
  onStarted,
}) {
  const [asked, setAsked] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!open) return undefined;
    let live = true;
    setAsked(null);
    setError("");
    requestRescore(explanationId)
      .then((answer) => {
        if (!live) return;
        if (answer.quote) setAsked(answer);
        else setError("The estimate couldn't be read. Try again.");
      })
      .catch((err) => {
        if (live) {
          setError(
            actionErrorMessage(err, {
              fallback: "This change can't be re-scored.",
            }),
          );
        }
      });
    return () => {
      live = false;
    };
  }, [open, explanationId]);
  const start = async () => {
    if (busy || !asked?.quote) return;
    setBusy(true);
    try {
      await requestRescore(explanationId, {
        confirmedRows: quoteRows(asked.quote),
        confirm: asked.quote.needs_confirm === true,
      });
      enqueueSnackbar(startedText(asked), { variant: "success" });
      onStarted?.();
      onClose();
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't start the re-score." }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  let content = "Reading the sessions to re-score…";
  if (error) content = error;
  else if (asked) content = quoteText(asked);
  return (
    <ConfirmDialog
      open={open}
      onClose={busy ? undefined : onClose}
      title={`${label}?`}
      content={content}
      action={
        <Button
          variant="contained"
          color="primary"
          disabled={busy || !asked || asked.quote.allowed === false}
          onClick={start}
          data-testid="why-rescore-confirm"
        >
          Re-score
        </Button>
      }
    />
  );
}

RescoreDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  explanationId: PropTypes.string.isRequired,
  /** rescoreOffer(explanation).label, e.g. "Re-score with v4". */
  label: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
  /** Called once the run started, so the page reads it back. */
  onStarted: PropTypes.func,
};

/**
 * The two rulers: the same sessions scored by the version before (faint,
 * dashed) and the version after (faint, dashed), day by day, under the
 * bold line the chart reported. A legend names each with its last value,
 * and the caption says what the gap is.
 */
export function RulersChart({ model, result, height = 252 }) {
  const theme = useTheme();
  const axis = chartAxisColors(theme);
  const ruler = (key) => model.rulers.map((day) => [timeOf(day.t), day[key]]);
  const series = [
    { name: model.old, data: ruler("old") },
    { name: model.new, data: ruler("new") },
    { name: "Reported", data: reportedLine(result) },
  ];
  const last = (data) => (data.length ? data[data.length - 1][1] : null);
  const colors = [
    theme.palette.text.disabled,
    theme.palette.text.tertiary,
    seriesColor(theme, 0),
  ];
  const options = {
    chart: {
      type: "line",
      fontFamily: theme.typography.fontFamily,
      foreColor: axis.foreColor,
      animations: { enabled: false },
      toolbar: { show: false },
      zoom: { enabled: false },
      background: "transparent",
    },
    theme: { mode: theme.palette.mode },
    colors,
    stroke: {
      curve: "straight",
      width: [1.5, 1.5, 2.5],
      dashArray: [4, 4, 0],
    },
    markers: { size: 0 },
    dataLabels: { enabled: false },
    legend: { show: false },
    grid: { borderColor: axis.gridColor, strokeDashArray: 3 },
    xaxis: {
      type: "datetime",
      labels: {
        datetimeUTC: true,
        datetimeFormatter: AXIS_DATES,
        style: { fontSize: "11px", colors: theme.palette.text.tertiary },
      },
      axisBorder: { show: false },
      axisTicks: { show: false },
      tooltip: { enabled: false },
    },
    yaxis: {
      min: 0,
      max: 100,
      tickAmount: 4,
      labels: {
        formatter: (value) => formatValue(value, UNIT),
        style: { fontSize: "11px", colors: theme.palette.text.tertiary },
      },
    },
    tooltip: {
      shared: true,
      intersect: false,
      y: { formatter: (value) => formatValue(value, UNIT) },
    },
  };
  return (
    <Box data-testid="why-rulers">
      <ReactApexChart
        type="line"
        height={height}
        series={series}
        options={options}
      />
      <Stack
        direction="row"
        flexWrap="wrap"
        sx={{ columnGap: 2, rowGap: 0.5 }}
        data-testid="why-rulers-legend"
      >
        {series.map((line, i) => (
          <Stack
            key={line.name}
            direction="row"
            alignItems="center"
            gap={0.75}
          >
            <Box
              aria-hidden
              sx={{
                width: 16,
                borderTopWidth: 2,
                borderTopStyle: i < 2 ? "dashed" : "solid",
                borderTopColor: colors[i],
              }}
            />
            <Typography variant="s3" sx={{ color: "text.secondary" }}>
              {`${line.name} ${formatValue(last(line.data), UNIT)}`}
            </Typography>
          </Stack>
        ))}
      </Stack>
      <Typography
        variant="s3"
        component="p"
        data-testid="why-rulers-caption"
        sx={{ mt: 0.5, color: "text.tertiary" }}
      >
        {RULERS_CAPTION}
      </Typography>
    </Box>
  );
}

RulersChart.propTypes = {
  /** rescoreModel(explanation), with its day-by-day rulers. */
  model: PropTypes.shape({
    old: PropTypes.string.isRequired,
    new: PropTypes.string.isRequired,
    rulers: PropTypes.arrayOf(
      PropTypes.shape({
        t: PropTypes.string.isRequired,
        old: PropTypes.number.isRequired,
        new: PropTypes.number.isRequired,
      }),
    ).isRequired,
  }).isRequired,
  /** The explanation's snapshot: its series is the reported line. */
  result: PropTypes.object,
  height: PropTypes.number,
};

// The grid's cells: the lowest tinted, as the design marks where the score
// dropped. A spread under 3 points tints none.
function cellTone(value, cells) {
  const low = Math.min(...cells);
  const high = Math.max(...cells);
  if (high - low < 3 || value > low + (high - low) * 0.34) return null;
  return { bgcolor: "status.warning.bg", color: "status.warning.fg" };
}

/**
 * Each side of the change scored with both versions: a row per side, a
 * column per version, and the design's note on which way the score moves.
 */
export function RescoreGrid({ grid }) {
  const cells = grid.rows.flatMap((row) => row.cells);
  return (
    <Box data-testid="why-rescore-grid">
      <Box
        role="table"
        aria-label="The same sessions, scored both ways"
        sx={{
          display: "grid",
          gridTemplateColumns: `auto repeat(${grid.columns.length}, minmax(76px, auto))`,
          gap: 0.5,
          alignItems: "center",
          maxWidth: 520,
        }}
      >
        <Box role="row" sx={{ display: "contents" }}>
          <Box role="columnheader" />
          {grid.columns.map((column) => (
            <Typography
              key={column}
              role="columnheader"
              variant="s3"
              sx={{ color: "text.secondary", textAlign: "center" }}
            >
              {column}
            </Typography>
          ))}
        </Box>
        {grid.rows.map((row) => (
          <Box key={row.key} role="row" sx={{ display: "contents" }}>
            <Typography
              role="rowheader"
              variant="s1"
              sx={{ color: "text.secondary", pr: 1 }}
            >
              {row.label}
            </Typography>
            {row.cells.map((value, i) => (
              <Typography
                key={grid.columns[i]}
                role="cell"
                variant="s1"
                data-testid="why-rescore-cell"
                sx={{
                  py: 0.5,
                  textAlign: "center",
                  borderRadius: 1,
                  fontVariantNumeric: "tabular-nums",
                  bgcolor: "action.hover",
                  ...cellTone(value, cells),
                }}
              >
                {formatValue(value, UNIT)}
              </Typography>
            ))}
          </Box>
        ))}
      </Box>
      <Typography
        variant="s3"
        component="p"
        data-testid="why-rescore-note"
        sx={{ mt: 0.75, color: "text.tertiary" }}
      >
        {gridNote(grid)}
      </Typography>
    </Box>
  );
}

RescoreGrid.propTypes = {
  grid: PropTypes.shape({
    columns: PropTypes.arrayOf(PropTypes.string).isRequired,
    rows: PropTypes.arrayOf(
      PropTypes.shape({
        key: PropTypes.string.isRequired,
        label: PropTypes.string.isRequired,
        cells: PropTypes.arrayOf(PropTypes.number).isRequired,
      }),
    ).isRequired,
  }).isRequired,
};

/**
 * What the re-score found so far: while it runs, how many sessions both
 * versions scored; if it failed, why; then the sentence that splits the
 * change and the grid.
 */
export function RescoreFindings({ model }) {
  const running = model.status === RESCORE_STATUS.RUNNING;
  return (
    <Stack gap={1.5} data-testid="why-rescore">
      <Typography variant="s1" component="p" sx={{ fontWeight: 500 }}>
        The same sessions, scored both ways
      </Typography>
      {running && (
        <Stack gap={0.75} sx={{ maxWidth: 360 }} role="status">
          <Typography variant="s3" sx={{ color: "text.secondary" }}>
            {`Re-scoring: ${model.answered} of ${model.rows} sessions scored by both versions`}
          </Typography>
          <LinearProgress
            variant="determinate"
            value={model.rows ? (100 * model.answered) / model.rows : 0}
            aria-label="Re-score progress"
          />
        </Stack>
      )}
      {model.status === RESCORE_STATUS.FAILED && (
        <Typography
          variant="s3"
          role="alert"
          sx={{ color: "status.danger.fg" }}
        >
          {model.error || "The re-score didn't finish."}
        </Typography>
      )}
      {model.sentence && (
        <Typography variant="s1" data-testid="why-rescore-sentence">
          {model.sentence}
        </Typography>
      )}
      {model.grid && <RescoreGrid grid={model.grid} />}
    </Stack>
  );
}

RescoreFindings.propTypes = {
  /** rescoreModel(explanation). */
  model: PropTypes.shape({
    status: PropTypes.string,
    error: PropTypes.string,
    answered: PropTypes.number,
    rows: PropTypes.number,
    sentence: PropTypes.string,
    grid: PropTypes.object,
  }).isRequired,
};
