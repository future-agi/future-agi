import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

// Below this many scenarios the backend withholds the range; rates read as more
// certain than they are, so the header falls back to raw counts.
const MIN_INTERVAL_SCENARIOS = 10;

const percent = (value) => `${Math.round(value)}%`;

// The pass rate's hover: every scenario count behind it, then the trials'.
function PassedHelp({ reliability }) {
  const counts = reliability.scenario_result_counts;
  const every = reliability.k ? `all ${reliability.k} trials` : "every trial";
  const rest = [
    counts.failed && `${counts.failed} failed`,
    counts.flaky && `${counts.flaky} flaky`,
    counts.not_scored && `${counts.not_scored} not scored`,
  ].filter(Boolean);
  return (
    <Stack spacing={0.25}>
      <span>{`${counts.passed ?? 0} of ${counts.scored ?? 0} passed ${every}`}</span>
      {rest.length > 0 && <span>{rest.join(" · ")}</span>}
      {reliability.trials_evaluated > 0 && (
        <span>{`${percent((reliability.trials_passed / reliability.trials_evaluated) * 100)} of conversations passed`}</span>
      )}
    </Stack>
  );
}
PassedHelp.propTypes = { reliability: PropTypes.object.isRequired };

function Stat({ label, value, help }) {
  return (
    <Tooltip arrow title={help}>
      <Box sx={{ minWidth: 0 }}>
        <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
          {label}
        </Typography>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            fontWeight: 500,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {value}
        </Typography>
      </Box>
    </Tooltip>
  );
}
Stat.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  help: PropTypes.node.isRequired,
};

/** pass^1, pass^k and the pass^1 95% range for a finished run. */
export default function ReliabilityHeadline({ executionId, enabled }) {
  const { data: reliability } = useRunReliability(executionId, { enabled });
  if (!enabled || reliability?.pass_hat_1 == null) return null;

  const {
    k,
    pass_hat_1: passHat1,
    pass_hat_k: passHatK,
    pass_hat_k_scenarios: passHatKScenarios,
    pass_hat_k_passed: passHatKPassed,
    pass_hat_k_excluded: passHatKExcluded,
  } = reliability;
  const conclusive = (reliability.rows ?? []).filter((row) => row.evaluated);
  const interval = reliability.pass_rate_interval;
  const countsOnly = conclusive.length < MIN_INTERVAL_SCENARIOS;
  const scenarioNoun = (n) => `scenario${n === 1 ? "" : "s"}`;

  return (
    <Stack
      direction="row"
      spacing={2.5}
      alignItems="center"
      sx={{ flexShrink: 0, minWidth: 0 }}
    >
      {/* A scenario passed only if every trial passed: the number the runs
          list and Compare show too. */}
      {reliability.scenario_result_counts &&
        reliability.scenario_pass_rate != null && (
          <Stat
            label="Passed"
            value={percent(reliability.scenario_pass_rate)}
            help={<PassedHelp reliability={reliability} />}
          />
        )}
      {/* Too few scenarios for a rate: show the pooled trial count, labelled
          as reliability, rather than a scenario average it would not match.
          It leaves errors out, so it is never read as the run's pass rate. */}
      {countsOnly ? (
        <Stat
          label="Reliability (errors excluded)"
          value={`${reliability.trials_passed} / ${reliability.trials_evaluated}`}
          help={`Pooled across conclusive trials. pass^1 is shown as a rate from ${MIN_INTERVAL_SCENARIOS} scenarios.`}
        />
      ) : (
        <Stat
          label="pass^1"
          value={percent(passHat1)}
          help="Average per-trial pass rate: each scenario's passed trials over its conclusive trials, averaged across scenarios."
        />
      )}
      {/* pass^k covers fewer scenarios than pass^1 when some had an
          inconclusive trial, so it always names its own denominator. */}
      {passHatK != null && (
        <Stat
          label={`pass^${k}`}
          value={
            countsOnly
              ? `${passHatKPassed} / ${passHatKScenarios} ${scenarioNoun(passHatKScenarios)}`
              : `${percent(passHatK)} of ${passHatKScenarios} ${scenarioNoun(passHatKScenarios)}`
          }
          help={`Share of scenarios that passed all ${k} trials.${
            passHatKExcluded
              ? ` ${passHatKExcluded} ${scenarioNoun(passHatKExcluded)} with an inconclusive trial ${passHatKExcluded === 1 ? "is" : "are"} left out, so this can differ from pass^1's scenario set.`
              : ""
          }`}
        />
      )}
      {interval ? (
        <Stat
          label="95% range"
          value={`${percent(interval.low)}–${percent(interval.high)}`}
          help={`Range for pass^1 across ${interval.scenarios} scenarios. Trials of one scenario are counted together, never as independent samples.`}
        />
      ) : (
        countsOnly && (
          <Stat
            label="95% range"
            value="-"
            help={`Needs ${MIN_INTERVAL_SCENARIOS} or more scenarios with a conclusive trial; this run has ${conclusive.length}.`}
          />
        )
      )}
      {reliability.inconclusive > 0 && (
        <Stat
          label="Inconclusive"
          value={`${reliability.inconclusive} trial${reliability.inconclusive === 1 ? "" : "s"}`}
          help="Infra, simulator or missing-evidence results. They say nothing about the agent, so they are left out of the reliability rates."
        />
      )}
      {reliability.excluded_not_comparable > 0 && (
        <Stat
          label="Not comparable"
          value={`${reliability.excluded_not_comparable} trial${reliability.excluded_not_comparable === 1 ? "" : "s"}`}
          help="Did not start from the seeded records, so they cannot show whether results repeat. They are left out of pass^1, pass^k and the range."
        />
      )}
    </Stack>
  );
}
ReliabilityHeadline.propTypes = {
  executionId: PropTypes.string,
  enabled: PropTypes.bool,
};
