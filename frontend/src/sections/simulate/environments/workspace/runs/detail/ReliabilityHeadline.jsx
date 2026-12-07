import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

// Below this many scenarios the backend withholds the range; rates read as more
// certain than they are, so the header falls back to raw counts.
const MIN_INTERVAL_SCENARIOS = 10;

const percent = (value) => `${Math.round(value)}%`;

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
  help: PropTypes.string.isRequired,
};

function buildReliabilityStats(reliability) {
  if (reliability?.pass_hat_1 == null) return [];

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
  const scenarioNoun = (count) => `scenario${count === 1 ? "" : "s"}`;
  const stats = [];

  if (countsOnly) {
    stats.push({
      key: "reliability",
      label: "Reliability (errors excluded)",
      value: `${reliability.trials_passed} / ${reliability.trials_evaluated}`,
      help: `Pooled across conclusive trials. pass^1 is shown as a rate from ${MIN_INTERVAL_SCENARIOS} scenarios.`,
    });
  } else {
    stats.push({
      key: "pass-hat-1",
      label: "pass^1",
      value: percent(passHat1),
      help: "Average per-trial pass rate: each scenario's passed trials over its conclusive trials, averaged across scenarios.",
    });
  }

  if (passHatK != null) {
    stats.push({
      key: "pass-hat-k",
      label: `pass^${k}`,
      value: countsOnly
        ? `${passHatKPassed} / ${passHatKScenarios} ${scenarioNoun(passHatKScenarios)}`
        : `${percent(passHatK)} of ${passHatKScenarios} ${scenarioNoun(passHatKScenarios)}`,
      help: `Share of scenarios that passed all ${k} trials.${
        passHatKExcluded
          ? ` ${passHatKExcluded} ${scenarioNoun(passHatKExcluded)} with an inconclusive trial ${passHatKExcluded === 1 ? "is" : "are"} left out, so this can differ from pass^1's scenario set.`
          : ""
      }`,
    });
  }

  if (interval) {
    stats.push({
      key: "range",
      label: "95% range",
      value: `${percent(interval.low)}–${percent(interval.high)}`,
      help: `Range for pass^1 across ${interval.scenarios} scenarios. Trials of one scenario are counted together, never as independent samples.`,
    });
  } else if (countsOnly) {
    stats.push({
      key: "range",
      label: "95% range",
      value: "-",
      help: `Needs ${MIN_INTERVAL_SCENARIOS} or more scenarios with a conclusive trial; this run has ${conclusive.length}.`,
    });
  }

  if (reliability.inconclusive > 0) {
    stats.push({
      key: "inconclusive",
      label: "Inconclusive",
      value: `${reliability.inconclusive} trial${reliability.inconclusive === 1 ? "" : "s"}`,
      help: "Infra, simulator or missing-evidence results. They say nothing about the agent, so they are left out of the reliability rates.",
    });
  }

  if (reliability.excluded_not_comparable > 0) {
    stats.push({
      key: "not-comparable",
      label: "Not comparable",
      value: `${reliability.excluded_not_comparable} trial${reliability.excluded_not_comparable === 1 ? "" : "s"}`,
      help: "Did not start from the seeded records, so they cannot show whether results repeat. They are left out of pass^1, pass^k and the range.",
    });
  }

  return stats;
}

/** pass^1, pass^k and the pass^1 95% range for a finished run. */
export default function ReliabilityHeadline({
  executionId,
  enabled,
  compact = false,
}) {
  const { data: reliability } = useRunReliability(executionId, { enabled });
  if (!enabled || reliability?.pass_hat_1 == null) return null;

  const stats = buildReliabilityStats(reliability);
  if (stats.length === 0) return null;

  if (compact) {
    const tooltipContent = (
      <Stack spacing={0.75} sx={{ py: 0.25 }}>
        {stats.map((stat) => (
          <Box key={stat.key}>
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: "inherit",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {`${stat.label}: ${stat.value}`}
            </Typography>
            {stat.help && (
              <Typography
                sx={{
                  typography: "s3",
                  color: "inherit",
                  opacity: 0.85,
                }}
              >
                {stat.help}
              </Typography>
            )}
          </Box>
        ))}
      </Stack>
    );

    return (
      <Tooltip arrow title={tooltipContent}>
        <Box
          component="span"
          tabIndex={0}
          role="img"
          aria-label="Reliability details"
          data-testid="reliability-compact-trigger"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            flexShrink: 0,
            color: "text.tertiary",
            cursor: "default",
            borderRadius: 0.5,
            "&:hover": {
              color: "text.secondary",
            },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 2,
            },
          }}
        >
          <Iconify icon="solar:info-circle-linear" width={15} />
        </Box>
      </Tooltip>
    );
  }

  return (
    <Stack
      direction="row"
      spacing={2.5}
      alignItems="center"
      sx={{ flexShrink: 0, minWidth: 0 }}
    >
      {stats.map((stat) => (
        <Stat
          key={stat.key}
          label={stat.label}
          value={stat.value}
          help={stat.help}
        />
      ))}
    </Stack>
  );
}
ReliabilityHeadline.propTypes = {
  executionId: PropTypes.string,
  enabled: PropTypes.bool,
  compact: PropTypes.bool,
};
