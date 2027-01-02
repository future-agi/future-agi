import React, { useCallback, useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  LinearProgress,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  describeDatasetRunOutcome,
  evalTaskDatasetProgressUrl,
  evalTaskRunDatasetUrl,
  normalizeDatasetProgress,
} from "../datasetSourceApi";

const STATUS_META = {
  completed: { label: "Completed", color: "success" },
  running: { label: "Scoring", color: "info" },
  pending: { label: "Pending", color: "default" },
  completed_with_errors: { label: "Completed with errors", color: "warning" },
  failed: { label: "Failed", color: "error" },
};

/**
 * Dataset Scoring Progress banner rendered on TaskDetailPage when a task has
 * a dataset source (`source_type === "dataset"`).
 */
const DatasetScoringProgress = ({
  taskId,
  datasetSource,
  initialProgress = null,
  onProgressUpdated,
  disabled = false,
}) => {
  const [progress, setProgress] = useState(() =>
    normalizeDatasetProgress(initialProgress),
  );
  const [isRunning, setIsRunning] = useState(false);
  const [runNotice, setRunNotice] = useState(null);

  useEffect(() => {
    setRunNotice(null);
  }, [taskId]);

  useEffect(() => {
    if (initialProgress) {
      setProgress(normalizeDatasetProgress(initialProgress));
    }
  }, [initialProgress]);

  const fetchProgress = useCallback(async () => {
    if (!taskId) return;
    try {
      const resp = await axios.get(evalTaskDatasetProgressUrl(taskId));
      const payload = resp?.data?.result || resp?.data;
      if (payload && typeof payload === "object") {
        setProgress(normalizeDatasetProgress(payload));
      }
    } catch {
      // Keep the last known progress from taskDetails if the live poll fails.
    }
  }, [taskId]);

  useEffect(() => {
    fetchProgress();
  }, [fetchProgress]);

  const handleRunDataset = async (forceRescore = false) => {
    if (!taskId || isRunning) return;
    setIsRunning(true);
    setRunNotice(null);
    try {
      const resp = await axios.post(evalTaskRunDatasetUrl(taskId), {
        force_rescore: forceRescore,
      });
      const payload = resp?.data?.result || resp?.data;
      if (payload && typeof payload === "object") {
        setProgress(normalizeDatasetProgress(payload));
      }
      const outcome = describeDatasetRunOutcome(payload, { forceRescore });
      enqueueSnackbar(outcome.message, { variant: outcome.variant });
      setRunNotice(outcome.variant === "success" ? null : outcome);
      onProgressUpdated?.();
    } catch (error) {
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Dataset scoring could not be started. Please try again.",
        ),
        { variant: "error" },
      );
    } finally {
      setIsRunning(false);
    }
  };

  if (!datasetSource?.datasetId) return null;

  const statusMeta = STATUS_META[progress.status] || STATUS_META.pending;
  const displayName =
    progress.datasetName ||
    datasetSource.datasetName ||
    datasetSource.datasetId;

  return (
    <Box
      data-testid="dataset-scoring-progress"
      sx={{
        mx: 2,
        mt: 1.5,
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        flexShrink: 0,
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
        sx={{ mb: 1 }}
      >
        <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
          <Iconify icon="solar:database-linear" width={14} />
          <Typography variant="subtitle2" fontWeight={600}>
            Dataset Scoring Progress
          </Typography>
          <Link
            component={RouterLink}
            to={`/dashboard/develop/${datasetSource.datasetId}`}
            variant="caption"
            underline="hover"
            sx={{ fontWeight: 500 }}
          >
            {displayName}
          </Link>
          <Chip
            size="small"
            label={statusMeta.label}
            color={statusMeta.color}
            variant="outlined"
          />
        </Stack>

        <Stack direction="row" spacing={1} alignItems="center">
          {progress.scoredRows > 0 && (
            <Button
              size="small"
              variant="text"
              disabled={disabled || isRunning}
              onClick={() => handleRunDataset(true)}
            >
              Re-score all
            </Button>
          )}
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={disabled || isRunning}
            onClick={() => handleRunDataset(false)}
            startIcon={<Iconify icon="solar:play-circle-linear" width={13} />}
          >
            {isRunning ? "Running..." : "Run on dataset"}
          </Button>
        </Stack>
      </Stack>

      <LinearProgress
        variant="determinate"
        value={progress.percentComplete}
        aria-label="Dataset scoring progress"
        sx={{ height: 6, borderRadius: 3, mb: 1 }}
      />

      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        spacing={1}
      >
        <Typography variant="caption" color="text.secondary">
          {progress.scoredRows} / {progress.totalRows} rows scored
          {" · "}
          {Math.round(progress.percentComplete)}% complete
        </Typography>
        <Stack direction="row" spacing={0.75}>
          {progress.pendingRows > 0 && (
            <Chip
              size="small"
              label={`${progress.pendingRows} pending`}
              variant="outlined"
            />
          )}
          {progress.failedRows > 0 && (
            <Chip
              size="small"
              color="error"
              label={`${progress.failedRows} failed`}
              variant="outlined"
            />
          )}
        </Stack>
      </Stack>

      {runNotice && (
        <Alert
          severity={runNotice.variant}
          data-testid="dataset-scoring-run-notice"
          sx={{ mt: 1, py: 0.25 }}
        >
          {runNotice.message}
        </Alert>
      )}
    </Box>
  );
};

DatasetScoringProgress.propTypes = {
  taskId: PropTypes.string.isRequired,
  datasetSource: PropTypes.shape({
    datasetId: PropTypes.string,
    datasetName: PropTypes.string,
    datasetVersionId: PropTypes.string,
  }),
  initialProgress: PropTypes.object,
  onProgressUpdated: PropTypes.func,
  disabled: PropTypes.bool,
};

export default DatasetScoringProgress;
