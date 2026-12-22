// "eval-result" run-output renderer: one evaluator's {output, reason, passed}
// as a table cell. The served `passed` colours it (null stays neutral); the
// reason shows on hover. Any other value keeps the default view.
import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import { evalResultOf } from "./evalResult";

const TONE = {
  true: { bgcolor: "status.success.bg", color: "status.success.fg" },
  false: { bgcolor: "status.danger.bg", color: "status.danger.fg" },
};

const outputText = (output, passed) => {
  if (output === null || output === undefined) return "No output";
  if (typeof output === "boolean") {
    if (passed === true) return "Pass";
    if (passed === false) return "Fail";
    return String(output);
  }
  if (typeof output === "number") return `${Math.round(output * 100)}%`;
  if (typeof output === "string") return output;
  try {
    return JSON.stringify(output);
  } catch {
    return String(output);
  }
};

export default function EvalResultRenderer({ value, Default }) {
  const result = evalResultOf(value);
  if (!result) return <Default value={value} />;
  const tone = TONE[String(result.passed)];
  const reason =
    typeof result.reason === "string" && result.reason ? result.reason : "";
  return (
    <CustomTooltip show={!!reason} title={reason} size="small" arrow>
      <Box
        data-testid="eval-result"
        data-passed={String(result.passed)}
        sx={{
          height: "100%",
          minHeight: 48,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          px: 1,
          bgcolor: tone?.bgcolor,
        }}
      >
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color={tone?.color ?? "text.primary"}
        >
          {outputText(result.output, result.passed)}
        </Typography>
      </Box>
    </CustomTooltip>
  );
}

EvalResultRenderer.propTypes = {
  value: PropTypes.any,
  Default: PropTypes.elementType.isRequired,
};
