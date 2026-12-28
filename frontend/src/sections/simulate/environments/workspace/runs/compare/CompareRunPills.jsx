import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  IconButton,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import {
  COMPARE_COPY,
  lockedVersionSplitLabel,
} from "../../workspace.constants";
import RunMarkTag from "../RunMarkTag";
import { compareRunColorValue, compareRunName } from "./compareCells";

// A pill's label in three parts: the run and agent, the environment (muted),
// then its pass rate and trials.
const pillText = (run, showTrials) => {
  const title =
    run.ordinal != null || run.checkLabel ? compareRunName(run) : "";
  const head = `${title ? `${title} · ` : ""}${
    run.agentLabel ? COMPARE_COPY.runLabel(run.agentLabel) : ""
  }`;
  const environment = run.agentLabel
    ? run.environmentLabel
      ? ` × ${COMPARE_COPY.runLabel(null, run.environmentLabel)}`
      : ""
    : COMPARE_COPY.runLabel(null, run.environmentLabel);
  // Scenarios that passed every trial once the server counts them, the run's calls before that.
  const rate = run.scenarioCounts
    ? ` · ${run.scenarioPassRate == null ? "-" : `${run.scenarioPassRate}%`}${
        run.scenarioCounts.scored
          ? ` ${run.scenarioCounts.passed ?? 0}/${run.scenarioCounts.scored}`
          : ""
      }`
    : ` · ${run.passRate == null ? "-" : `${run.passRate}%`}${
        run.measured ? ` ${run.passed}/${run.measured}` : ""
      }`;
  const trials =
    showTrials && run.trials != null
      ? ` · ${COMPARE_COPY.trialCount(run.trials)}`
      : "";
  return [head, environment ?? "", `${rate}${trials}`];
};

const runName = (run) =>
  `${run.label}${run.agentVersion ? ` · agent ${run.agentVersion}` : ""}`;

// One pill per compared run, bordered in its colour: its number, its agent and
// environment versions (the environment muted) and its whole-run pooled pass rate, as on
// the runs list. The first is the baseline; any other can be made the baseline. A run can be removed while more than two remain, and finished
// runs not yet compared can be added until the comparison is full.
export default function CompareRunPills({
  runs,
  showTrials = false,
  candidates = [],
  canRemove,
  full,
  disabled = false,
  onRemove,
  onAdd,
  onMakeBaseline,
}) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1}>
      {runs.map((run) => {
        const [head, environment, rest] = pillText(run, showTrials);
        return (
          <Stack
            key={run.id}
            direction="row"
            alignItems="center"
            spacing={0.75}
            data-testid="compare-run-pill"
            sx={{
              pl: 1,
              pr: canRemove || !run.isBaseline ? 0.25 : 1,
              py: 0.5,
              borderRadius: "6px",
              border: "1px solid",
              borderColor: (t) => alpha(compareRunColorValue(t, run), 0.35),
              bgcolor: (t) =>
                alpha(
                  compareRunColorValue(t, run),
                  t.palette.mode === "dark" ? 0.12 : 0.06,
                ),
            }}
          >
            <OverflowTooltip title={`${head}${environment}${rest}`}>
              <Typography
                noWrap
                sx={{ typography: "s3", fontWeight: 600, maxWidth: 280 }}
              >
                {head}
                <Box
                  component="span"
                  sx={{ color: "text.tertiary", fontWeight: 500 }}
                >
                  {environment}
                </Box>
                {rest}
              </Typography>
            </OverflowTooltip>
            {/* Outside the cut label above, so the split always shows. */}
            {(run.split || run.lockedVersion) && (
              <Typography
                noWrap
                data-testid="run-pill-lock"
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.secondary",
                }}
              >
                {lockedVersionSplitLabel(run.lockedVersion, run.split)}
              </Typography>
            )}
            <RunMarkTag mark={run.mark} />
            {run.isBaseline && (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {COMPARE_COPY.baseline}
              </Typography>
            )}
            {!run.isBaseline && (
              <Tooltip arrow title={COMPARE_COPY.makeBaseline}>
                {/* A disabled button still shows its tooltip. */}
                <span>
                  <IconButton
                    size="small"
                    disabled={disabled}
                    aria-label={COMPARE_COPY.makeRunBaseline(
                      compareRunName(run),
                    )}
                    onClick={() => onMakeBaseline(run.id)}
                  >
                    <Iconify
                      icon="solar:flag-linear"
                      width={11}
                      sx={{ color: "text.tertiary" }}
                    />
                  </IconButton>
                </span>
              </Tooltip>
            )}
            {canRemove && (
              <Tooltip arrow title={COMPARE_COPY.removeFromComparison}>
                <IconButton
                  size="small"
                  aria-label={COMPARE_COPY.removeRun(compareRunName(run))}
                  onClick={() => onRemove(run.id)}
                >
                  <Iconify
                    icon="solar:close-linear"
                    width={11}
                    sx={{ color: "text.tertiary" }}
                  />
                </IconButton>
              </Tooltip>
            )}
          </Stack>
        );
      })}
      <Button
        size="small"
        variant="outlined"
        disabled={full || disabled}
        onClick={(e) => setAnchor(e.currentTarget)}
        startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
      >
        {COMPARE_COPY.addRun}
      </Button>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        slotProps={{ paper: { sx: { maxWidth: 360, maxHeight: 360 } } }}
      >
        {candidates.length === 0 && (
          <MenuItem disabled>
            <ListItemText
              primary={COMPARE_COPY.noMoreRuns}
              primaryTypographyProps={{ typography: "s2" }}
            />
          </MenuItem>
        )}
        {candidates.map((run) => (
          <MenuItem
            key={run.executionId}
            onClick={() => {
              onAdd(run.executionId);
              setAnchor(null);
            }}
            sx={{ gap: 1 }}
          >
            <Box sx={{ minWidth: 0 }}>
              <OverflowTooltip title={runName(run)}>
                <Typography noWrap sx={{ typography: "s2" }}>
                  {runName(run)}
                </Typography>
              </OverflowTooltip>
            </Box>
            <Typography
              sx={{
                typography: "s2",
                color: "text.secondary",
                ml: "auto",
                flexShrink: 0,
              }}
            >
              {run.passRate == null ? "-" : `${Math.round(run.passRate)}%`}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </Stack>
  );
}
CompareRunPills.propTypes = {
  runs: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      ordinal: PropTypes.number,
      checkLabel: PropTypes.string,
      colorIndex: PropTypes.number,
      isBaseline: PropTypes.bool,
      agentLabel: PropTypes.string,
      environmentLabel: PropTypes.string,
      passRate: PropTypes.number,
      passed: PropTypes.number,
      measured: PropTypes.number,
      mark: PropTypes.string,
      split: PropTypes.string,
      lockedVersion: PropTypes.shape({ label: PropTypes.string }),
      trials: PropTypes.number,
    }),
  ).isRequired,
  candidates: PropTypes.array,
  canRemove: PropTypes.bool.isRequired,
  // Runs asked for different trial counts: each chip says its own.
  showTrials: PropTypes.bool,
  full: PropTypes.bool.isRequired,
  // While the comparison loads.
  disabled: PropTypes.bool,
  onRemove: PropTypes.func.isRequired,
  onAdd: PropTypes.func.isRequired,
  onMakeBaseline: PropTypes.func.isRequired,
};
