import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import ModelSelector from "src/sections/evals/components/ModelSelector";
import { DecisionJudgesContext } from "src/sections/common/DecisionJudges/DecisionJudgesContext";
import CompareScores from "./CompareScores";
import { scoreJudgeConfirm } from "./agreementModel";
import {
  scoreErrorOf,
  useAgreement,
  useCustomPrices,
  useScoreJudge,
} from "./alignmentApi";

/**
 * Pick another model and see how it agrees with the reviewers. Reading the
 * scores the dataset already has costs nothing. Rows without one are scored
 * only after the confirm, as an evaluation on the dataset, so they are
 * checked, charged and kept like any other run. `params` narrows the rows (a
 * training split); `children(compare)` renders what may follow a full one.
 */
const JudgeComparison = ({
  templateId,
  report,
  rows,
  kind,
  params,
  runLabel,
  testId,
  children,
}) => {
  const [model, setModel] = useState("");
  const [compareModel, setCompareModel] = useState(null);
  // The rows a confirmed scoring sends: `{n, rescore}` while it is asked.
  const [confirm, setConfirm] = useState(null);
  const { customPrices, refresh: refreshPrices } = useCustomPrices();
  const compared = useAgreement(
    templateId,
    {
      source: report.source_key,
      compare_judge_model: compareModel,
      ...params,
    },
    { enabled: Boolean(compareModel) },
  );
  const scoring = useScoreJudge(templateId);
  const compare = compareModel ? compared.data?.report?.compare ?? null : null;
  const { total = 0, scored = 0, running = 0 } = compare?.coverage ?? {};
  const owed = total - scored - running;
  const busy = scoring.isPending || running > 0;
  const same = Boolean(model) && model === report.judge_model;
  const ask = async (next) => {
    await refreshPrices();
    setConfirm(next);
  };
  return (
    <Stack gap={1}>
      <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
        <Box sx={{ minWidth: 200 }}>
          <DecisionJudgesContext.Provider value>
            <ModelSelector
              model={model}
              onModelChange={(m) =>
                setModel(typeof m === "string" ? m : m?.value ?? "")
              }
              showMode={false}
              showPlus={false}
              hideDatasetContextToggle
            />
          </DecisionJudgesContext.Provider>
        </Box>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!model || same || !rows || compared.isFetching}
          onClick={() => {
            scoring.reset();
            setCompareModel(model);
          }}
          data-testid={`${testId}-run`}
        >
          {runLabel}
        </Button>
      </Stack>
      {same ? (
        <Typography typography="s3" color="text.secondary">
          {model} is the judge this evaluation uses. Choose another one.
        </Typography>
      ) : null}
      {compared.isError ? (
        <Alert severity="error">{scoreErrorOf(compared.error)}</Alert>
      ) : null}
      {compare ? (
        <>
          <CompareScores compare={compare} source={report.source} kind={kind} />
          <Stack direction="row" gap={1} flexWrap="wrap">
            {owed > 0 ? (
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={busy}
                onClick={() => ask({ n: owed, rescore: false })}
                data-testid={`${testId}-score`}
              >
                {`Score ${owed} ${owed === 1 ? "row" : "rows"} with ${compareModel}`}
              </Button>
            ) : null}
            {scored > 0 ? (
              <Button
                size="small"
                variant="outlined"
                disabled={busy}
                onClick={() => ask({ n: total, rescore: true })}
                data-testid={`${testId}-rescore`}
              >
                Score all rows again
              </Button>
            ) : null}
          </Stack>
        </>
      ) : null}
      {scoring.isError ? (
        <Alert severity="error" data-testid={`${testId}-error`}>
          {scoreErrorOf(scoring.error)}
        </Alert>
      ) : null}
      {children?.(compare)}
      <ClosableDialog open={Boolean(confirm)} onClose={() => setConfirm(null)}>
        <DialogTitle>Score with another judge</DialogTitle>
        <DialogContent>
          <Typography typography="s1" data-testid={`${testId}-confirm`}>
            {confirm
              ? scoreJudgeConfirm(confirm.n, compareModel, {
                  kind,
                  datasetName: report.source?.dataset_name,
                  customPrices,
                })
              : ""}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirm(null)}>Cancel</Button>
          <Button
            variant="contained"
            color="primary"
            onClick={() => {
              const { rescore } = confirm;
              setConfirm(null);
              scoring.mutate({
                source: report.source_key,
                compare_judge_model: compareModel,
                rescore,
                ...params,
              });
            }}
            data-testid={`${testId}-confirm-go`}
          >
            Score
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Stack>
  );
};

JudgeComparison.propTypes = {
  templateId: PropTypes.string.isRequired,
  report: PropTypes.object.isRequired,
  rows: PropTypes.number.isRequired,
  kind: PropTypes.string,
  params: PropTypes.object,
  runLabel: PropTypes.string.isRequired,
  testId: PropTypes.string.isRequired,
  children: PropTypes.func,
};

export default JudgeComparison;
