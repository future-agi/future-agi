import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

// Below this many scenarios the backend withholds the range; rates read as more
// certain than they are, so the compact tooltip falls back to raw counts.
const MIN_INTERVAL_SCENARIOS = 10;

const percent = (value) => `${Math.round(value)}%`;

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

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
      value: plural(reliability.inconclusive, "trial"),
      help: "Infra, simulator or missing-evidence results. They say nothing about the agent, so they are left out of the reliability rates.",
    });
  }

  if (reliability.excluded_not_comparable > 0) {
    stats.push({
      key: "not-comparable",
      label: "Not comparable",
      value: plural(reliability.excluded_not_comparable, "trial"),
      help: "Did not start from the seeded records, so they cannot show whether results repeat. They are left out of pass^1, pass^k and the range.",
    });
  }

  return stats;
}

// The pass rate's hover: the counts behind it, the conversations', then the
// reliability figures (pass^1, pass^k, the range) and what they leave out.
function PassedHelp({ reliability }) {
  const counts = reliability.scenario_result_counts;
  // The server can leave `k` null and send the trial count as `trials`.
  const k = reliability.k ?? reliability.trials ?? 1;
  const interval = reliability.pass_rate_interval;
  const figures = [
    reliability.pass_hat_1 != null &&
      `pass^1 ${percent(reliability.pass_hat_1)}`,
    k > 1 &&
      reliability.pass_hat_k != null &&
      `pass^${k} ${percent(reliability.pass_hat_k)}`,
    interval &&
      `95% range ${percent(interval.low)} to ${percent(interval.high)}`,
  ].filter(Boolean);
  const left = [
    reliability.inconclusive > 0 &&
      `${plural(reliability.inconclusive, "trial")} inconclusive`,
    reliability.excluded_not_comparable > 0 &&
      `${plural(reliability.excluded_not_comparable, "trial")} not comparable`,
  ].filter(Boolean);
  const rest = [
    k > 1 && counts.failed && `${counts.failed} failed`,
    counts.flaky && `${counts.flaky} flaky`,
    counts.not_scored && `${counts.not_scored} not scored`,
  ].filter(Boolean);
  return (
    <Stack spacing={0.25}>
      <span>
        {k > 1
          ? `${counts.passed ?? 0} of ${counts.scored ?? 0} passed all ${k} trials`
          : `${counts.passed ?? 0} passed · ${counts.failed ?? 0} failed of ${counts.scored ?? 0} scored`}
      </span>
      {rest.length > 0 && <span>{rest.join(" · ")}</span>}
      {k > 1 &&
        reliability.trials_evaluated > 0 &&
        reliability.trials_passed != null && (
          <span>{`${percent((reliability.trials_passed / reliability.trials_evaluated) * 100)} of conversations passed`}</span>
        )}
      {figures.length > 0 && <span>{figures.join(" · ")}</span>}
      {left.length > 0 && (
        <span>{`Left out of these: ${left.join(" · ")}`}</span>
      )}
    </Stack>
  );
}
PassedHelp.propTypes = { reliability: PropTypes.object.isRequired };

/**
 * The run's pass summary and reliability details: a neutral pass-rate chip by
 * default, or a compact info-circle tooltip trigger inside Live View's header.
 */
export default function ReliabilityHeadline({
  executionId,
  enabled,
  compact = false,
}) {
  const { data: reliability } = useRunReliability(executionId, { enabled });
  if (!enabled || !reliability) return null;

  if (compact) {
    const stats = buildReliabilityStats(reliability);
    if (stats.length === 0) return null;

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

  const counts = reliability.scenario_result_counts;
  if (!counts) return null;
  const scored = counts.scored > 0 && reliability.scenario_pass_rate != null;
  const cause = !scored ? reliability.not_scored_cause : null;
  const hasHelp = scored || Boolean(cause);

  return (
    <Tooltip
      arrow
      title={scored ? <PassedHelp reliability={reliability} /> : cause || ""}
      disableHoverListener={!hasHelp}
      disableFocusListener={!hasHelp}
    >
      <Typography
        noWrap
        tabIndex={hasHelp ? 0 : undefined}
        sx={{
          px: 0.75,
          height: 22,
          display: "inline-flex",
          alignItems: "center",
          flexShrink: 0,
          borderRadius: 0.5,
          border: "1px solid",
          borderColor: "divider",
          typography: "s3",
          fontWeight: "fontWeightSemiBold",
          color: "text.primary",
          fontVariantNumeric: "tabular-nums",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 2,
          },
        }}
      >
        {scored
          ? `${percent(reliability.scenario_pass_rate)} passed`
          : "Nothing scored"}
      </Typography>
    </Tooltip>
  );
}
ReliabilityHeadline.propTypes = {
  executionId: PropTypes.string,
  enabled: PropTypes.bool,
  compact: PropTypes.bool,
};
