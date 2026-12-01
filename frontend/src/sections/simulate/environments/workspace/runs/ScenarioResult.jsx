import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";

import { SCENARIO_RESULT_META } from "./runs.constants";

/**
 * A scenario's result across its trials as a coloured word: "Passed",
 * "Flaky 2/3" (the count only on flaky), "Failed", or with `showCause` the
 * failure's cause in place of "Failed". Renders nothing for an unknown result.
 */
export default function ScenarioResult({
  result,
  trialsPassed = null,
  trialsRun = null,
  cause = null,
  showCause = false,
}) {
  const meta = SCENARIO_RESULT_META[result];
  if (!meta) return null;
  const label = showCause && result === "failed" && cause ? cause : meta.label;
  const count =
    result === "flaky" && trialsRun > 1 ? `${trialsPassed}/${trialsRun}` : null;
  return (
    <Stack
      direction="row"
      alignItems="baseline"
      spacing={0.5}
      sx={{ minWidth: 0 }}
    >
      <Typography
        noWrap
        title={label}
        sx={{
          typography: "s2",
          fontWeight: "fontWeightMedium",
          color: `status.${meta.role}.fg`,
        }}
      >
        {label}
      </Typography>
      {count && (
        <Typography
          component="span"
          sx={{
            typography: "s3",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {count}
        </Typography>
      )}
    </Stack>
  );
}
ScenarioResult.propTypes = {
  result: PropTypes.string,
  trialsPassed: PropTypes.number,
  trialsRun: PropTypes.number,
  cause: PropTypes.string,
  showCause: PropTypes.bool,
};
