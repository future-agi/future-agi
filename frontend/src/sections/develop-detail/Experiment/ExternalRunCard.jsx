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
import {
  createUploadedResultsRun,
  newRunUuid,
} from "src/api/develop/external-runs";
import { resolveUploadedRows } from "src/api/develop/upload-rows";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import OpenRunLink from "./OpenRunLink";
import RunCardShell from "./RunCardShell";
import { useExperimentForm } from "./ExperimentFormContext";
import { PROMPT_CONFIG_TYPE } from "./constants";
import { fullestVersion } from "./datasetVersionChoice";
import { parseUploadedResults } from "./uploadResultsModel";

/** What a line of the file holds, as this card reads it. */
export const UPLOAD_CARD_LINE =
  "One JSON object per line. Each line names its row by number (1 is the dataset's first row), row id or example_id, and may carry trial, output, error, latency_ms, cost_usd and trace_id.";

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
          width={14}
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
          width={14}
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
  setValue,
  fieldPrefix,
  letters = [],
  onRemove,
  showErrors = false,
  error,
}) => {
  const { datasetId, savedVersions = [], versions = [] } = useExperimentForm();
  const runName = useWatch({ control, name: `${fieldPrefix}.runName` });
  const uploaded = useWatch({ control, name: `${fieldPrefix}.uploadedRun` });
  const pickedVersionId = useWatch({ control, name: "datasetVersionId" });
  const evals = useWatch({ control, name: "userEvalMetrics" });
  // Only the dataset's own evaluations can be pinned to a run of the dataset.
  const evaluatorMetricIds = (evals ?? [])
    .map((m) => m?.datasetEvalId)
    .filter(Boolean);

  const [rawText, setRawText] = useState("");
  const [fileName, setFileName] = useState(null);
  const [readError, setReadError] = useState(null);
  const fileInputRef = useRef(null);
  // One file is one run: Upload again after a lost connection goes on with it.
  const attempt = useRef(null);

  const parsed = useMemo(() => parseUploadedResults(rawText), [rawText]);

  const uploadRun = useMutation({
    mutationFn: async () => {
      const key = JSON.stringify([rawText, pickedVersionId, runName]);
      if (attempt.current?.key !== key)
        attempt.current = {
          key,
          runId: newRunUuid(),
          evaluatorMetricIds,
          ...(await resolveUploadedRows({
            datasetId,
            datasetVersionId: pickedVersionId || null,
            fullVersionId:
              fullestVersion(savedVersions?.length ? savedVersions : versions)
                ?.id ?? null,
            items: parsed.items,
          })),
        };
      const { key: _key, ...upload } = attempt.current;
      return createUploadedResultsRun({ ...upload, runName });
    },
    // The card keeps its run (steps unmount it), and Run leaves the card out:
    // its results are in.
    onSuccess: ({ run, uploadedCount }) =>
      setValue?.(
        `${fieldPrefix}.uploadedRun`,
        { id: run.id, label: run.label ?? null, count: uploadedCount },
        { shouldDirty: true },
      ),
  });

  const created = uploaded ?? null;
  const canSubmit =
    Boolean(datasetId) &&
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
        <Iconify icon="solar:upload-linear" width={14} sx={{ color: "text.secondary" }} />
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
          {UPLOAD_CARD_LINE}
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
            startIcon={<Iconify icon="solar:upload-linear" width={13} />}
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
          placeholder='{"number": 1, "output": "Answer", "trial": 1}'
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
              {`Run ${created.label ?? created.id} created · ${created.count.toLocaleString("en-US")} ${
                created.count === 1 ? "result" : "results"
              } uploaded. It is a run of its own: `}
              <OpenRunLink datasetId={datasetId} runId={created.id}>
                Open run
              </OpenRunLink>
            </Typography>
          ) : uploadRun.isError ? (
            <Typography
              typography="s2"
              color="error.main"
              data-testid="upload-results-api-error"
            >
              {getRequestErrorMessage(
                uploadRun.error,
                "Could not create the upload run.",
              )}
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
