import React, { useState } from "react";
import PropTypes from "prop-types";
import { useSnackbar } from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Stack, Tooltip, Typography } from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import JudgeComparison from "./JudgeComparison";
import { scoreErrorOf, useRefreshAgreement } from "./alignmentApi";
import {
  checkedOnOf,
  splitParams,
  testLeaksLeft,
  testLeaksLeftOut,
  writtenRows,
} from "./trainingSetExport";

/** Every row of the check has an answer, and at least one a score. */
const isChecked = (compare) =>
  Boolean(
    compare &&
      compare.coverage.scored > 0 &&
      !compare.coverage.running &&
      !compare.coverage.missing,
  );

/**
 * Check a tuned judge: the tuned model scores the test rows the files hold
 * out, beside the current judge's stored scores on them. Only then can it
 * become the evaluator's judge, and the version keeps the check it passed.
 */
const TunedJudgeCheck = ({
  templateId,
  templateName,
  report,
  shares,
  plan,
}) => {
  const queryClient = useQueryClient();
  const refreshAgreement = useRefreshAgreement();
  const { enqueueSnackbar } = useSnackbar();
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(null);
  const [saveError, setSaveError] = useState(null);
  const testRows = writtenRows(plan, "test");
  const leaks = testLeaksLeft(plan);

  const saveAsJudge = async (compare) => {
    setSaving(true);
    setSaveError(null);
    const model = compare.judge_model;
    try {
      const { data } = await axios.post(
        endpoints.develop.eval.createEvalVersion(templateId),
        {
          model,
          config_snapshot: { model, checked_on: checkedOnOf(compare, shares) },
        },
      );
      const version = data?.result?.version_number;
      setSaved({ model, version });
      queryClient.invalidateQueries({ queryKey: ["evals", "versions"] });
      // The Details tab must not keep, and save back, the old judge.
      queryClient.invalidateQueries({
        queryKey: ["evals", "detail", templateId],
      });
      refreshAgreement();
      enqueueSnackbar(`${templateName} v${version} judges with ${model}`, {
        variant: "success",
      });
    } catch (e) {
      setSaveError(scoreErrorOf(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Stack gap={1} data-testid="w7-tuned-check">
      <Typography typography="s1" fontWeight={600}>
        Check a tuned judge
      </Typography>
      <Typography typography="s3" color="text.secondary">
        Score the {testRows} test rows with the tuned model and compare it with
        the current judge&apos;s stored scores on them.
        {leaks
          ? ` ${leaks} of them ${leaks === 1 ? "has" : "have"} the same input as a train row, so the tuned model may have seen the answer.`
          : ""}
      </Typography>
      <JudgeComparison
        templateId={templateId}
        report={report}
        rows={testRows}
        kind="test"
        params={{
          ...splitParams(shares),
          split: "test",
          // Rows the file leaves out are left out of the check too.
          leave_out_leaked: testLeaksLeftOut(plan),
        }}
        runLabel="Check on test rows"
        testId="w7-tuned"
      >
        {(compare) => {
          if (!report.editable)
            return (
              <Typography typography="s3" color="text.secondary">
                {templateName} is built in and has no versions of its own. To
                judge with the tuned model, choose it when you add{" "}
                {templateName} to a dataset.
              </Typography>
            );
          // A new version would judge by other instructions than were checked.
          if (report.instructions_current === false)
            return (
              <Typography typography="s3" color="text.secondary">
                The instructions of {templateName} changed after this evaluation
                was added to the dataset, so this check is not about its current
                version. Add {templateName} to the dataset again, run it, and
                check there.
              </Typography>
            );
          return (
            <Tooltip
              title={
                isChecked(compare) ? "" : "Score the test rows with it first"
              }
            >
              <span>
                <Button
                  size="small"
                  variant="outlined"
                  disabled={
                    !isChecked(compare) ||
                    saving ||
                    saved?.model === compare.judge_model
                  }
                  onClick={() => saveAsJudge(compare)}
                  data-testid="w7-tuned-use"
                >
                  Use as this evaluator&apos;s judge
                </Button>
              </span>
            </Tooltip>
          );
        }}
      </JudgeComparison>
      {saved ? (
        <Typography typography="s2" data-testid="w7-tuned-saved">
          {templateName} v{saved.version} judges with {saved.model}. Evaluations
          that are already on a dataset keep the judge they were added with.
        </Typography>
      ) : null}
      {saveError ? <Alert severity="error">{saveError}</Alert> : null}
    </Stack>
  );
};

TunedJudgeCheck.propTypes = {
  templateId: PropTypes.string.isRequired,
  templateName: PropTypes.string,
  report: PropTypes.object.isRequired,
  shares: PropTypes.object.isRequired,
  plan: PropTypes.object.isRequired,
};

export default TunedJudgeCheck;
