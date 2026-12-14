import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, MenuItem, Stack, TextField } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import {
  DEFAULT_WINDOW_DAYS,
  START_METRICS,
  START_WINDOWS,
  startBody,
  startExplanation,
  whyListKeys,
} from "./whyList";

// "Explain a number": starts a new change explanation on a measure and a
// window, then the server works out why it changed and keeps the answer.
// The page it opens on shows the run's progress.

const START_FAILED = "The explanation could not be started.";

export default function WhySaveDialog({ open, projectId, onClose }) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [metricId, setMetricId] = useState(START_METRICS[0].id);
  const [days, setDays] = useState(DEFAULT_WINDOW_DAYS);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const close = () => {
    if (busy) return;
    setError("");
    onClose();
  };

  const submit = async () => {
    if (busy || !projectId) return;
    setBusy(true);
    setError("");
    try {
      const created = await startExplanation(
        startBody({ projectId, metricId, days }),
      );
      queryClient.invalidateQueries({ queryKey: whyListKeys.list(projectId) });
      if (!created) {
        setBusy(false);
        setError(START_FAILED);
        return;
      }
      // The run has only started; the page it opens shows its progress.
      enqueueSnackbar("Explanation started", { variant: "success" });
      setBusy(false);
      onClose();
      navigate(paths.dashboard.insightsHub.why(projectId, created.id));
    } catch (failure) {
      setBusy(false);
      setError(actionErrorMessage(failure, { fallback: START_FAILED }));
    }
  };

  return (
    <ModalWrapper
      open={open}
      onClose={close}
      onSubmit={submit}
      title="Explain a number"
      actionBtnTitle="Start"
      isValid={Boolean(projectId)}
      isLoading={busy}
      modalWidth="420px"
    >
      <Stack spacing={2}>
        <TextField
          select
          size="small"
          label="Measure"
          value={metricId}
          onChange={(event) => setMetricId(event.target.value)}
          disabled={busy}
          fullWidth
        >
          {START_METRICS.map((metric) => (
            <MenuItem key={metric.id} value={metric.id}>
              {metric.label}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          size="small"
          label="Window"
          value={days}
          onChange={(event) => setDays(Number(event.target.value))}
          disabled={busy}
          fullWidth
        >
          {START_WINDOWS.map((option) => (
            <MenuItem key={option.days} value={option.days}>
              {option.label}
            </MenuItem>
          ))}
        </TextField>
        {error && (
          <Alert severity="error" data-testid="why-save-error">
            {error}
          </Alert>
        )}
      </Stack>
    </ModalWrapper>
  );
}

WhySaveDialog.propTypes = {
  open: PropTypes.bool,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};
