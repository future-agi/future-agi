import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import { scoreErrorOf, useAgreement } from "./alignmentApi";
import TunedJudgeCheck from "./TunedJudgeCheck";
import {
  TRAIN_DONE,
  leakActionsOf,
  sharesReason,
  splitParams,
  trainingFilesOf,
  trainingLines,
  trainingPlanOf,
} from "./trainingSetExport";

const tabular = { fontVariantNumeric: "tabular-nums" };
const EMPTY = { train: "", validation: "", test: "", seed: "" };

const download = (file) => {
  const url = URL.createObjectURL(new Blob([file.data], { type: file.mime }));
  const a = document.createElement("a");
  a.href = url;
  a.download = file.name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};

/**
 * Train a smaller judge (W7-2, owner decision 2: export, no trainer): the
 * labelled rows split into train / validation / test files, then the held-out
 * check of a tuned judge on the test rows before it is used.
 */
const TrainJudgePanel = ({ templateId, templateName, report }) => {
  const [form, setForm] = useState(EMPTY);
  const [shares, setShares] = useState(null);
  const [downloaded, setDownloaded] = useState(false);
  const [leaveOut, setLeaveOut] = useState({});
  const reason = sharesReason(form);
  const prepared = useAgreement(
    templateId,
    {
      source: report.source_key,
      ...splitParams(shares),
      include: "training",
    },
    { enabled: Boolean(shares) },
  );
  const training = shares ? prepared.data?.training ?? null : null;
  const plan = training ? trainingPlanOf(training, leaveOut) : null;
  const files = plan ? trainingFilesOf(training, plan) : [];
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));

  // An evaluator that reads no judge model has no judge to train.
  if (!report.judge_model) return null;
  return (
    <Section
      variant="panel"
      title="Train a smaller judge"
      data-testid="w7-train"
    >
      <Stack gap={1.5}>
        <Typography typography="s3" color="text.secondary">
          Export these labelled rows as OpenAI fine-tuning JSONL: the
          judge&apos;s instructions and inputs, and the reviewers&apos; verdict
          with why. The files hold content of your dataset. Tune a model with
          your provider, then check it here on the test rows before it judges
          anything.
        </Typography>
        <Stack direction="row" gap={1} alignItems="flex-end" flexWrap="wrap">
          {[
            ["train", "Train %"],
            ["validation", "Validation %"],
            ["test", "Test %"],
            ["seed", "Seed"],
          ].map(([k, label]) => (
            <TextField
              key={k}
              size="small"
              label={label}
              value={form[k]}
              onChange={set(k)}
              sx={{ width: 110 }}
              inputProps={{ "data-testid": `w7-train-${k}` }}
            />
          ))}
          <Tooltip title={reason ?? ""}>
            <span>
              <Button
                size="small"
                variant="outlined"
                disabled={Boolean(reason) || prepared.isFetching}
                onClick={() => {
                  setShares({ ...form });
                  setLeaveOut({});
                  setDownloaded(false);
                }}
                data-testid="w7-train-prepare"
              >
                Prepare files
              </Button>
            </span>
          </Tooltip>
        </Stack>
        {reason ? (
          <Typography typography="s3" color="text.secondary">
            {reason}
          </Typography>
        ) : null}
        {prepared.isError ? (
          <Alert severity="error" data-testid="w7-train-error">
            {scoreErrorOf(prepared.error)}
          </Alert>
        ) : null}
        {plan ? (
          <Stack gap={0.75} data-testid="w7-train-plan">
            {trainingLines(plan).map((l) => (
              <Typography key={l} typography="s2" sx={tabular}>
                {l}
              </Typography>
            ))}
            {leakActionsOf(plan).map((a) => (
              <Button
                key={a.key}
                size="small"
                onClick={() => setLeaveOut((o) => ({ ...o, [a.key]: true }))}
                sx={{ alignSelf: "flex-start" }}
                data-testid={`w7-train-leave-out-${a.key}`}
              >
                {a.label}
              </Button>
            ))}
            <Typography typography="s3" color="text.secondary">
              System message: the eval&apos;s{" "}
              {training.instructions_from === "prompt"
                ? "prompt"
                : "description"}{" "}
              (“{training.instructions}”). Split seeded with {training.seed},
              stratified by the reviewers&apos; verdicts.
            </Typography>
            <Stack direction="row" gap={1} flexWrap="wrap">
              {files.map((f) => (
                <Button
                  key={f.key}
                  size="small"
                  variant="outlined"
                  onClick={() => {
                    download(f);
                    setDownloaded(true);
                  }}
                  data-testid={`w7-train-file-${f.key}`}
                >
                  {f.name} · {f.lines} lines
                </Button>
              ))}
            </Stack>
            {downloaded ? (
              <Typography typography="s2" data-testid="w7-train-done">
                {TRAIN_DONE}
              </Typography>
            ) : null}
          </Stack>
        ) : null}
        {plan ? (
          // Other files have other test rows: the check is then owed again.
          <TunedJudgeCheck
            key={JSON.stringify([shares, leaveOut])}
            templateId={templateId}
            templateName={templateName}
            report={report}
            shares={shares}
            plan={plan}
          />
        ) : null}
      </Stack>
    </Section>
  );
};

TrainJudgePanel.propTypes = {
  templateId: PropTypes.string.isRequired,
  templateName: PropTypes.string,
  report: PropTypes.object.isRequired,
};

export default TrainJudgePanel;
