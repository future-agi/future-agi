import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  CircularProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation } from "@tanstack/react-query";
import { useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import { fToNowStrict } from "src/utils/format-time";
import { getRunStatus } from "src/sections/common/Runs/runStatus";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { createUploadedResultsRun } from "src/sections/develop-detail/_compat/api/develop/external-runs";
import RunCardShell from "./RunCardShell";
import { useExperimentForm } from "./ExperimentFormContext";
import { PROMPT_CONFIG_TYPE } from "./constants";
import { UPLOAD_LINE_FORMAT } from "./sdkRunner";
import { parseUploadedResults } from "./uploadResultsModel";

/**
 * L7b G2 (legacy:r2-run-cards): a kept run's name is what it ran as, shown
 * as text (an existing run is never renamed into a "Re-run"); a new card
 * takes a name.
 */
const RunNameField = ({
  control,
  fieldPrefix,
  kept,
  placeholder,
  required,
}) => {
  const runName = useWatch({ control, name: `${fieldPrefix}.runName` });
  if (kept)
    return (
      <Box sx={{ pt: 0.25 }}>
        <Typography typography="s3" color="text.secondary">
          Run name
        </Typography>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          data-testid="kept-run-name"
        >
          {runName || "—"}
        </Typography>
      </Box>
    );
  return (
    <FormTextFieldV2
      control={control}
      fieldName={`${fieldPrefix}.runName`}
      label="Run name"
      placeholder={placeholder}
      size="small"
      fullWidth
      required={required}
      sx={{ bgcolor: "background.paper" }}
    />
  );
};

RunNameField.propTypes = {
  control: PropTypes.object.isRequired,
  fieldPrefix: PropTypes.string.isRequired,
  kept: PropTypes.bool,
  placeholder: PropTypes.string,
  required: PropTypes.bool,
};

/**
 * From code (SDK / CI) run, kept when an experiment is edited: your code
 * ran each example and uploaded one result per example and trial. dataset integration
 * FE-0: no upload snippet or generated script (a copy never carries this
 * card; FE-1 prints the real SDK command).
 */
const FromCodeCard = ({
  control,
  fieldPrefix,
  letters = [],
  onRemove,
  showErrors = false,
  error,
}) => {
  const { runsById } = useExperimentForm();
  const runId = useWatch({ control, name: `${fieldPrefix}.runId` });
  const readOnly = useWatch({ control, name: `${fieldPrefix}.readOnly` });
  const run = runId ? runsById?.[runId] : null;
  const status = run ? getRunStatus(run) : null;
  return (
    <RunCardShell
      icon={
        <Iconify
          icon="solar:code-linear"
          width={16}
          sx={{ color: "text.secondary" }}
        />
      }
      letters={letters}
      title={readOnly ? run?.name ?? "Kept run" : "From code"}
      typeLabel={readOnly ? "Kept as it ran" : "SDK / CI"}
      onRemove={readOnly ? undefined : onRemove}
      error={showErrors ? error : null}
    >
      <Box sx={{ display: "flex", gap: 1.5, alignItems: "flex-start" }}>
        <Box sx={{ width: 260, flexShrink: 0 }}>
          <RunNameField
            control={control}
            fieldPrefix={fieldPrefix}
            kept={Boolean(runId)}
            placeholder="my-agent@main"
            required
          />
        </Box>
        <Typography typography="s2" color="text.secondary" sx={{ pt: 0.5 }}>
          {readOnly
            ? "This run is kept with its results; it cannot be changed here."
            : "Your code ran each example and uploaded the output; evaluations scored each upload here."}
        </Typography>
      </Box>
      {run ? (
        <Typography typography="s2" color="text.secondary">
          {run.label} · {status.label} · {run.progress?.done ?? 0}/
          {run.progress?.total ?? 0}
          {run.created_at ? ` · created ${fToNowStrict(run.created_at)}` : ""}
        </Typography>
      ) : null}
    </RunCardShell>
  );
};

FromCodeCard.propTypes = {
  control: PropTypes.object.isRequired,
  fieldPrefix: PropTypes.string.isRequired,
  letters: PropTypes.arrayOf(PropTypes.string),
  onRemove: PropTypes.func,
  showErrors: PropTypes.bool,
  error: PropTypes.string,
  trials: PropTypes.number,
};

/**
 * My code run (R2-SPEC §5.3.3), kept when an experiment is edited: your
 * code ran each row on your side and uploaded the results. dataset integration FE-0:
 * no mode toggle, generated runner text or traces switch (a copy never
 * carries this card; FE-1 prints the real SDK command).
 */
const MyCodeCard = ({
  control,
  fieldPrefix,
  letters = [],
  onRemove,
  showErrors = false,
  error,
}) => {
  const { runsById } = useExperimentForm();
  const runId = useWatch({ control, name: `${fieldPrefix}.runId` });
  const run = runId ? runsById?.[runId] : null;
  const status = run ? getRunStatus(run) : null;
  return (
    <RunCardShell
      icon={
        <Iconify
          icon="solar:code-linear"
          width={16}
          sx={{ color: "text.secondary" }}
        />
      }
      letters={letters}
      title="My code"
      // options-truth L1 C11: no Preview word on the SDK mode.
      onRemove={onRemove}
      error={showErrors ? error : null}
    >
      <Box sx={{ display: "flex", gap: 1.5, alignItems: "flex-start" }}>
        <Box sx={{ width: 260, flexShrink: 0 }}>
          <RunNameField
            control={control}
            fieldPrefix={fieldPrefix}
            kept={Boolean(runId)}
            placeholder="LangGraph support agent"
          />
        </Box>
        <Typography typography="s2" color="text.secondary" sx={{ pt: 0.5 }}>
          Your code ran each row on your side and uploaded the results with
          their trace ids.
        </Typography>
      </Box>
      {run ? (
        <Typography typography="s2" color="text.secondary">
          {run.label} · {status.label} · {run.progress?.done ?? 0}/
          {run.progress?.total ?? 0}
          {run.created_at ? ` · created ${fToNowStrict(run.created_at)}` : ""}
        </Typography>
      ) : null}
    </RunCardShell>
  );
};

MyCodeCard.propTypes = {
  control: PropTypes.object.isRequired,
  fieldPrefix: PropTypes.string.isRequired,
  letters: PropTypes.arrayOf(PropTypes.string),
  onRemove: PropTypes.func,
  showErrors: PropTypes.bool,
  error: PropTypes.string,
};

/**
 * Upload results run card: parses JSONL or JSON results, creates a pinned
 * external run (POST /model-hub/experiment-runs/) and uploads result batches
 * (POST /model-hub/experiment-runs/{id}/results/).
 */
const UploadResultsCard = ({
  control,
  fieldPrefix,
  letters = [],
  onRemove,
  showErrors = false,
  error,
}) => {
  const { rows = [], savedVersions = [], versions = [] } = useExperimentForm();
  const runName = useWatch({ control, name: `${fieldPrefix}.runName` });
  const watchedVersionId = useWatch({ control, name: "datasetVersionId" });
  const evals = useWatch({ control, name: "userEvalMetrics" });
  const evaluatorMetricIds = (evals ?? []).map((m) => m?.id).filter(Boolean);
  const resolvedVersionId =
    watchedVersionId || savedVersions?.[0]?.id || versions?.[0]?.id || null;

  const [rawText, setRawText] = useState("");
  const [fileName, setFileName] = useState(null);
  const [readError, setReadError] = useState(null);
  const fileInputRef = useRef(null);

  const parsed = useMemo(
    () => parseUploadedResults(rawText, { rows }),
    [rawText, rows],
  );

  const uploadRun = useMutation({
    mutationFn: () =>
      createUploadedResultsRun({
        datasetVersionId: resolvedVersionId,
        runName,
        evaluatorMetricIds,
        items: parsed.items,
      }),
  });

  const created = uploadRun.data ?? null;
  const canSubmit =
    Boolean(resolvedVersionId) &&
    parsed.items.length > 0 &&
    !parsed.error &&
    !readError &&
    !uploadRun.isPending &&
    !created;

  const handleFile = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const content = await file.text();
      setFileName(file.name);
      setReadError(null);
      setRawText(content);
      uploadRun.reset();
    } catch {
      setReadError("Could not read the selected file.");
    }
  };

  return (
    <RunCardShell
      icon={
        <Iconify icon="solar:upload-minimalistic-linear" width={16} sx={{ color: "text.secondary" }} />
      }
      letters={letters}
      title="Upload results"
      typeLabel="Uploaded results"
      onRemove={onRemove}
      error={showErrors ? error : null}
    >
      <Stack spacing={1}>
        <Box sx={{ width: 260, flexShrink: 0 }}>
          <RunNameField
            control={control}
            fieldPrefix={fieldPrefix}
            kept={false}
            placeholder="my-agent@main"
            required
          />
        </Box>
        <Typography typography="s2" color="text.secondary">
          {UPLOAD_LINE_FORMAT}
        </Typography>
        <Stack direction="row" alignItems="center" gap={1}>
          <input
            ref={fileInputRef}
            type="file"
            accept=".jsonl,.json,.ndjson,application/json,text/plain"
            data-testid="upload-results-file"
            style={{ display: "none" }}
            onChange={handleFile}
          />
          <Button
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:upload-minimalistic-linear" width={14} />}
            onClick={() => fileInputRef.current?.click()}
            disabled={uploadRun.isPending || Boolean(created)}
          >
            Choose JSONL or JSON file
          </Button>
          {fileName ? (
            <Typography typography="s2" color="text.secondary">
              {fileName}
            </Typography>
          ) : null}
        </Stack>
        <TextField
          multiline
          minRows={3}
          maxRows={8}
          size="small"
          fullWidth
          label="Results (JSONL or JSON)"
          placeholder='{"example_id": "00000000-0000-4000-8000-000000000001", "output": "Answer", "trial": 1}'
          value={rawText}
          disabled={uploadRun.isPending || Boolean(created)}
          inputProps={{ "data-testid": "upload-results-text" }}
          onChange={(e) => {
            setReadError(null);
            setRawText(e.target.value);
            if (uploadRun.isError) uploadRun.reset();
          }}
          sx={{ bgcolor: "background.paper" }}
        />
        {readError || parsed.error ? (
          <Typography
            typography="s2"
            color="error.main"
            data-testid="upload-results-error"
          >
            {readError ?? parsed.error}
          </Typography>
        ) : parsed.items.length > 0 ? (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="upload-results-summary"
          >
            {`${parsed.items.length.toLocaleString("en-US")} ${
              parsed.items.length === 1 ? "result" : "results"
            } ready (${parsed.rowCount.toLocaleString("en-US")} ${
              parsed.rowCount === 1 ? "row" : "rows"
            })`}
          </Typography>
        ) : null}
        <Stack direction="row" alignItems="center" gap={1}>
          <Button
            size="small"
            variant="contained"
            data-testid="upload-results-submit"
            disabled={!canSubmit}
            startIcon={
              uploadRun.isPending ? (
                <CircularProgress size={12} thickness={5} color="inherit" />
              ) : null
            }
            onClick={() => uploadRun.mutate()}
          >
            Upload and create run
          </Button>
          {created ? (
            <Typography typography="s2" data-testid="upload-results-created">
              {`Run ${created.run?.label ?? created.run?.id} created · ${created.uploadedCount.toLocaleString("en-US")} ${
                created.uploadedCount === 1 ? "result" : "results"
              } uploaded.`}
            </Typography>
          ) : uploadRun.isError ? (
            <Typography
              typography="s2"
              color="error.main"
              data-testid="upload-results-api-error"
            >
              {uploadRun.error?.message || "Could not create the upload run."}
            </Typography>
          ) : !resolvedVersionId ? (
            <Typography typography="s2" color="text.secondary">
              Choose a dataset version to upload results against.
            </Typography>
          ) : null}
        </Stack>
      </Stack>
    </RunCardShell>
  );
};

UploadResultsCard.propTypes = {
  control: PropTypes.object.isRequired,
  setValue: PropTypes.func,
  fieldPrefix: PropTypes.string.isRequired,
  letters: PropTypes.arrayOf(PropTypes.string),
  onRemove: PropTypes.func,
  showErrors: PropTypes.bool,
  error: PropTypes.string,
};

/**
 * From code (SDK / CI) upload runs (parity, unchanged) and R2 `My code`
 * runs share this slot of ConfigureStepLLM; the card's targetType picks.
 * A new EXTERNAL card opens the Upload results flow; a kept/read-only run
 * keeps its From code summary.
 */
const ExternalRunCard = (props) => {
  const type = useWatch({
    control: props.control,
    name: `${props.fieldPrefix}.targetType`,
  });
  const runId = useWatch({
    control: props.control,
    name: `${props.fieldPrefix}.runId`,
  });
  const readOnly = useWatch({
    control: props.control,
    name: `${props.fieldPrefix}.readOnly`,
  });
  if (type === PROMPT_CONFIG_TYPE.CODE) return <MyCodeCard {...props} />;
  if (runId || readOnly) return <FromCodeCard {...props} />;
  return <UploadResultsCard {...props} />;
};

ExternalRunCard.propTypes = {
  control: PropTypes.object.isRequired,
  fieldPrefix: PropTypes.string.isRequired,
  letters: PropTypes.arrayOf(PropTypes.string),
  onRemove: PropTypes.func,
  showErrors: PropTypes.bool,
  error: PropTypes.string,
  trials: PropTypes.number,
};

/** Stepper issues of a My code card (stepIssues.js): none to fix. */
export const issues = () => [];

export default ExternalRunCard;
