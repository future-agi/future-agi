import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import PromptDiff from "./PromptDiff";
import { evalChangeModel } from "./whyApi";

// "What changed in the eval": when the eval behind the number changed how it
// scores, the lines its new version took out of the rubric and put in, its
// judge model and its pass threshold, as the eval lane saved them. Shown on
// its own when the waterfall has no row for the change (an eval change named
// by timing holds no measured part); a cause row shows it otherwise.
export default function EvalChange({ result }) {
  const model = useMemo(() => evalChangeModel(result), [result]);
  if (!model) return null;
  return (
    <Box
      component="section"
      aria-label="What changed in the eval"
      data-testid="why-eval-change"
      sx={{ mt: 3, maxWidth: 720 }}
    >
      <PromptDiff lines={model.lines} title={model.title} kind="eval" />
    </Box>
  );
}

EvalChange.propTypes = {
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
};
