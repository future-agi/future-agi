import PropTypes from "prop-types";
import { Box, Stack, TableCell, Typography, alpha } from "@mui/material";
import { visuallyHidden } from "@mui/utils";

import CustomTooltip from "src/components/tooltip";
import { runColor, runColorValue } from "../runs.constants";
import { bodyCellSx, runOutcome } from "../detail/trace/traceTable.constants";
import { SubGoalVerdicts } from "../detail/trace/traceRowCells";
import { COMPARE_COPY } from "../../workspace.constants";

// A compared run's display name: "Run N" for user runs, "Check run <label>" for check runs.
export const compareRunName = (run) =>
  (run?.ordinal != null
    ? COMPARE_COPY.run(run.ordinal)
    : run?.checkLabel
      ? COMPARE_COPY.checkRun(run.checkLabel)
      : COMPARE_COPY.run("")
  ).trim();

// A compared run's colour: its place in the comparison, so no two compared
// runs share one; a run not in it takes its ordinal's, as on the runs list.
export const compareRunColor = ({ ordinal, colorIndex }) =>
  runColor(colorIndex == null ? ordinal : colorIndex + 1);
// The same colour as a value, for alpha().
export const compareRunColorValue = (theme, { ordinal, colorIndex }) =>
  runColorValue(theme, colorIndex == null ? ordinal : colorIndex + 1);

// A run's colour as a small dot; its name is for screen readers only.
export function RunDot({ ordinal, colorIndex, label }) {
  return (
    <Box
      role="img"
      aria-label={
        label ??
        (ordinal != null
          ? COMPARE_COPY.run(ordinal)
          : COMPARE_COPY.run("").trim())
      }
      sx={{
        width: 8,
        height: 8,
        borderRadius: "50%",
        flexShrink: 0,
        bgcolor: compareRunColor({ ordinal, colorIndex }),
      }}
    />
  );
}
RunDot.propTypes = {
  ordinal: PropTypes.number,
  colorIndex: PropTypes.number,
  label: PropTypes.string,
};

// A run's number in its colour, as the design's run headers show it.
export function RunBadge({ ordinal, colorIndex }) {
  return (
    <Box
      component="span"
      sx={(theme) => ({
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        minWidth: 20,
        height: 20,
        px: 0.5,
        borderRadius: 0.75,
        flexShrink: 0,
        typography: "s3",
        fontWeight: "fontWeightSemiBold",
        color: compareRunColor({ ordinal, colorIndex }),
        bgcolor: alpha(
          compareRunColorValue(theme, { ordinal, colorIndex }),
          0.14,
        ),
      })}
    >
      {ordinal ?? "C"}
    </Box>
  );
}
RunBadge.propTypes = {
  ordinal: PropTypes.number,
  colorIndex: PropTypes.number,
};

const TONE = { true: "status.success.fg", false: "status.danger.fg" };

// A change against the baseline: an arrow the way it moved, green when that's
// better and red when worse, grey when the run isn't comparable (better is
// null). Screen readers hear the movement, and the verdict only when the run
// is judged.
export function DiffArrow({ change }) {
  if (!change) return null;
  const tone =
    change.better === null
      ? "text.secondary"
      : TONE[change.better] ?? "inherit";
  return (
    <Stack
      component="span"
      direction="row"
      alignItems="center"
      spacing={0.25}
      data-testid="diff-arrow"
      sx={{ color: tone, flexShrink: 0 }}
    >
      <Box component="span" sx={visuallyHidden}>
        {COMPARE_COPY.diffSpoken(change)}
      </Box>
      <Typography
        component="span"
        aria-hidden
        sx={{
          typography: "s2",
          fontWeight: "fontWeightSemiBold",
          fontVariantNumeric: "tabular-nums",
          whiteSpace: "nowrap",
        }}
      >
        {`${change.up ? "▲" : "▼"}${change.text}`}
      </Typography>
    </Stack>
  );
}
DiffArrow.propTypes = {
  change: PropTypes.shape({
    up: PropTypes.bool,
    // Null when the run isn't comparable with the baseline.
    better: PropTypes.bool,
    text: PropTypes.string,
  }),
};

// A run's call on a compare line: its outcome in its colour, what the
// baseline's was when it differs, and its sub-goals met, listed on hover.
export function CompareStatusCell({ task, diff = null }) {
  const outcome = runOutcome(task.status);
  // A failed call says why, when it knows.
  const text =
    outcome.role === "danger" && task.outcomeReason
      ? task.outcomeReason
      : outcome.label;
  const goals = task.subGoalResults ?? [];
  const met = goals.filter((g) => g.passed === true).length;
  return (
    <TableCell sx={bodyCellSx}>
      <Stack direction="row" spacing={1} alignItems="flex-start">
        <Stack spacing={0.5} alignItems="flex-start">
          <Typography
            title={text}
            sx={{
              typography: "s2",
              color: outcome.color,
              fontWeight: "fontWeightMedium",
            }}
          >
            {text}
          </Typography>
          {diff?.was && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {COMPARE_COPY.was(diff.was)}
            </Typography>
          )}
          {goals.length > 0 && (
            <Stack direction="row" alignItems="center" spacing={0.75}>
              <CustomTooltip
                show
                card
                title={<SubGoalVerdicts goals={goals} sx={{ py: 0.5 }} />}
              >
                <Typography
                  component="span"
                  // Focusable, so the list opens from the keyboard too.
                  tabIndex={0}
                  sx={{
                    whiteSpace: "nowrap",
                    typography: "s3",
                    color: "text.secondary",
                    textDecoration: "underline dotted",
                    textUnderlineOffset: 3,
                    cursor: "help",
                  }}
                >
                  {COMPARE_COPY.subGoals(met, goals.length)}
                </Typography>
              </CustomTooltip>
              <DiffArrow change={diff?.subGoals} />
            </Stack>
          )}
        </Stack>
      </Stack>
    </TableCell>
  );
}
CompareStatusCell.propTypes = {
  task: PropTypes.object.isRequired,
  diff: PropTypes.object,
};
