import PropTypes from "prop-types";
import {
  Box,
  Collapse,
  Stack,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { useScenarioRuns } from "src/api/simulate-environments/scenariosHooks";

import { SCENARIO_RESULT_META } from "../runs/runs.constants";
import { runOutcome } from "../runs/detail/trace/traceTable.constants";

function RunRow({ run, href }) {
  const result = SCENARIO_RESULT_META[run.result];
  return (
    <Box
      className="sr"
      sx={{
        display: "grid",
        gridTemplateColumns: "124px minmax(0, 1fr) auto",
        alignItems: "center",
        columnGap: 2,
        px: 1.5,
        py: 1,
      }}
    >
      <Typography noWrap sx={{ typography: "s1", color: "text.subtitle" }}>
        {run.name}
      </Typography>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        {run.trials.map((trial) => {
          const outcome = runOutcome(trial.outcome).label;
          return (
            <Tooltip
              key={trial.trial_index}
              arrow
              title={`Trial ${trial.trial_index} · ${outcome}. Open its call`}
            >
              <Box
                component={RouterLink}
                href={`${href}?rowId=${encodeURIComponent(trial.call_execution_id)}`}
                aria-label={`${run.name}, trial ${trial.trial_index}, ${outcome}`}
                sx={{
                  width: 10,
                  height: 10,
                  borderRadius: "50%",
                  bgcolor: `status.${runOutcome(trial.outcome).role}.solid`,
                  "&:hover, &:focus-visible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                    outlineOffset: 1,
                  },
                }}
              />
            </Tooltip>
          );
        })}
      </Stack>
      <Typography
        noWrap
        sx={{
          typography: "s1",
          color: "text.secondary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {`${run.trials_passed} of ${run.trials.length} passed${result ? ` · ${result.label}` : ""}`}
      </Typography>
    </Box>
  );
}
RunRow.propTypes = { run: PropTypes.object.isRequired, href: PropTypes.string };

/**
 * The scenario's trials, run by run, newest first: one dot per trial, each
 * opening that trial's call. Only when some run gave it more than one trial.
 */
export default function ScenarioTrialsByRun({
  envId,
  runTestId,
  scenarioKey,
  headSx,
}) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const { data } = useScenarioRuns(envId, scenarioKey, {
    enabled: Boolean(runTestId),
  });
  const runs = (data?.runs ?? []).filter((run) => run.trials?.length);
  const show = runs.some((run) => run.trials.length > 1);

  return (
    <Collapse in={show} timeout={reduceMotion ? 0 : "auto"} unmountOnExit>
      <Box>
        <Typography sx={headSx}>Trials by run</Typography>
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            "& > .sr + .sr": { borderTop: "1px solid", borderColor: "divider" },
          }}
        >
          {runs.map((run) => (
            <RunRow
              key={run.run_id}
              run={run}
              href={paths.dashboard.simulate.environments.execution(
                envId,
                runTestId,
                run.run_id,
              )}
            />
          ))}
        </Box>
      </Box>
    </Collapse>
  );
}
ScenarioTrialsByRun.propTypes = {
  envId: PropTypes.string,
  // Every run of the environment sits under it; without one there is nothing to open.
  runTestId: PropTypes.string,
  scenarioKey: PropTypes.string,
  headSx: PropTypes.object,
};
