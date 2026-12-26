import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Alert, Button, Stack, TextField, Typography } from "@mui/material";
import { useAuthContext } from "src/auth/hooks";
import { isWorkspaceRecoveryHandled } from "src/contexts/workspaceRefusalHold";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { fDateTime } from "src/utils/format-time";
import { replayBlockProps } from "src/utils/replay-block";
import { SCHEDULE_COPY as C } from "./scheduleCopy";
import { canEditSchedule, toBody, toForm } from "./scheduleModel";
import {
  useExperimentSchedule,
  useSaveExperimentSchedule,
} from "./useExperimentSchedule";

const native = { native: true };

export default function ExperimentSchedule({ experimentId }) {
  const auth = useAuthContext();
  const canEdit = canEditSchedule(auth ?? {});
  const { data, isError } = useExperimentSchedule(experimentId);
  const save = useSaveExperimentSchedule(experimentId);
  const [form, setForm] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (data) setForm(toForm(data));
  }, [data]);

  if (isError) return <Alert severity="error">{C.loadError}</Alert>;
  if (!form) return null;

  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const on = form.frequency !== "off";
  const disabled = !canEdit;

  const onSave = async () => {
    setError(null);
    try {
      await save.mutateAsync(toBody(form));
    } catch (e) {
      // A 400 says why this experiment can't be scheduled, and what to do.
      setError(
        // A workspace the person lost has its own sentence.
        (e?.statusCode ?? e?.response?.status) === 403 &&
          !isWorkspaceRecoveryHandled(e)
          ? C.forbidden
          : getInlineActionErrorMessage(e, C.saveError),
      );
    }
  };

  return (
    <Stack spacing={1.5} data-testid="experiment-schedule">
      <Typography typography="m3">{C.title}</Typography>
      {disabled ? (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="schedule-read-only-reason"
        >
          {C.readOnlyReason}
        </Typography>
      ) : null}
      <TextField
        select
        size="small"
        label={C.repeat}
        value={form.frequency}
        onChange={set("frequency")}
        disabled={disabled}
        SelectProps={native}
      >
        <option value="off">{C.off}</option>
        <option value="daily">{C.daily}</option>
        <option value="weekly">{C.weekly}</option>
      </TextField>
      {on ? (
        <>
          {form.frequency === "weekly" ? (
            <TextField
              select
              size="small"
              label={C.weekday}
              value={String(form.weekday)}
              onChange={set("weekday")}
              disabled={disabled}
              SelectProps={native}
            >
              {C.weekdays.map((d, i) => (
                <option key={d} value={String(i)}>
                  {d}
                </option>
              ))}
            </TextField>
          ) : null}
          <TextField
            size="small"
            type="time"
            label={C.time}
            value={form.time}
            onChange={set("time")}
            disabled={disabled}
            InputLabelProps={{ shrink: true }}
          />
          <TextField
            size="small"
            label={C.timezone}
            value={form.timezone}
            onChange={set("timezone")}
            disabled={disabled}
          />
          <TextField
            size="small"
            type="number"
            label={C.threshold}
            helperText={C.thresholdHelp}
            value={form.threshold}
            onChange={set("threshold")}
            disabled={disabled}
            inputProps={{ min: 0 }}
          />
          <TextField
            size="small"
            label={C.emails}
            helperText={C.emailsHelp}
            value={form.emails}
            onChange={set("emails")}
            disabled={disabled}
          />
          <TextField
            {...replayBlockProps()}
            size="small"
            label={C.webhook}
            helperText={C.webhookHelp}
            value={form.webhook}
            onChange={set("webhook")}
            disabled={disabled}
          />
        </>
      ) : null}
      {/* Both are shown in the reader's own zone; the time above is in the
          schedule's. No next run: the server would refuse this schedule now. */}
      {data?.frequency !== "off" ? (
        <Typography typography="s2" data-testid="schedule-next-run">
          {data?.next_run_at
            ? `${C.nextRun} ${fDateTime(data.next_run_at)} ${C.yourTime}`
            : [C.noNextRun, canEdit && C.noNextRunWhy]
                .filter(Boolean)
                .join(" ")}
        </Typography>
      ) : null}
      {data?.last_run_at ? (
        <Typography typography="s3" color="text.secondary">
          {`${C.lastRun} ${fDateTime(data.last_run_at)} ${C.yourTime}`}
        </Typography>
      ) : null}
      {error ? <Alert severity="error">{error}</Alert> : null}
      {canEdit ? (
        <Stack direction="row">
          <Button
            variant="contained"
            size="small"
            onClick={onSave}
            disabled={save.isPending}
          >
            {C.save}
          </Button>
        </Stack>
      ) : null}
    </Stack>
  );
}
ExperimentSchedule.propTypes = { experimentId: PropTypes.string };
