import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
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
// the run's results land, the two rulers (the same sessions scored by the
// version before and the version after, which the chart draws under the
// line it reported, named here), and the grid of each side scored both
// ways.

const UNIT = "%";

// The toast once the run started: what it scores, and about how long.
function startedText(asked) {
  const rows = quoteRows(asked.quote);
  const lead = `Re-scoring ${rows} sessions with ${asked.old} and ${asked.new}.`;
  const minutes = asked.quote.minutes;
  return minutes ? `${lead} About ${minutes} min.` : lead;
}

// The last value the series reported, or null.
function lastReported(result) {
  const points = result?.series?.points;
  const read = Array.isArray(points) ? points : [];
  const last = read.filter((point) => Number.isFinite(point?.value)).pop();
  return last ? last.value : null;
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
 * The two rulers' legend, under the chart that draws them (ForkChart's
 * `rulers`): the version before, faint and dashed, and the version after,
 * solid as the number re-scored ("Tone v4 (re-scored)"), each with its last
 * day's score, then what the chart reported, and the
 * caption that says what the gap is.
 */
export function RulersLegend({ model, result }) {
  const theme = useTheme();
  const lastDay = model.rulers[model.rulers.length - 1];
  const lines = [
    {
      name: model.old,
      value: lastDay?.old,
      color: theme.palette.text.disabled,
      dashed: true,
    },
    {
      // The number re-scored by the new version: solid, as the chart draws
      // it; a faint dashed ruler again while the original scores show.
      name: model.original ? model.new : `${model.new} (re-scored)`,
      value: lastDay?.new,
      color: model.original
        ? theme.palette.text.disabled
        : theme.palette.text.tertiary,
      dashed: Boolean(model.original),
    },
    {
      name: "Reported",
      value: lastReported(result),
      color: theme.palette.text.primary,
      dashed: false,
    },
  ];
  return (
    <Box data-testid="why-rulers" sx={{ pl: 5 }}>
      <Stack
        direction="row"
        flexWrap="wrap"
        sx={{ columnGap: 2, rowGap: 0.5 }}
        data-testid="why-rulers-legend"
      >
        {lines.map((line) => (
          <Stack key={line.name} direction="row" alignItems="center" gap={0.75}>
            <Box
              aria-hidden
              sx={{
                width: 16,
                borderTopWidth: 2,
                borderTopStyle: line.dashed ? "dashed" : "solid",
                borderTopColor: line.color,
              }}
            />
            <Typography variant="s3" sx={{ color: "text.secondary" }}>
              {`${line.name} ${formatValue(line.value, UNIT)}`}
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

RulersLegend.propTypes = {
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
    /** true while the original scores are shown, not the re-scored ruler. */
    original: PropTypes.bool,
  }).isRequired,
  /** The explanation's snapshot: its series is the reported line. */
  result: PropTypes.object,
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
  // One word for what was re-scored across the heading, the sentence, the
  // flip bar and the sign test's tip: the re-score's own.
  const noun = model.noun || "sessions";
  return (
    <Stack gap={1.5} data-testid="why-rescore">
      <Typography variant="s1" component="p" sx={{ fontWeight: 500 }}>
        {`The same ${noun}, scored both ways`}
      </Typography>
      {running && (
        <Stack gap={0.75} sx={{ maxWidth: 360 }} role="status">
          <Typography variant="s3" sx={{ color: "text.secondary" }}>
            {`Re-scoring: ${model.answered} of ${model.rows} ${noun} scored by both versions`}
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
    /** What was re-scored: "traces" or "sessions". */
    noun: PropTypes.string,
  }).isRequired,
};
