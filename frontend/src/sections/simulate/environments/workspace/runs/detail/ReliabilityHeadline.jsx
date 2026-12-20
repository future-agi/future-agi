import PropTypes from "prop-types";
import { Stack, Tooltip, Typography } from "@mui/material";

import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

const percent = (value) => `${Math.round(value)}%`;

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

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
 * The run's one pass number, as a neutral chip beside its status: a scenario
 * passed only if every trial passed, as the runs list and Compare read it.
 */
export default function ReliabilityHeadline({ executionId, enabled }) {
  const { data: reliability } = useRunReliability(executionId, { enabled });
  const counts = reliability?.scenario_result_counts;
  if (!enabled || !counts) return null;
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
};
