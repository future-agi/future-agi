import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Stack } from "@mui/material";
import PromptDiff from "./PromptDiff";
import { RescoreFindings } from "./Rescore";
import RescoreExample from "./RescoreExample";
import { rescoreModel } from "./whyRescore";
import { evalChangeModel } from "./whyApi";

// "What changed in the eval": when the eval behind the number changed how it
// scores, the lines its new version took out of the rubric and put in, its
// judge model and its pass threshold, as the eval lane saved them, then the
// same sessions re-scored both ways once a re-score ran, with one run the new
// version failed and the old one passed as the example. The diff shows here
// when the waterfall has no row for the change (an eval change named by
// timing holds no measured part); a cause row shows it otherwise.
export default function EvalChange({ explanation }) {
  const result = explanation?.result;
  const model = useMemo(() => evalChangeModel(result), [result]);
  const rescored = rescoreModel(explanation);
  if (!model && !rescored) return null;
  return (
    <Stack
      component="section"
      aria-label="What changed in the eval"
      data-testid="why-eval-change"
      gap={2}
      sx={{ mt: 3, maxWidth: 720 }}
    >
      {model && (
        <PromptDiff lines={model.lines} title={model.title} kind="eval" />
      )}
      {rescored && <RescoreFindings model={rescored} />}
      {rescored?.example && (
        <RescoreExample
          model={rescored}
          projectId={explanation?.project_id ?? undefined}
          rubric={Boolean(model)}
        />
      )}
    </Stack>
  );
}

EvalChange.propTypes = {
  /** The explanation: its snapshot (`result`) and its re-score. */
  explanation: PropTypes.object,
};
