import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Link, Stack, Typography } from "@mui/material";
import axios from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  buildDatasetTaskCreateUrl,
  EVAL_TASK_DATASET_SOURCE_URL,
} from "src/sections/tasks/datasetSourceApi";

function formatPreviewScore(result) {
  if (!result || typeof result !== "object") return null;
  const val = result.output ?? result.score ?? result.value;
  if (val === undefined || val === null || val === "") return null;
  return typeof val === "object" ? JSON.stringify(val) : String(val);
}

/**
 * Explains that DatasetTestMode preview output is ephemeral (not ranked on
 * leaderboards) and offers an explicit promote-to-ranked-run path carrying
 * dataset, evaluation template, mapping, and score identity.
 */
export default function DatasetPreviewRankNotice({
  datasetId,
  datasetName,
  templateId,
  result,
  mapping,
  onPromoteToRankedRun,
}) {
  const [promoting, setPromoting] = useState(false);
  const [promotedRun, setPromotedRun] = useState(null);
  const [promoteError, setPromoteError] = useState(null);

  if (!datasetId) return null;

  const scoreSummary = formatPreviewScore(result);
  const experimentsHref = `/dashboard/develop/${encodeURIComponent(datasetId)}?tab=experiments${
    templateId ? `&evalTemplateId=${encodeURIComponent(templateId)}` : ""
  }`;
  const taskPrefillHref = buildDatasetTaskCreateUrl({
    datasetId,
    datasetName: datasetName || "",
  });

  const handlePromote = async () => {
    setPromoting(true);
    setPromoteError(null);
    const payload = {
      name: datasetName
        ? `${datasetName} ranked run`
        : `Dataset ${datasetId} ranked run`,
      dataset_id: datasetId,
      ...(datasetName ? { dataset_name: datasetName } : {}),
      ...(templateId ? { evals: [templateId] } : {}),
      ...(mapping && Object.keys(mapping).length > 0
        ? { column_mapping: mapping }
        : {}),
      run_immediately: true,
    };
    try {
      if (onPromoteToRankedRun) {
        const created = await onPromoteToRankedRun({
          ...payload,
          templateId,
          previewScore: scoreSummary,
          previewResult: result,
        });
        setPromotedRun({
          id: created?.id || created?.task_id || created?.run_id || null,
          datasetId,
          templateId,
          scoreSummary,
        });
      } else {
        const resp = await axios.post(EVAL_TASK_DATASET_SOURCE_URL, payload);
        const createdId =
          resp?.data?.result?.id ||
          resp?.data?.result?.task_id ||
          resp?.data?.result?.run_id ||
          null;
        if (resp?.data?.status === false) {
          throw new Error("Could not create a persisted ranked run.");
        }
        setPromotedRun({
          id: createdId,
          datasetId,
          templateId,
          scoreSummary,
        });
      }
    } catch (err) {
      setPromoteError(
        getSafeActionErrorMessage(
          err,
          "Could not promote preview to a ranked run. Open Dataset Experiments to run it directly.",
        ),
      );
    } finally {
      setPromoting(false);
    }
  };

  return (
    <Box
      data-testid="dataset-preview-rank-notice"
      sx={{
        p: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Stack spacing={1}>
        <Typography variant="caption" color="text.secondary">
          Preview output is local only and is not ranked on leaderboards.
          Leaderboards rank persisted completed or partial-completed runs.
        </Typography>

        {result && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <Button
              size="small"
              variant="contained"
              disabled={promoting}
              onClick={handlePromote}
              data-testid="promote-preview-to-ranked-run"
            >
              {promoting ? "Creating ranked run..." : "Promote to ranked run"}
            </Button>
            <Link
              href={experimentsHref}
              underline="hover"
              variant="caption"
              data-testid="open-dataset-experiments-link"
            >
              Open dataset experiments
            </Link>
            <Link
              href={taskPrefillHref}
              underline="hover"
              variant="caption"
              data-testid="open-dataset-task-link"
            >
              Configure dataset task
            </Link>
          </Stack>
        )}

        {promotedRun && (
          <Alert
            severity="success"
            variant="outlined"
            data-testid="promoted-ranked-run-confirmation"
          >
            <Typography variant="caption" component="span">
              Persisted ranked run created for dataset{" "}
              <strong>{datasetName || promotedRun.datasetId}</strong>
              {promotedRun.templateId
                ? ` (eval ${promotedRun.templateId})`
                : ""}
              {promotedRun.scoreSummary != null
                ? ` · preview score ${promotedRun.scoreSummary}`
                : ""}
              .{" "}
              {promotedRun.id ? (
                <Link
                  href={`/dashboard/tasks/${encodeURIComponent(promotedRun.id)}`}
                  underline="hover"
                >
                  View run
                </Link>
              ) : (
                <Link href={experimentsHref} underline="hover">
                  View in dataset experiments
                </Link>
              )}
            </Typography>
          </Alert>
        )}

        {promoteError && (
          <Alert
            severity="error"
            variant="outlined"
            data-testid="promote-preview-error"
          >
            <Typography variant="caption">{promoteError}</Typography>
          </Alert>
        )}
      </Stack>
    </Box>
  );
}

DatasetPreviewRankNotice.propTypes = {
  datasetId: PropTypes.string,
  datasetName: PropTypes.string,
  templateId: PropTypes.string,
  result: PropTypes.object,
  mapping: PropTypes.object,
  onPromoteToRankedRun: PropTypes.func,
};
