import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { useNamedSuites } from "src/api/simulate-environments/namedSuites";
import {
  useCreateSuiteSchedule,
  useDeleteSuiteSchedule,
  useSetSuiteSchedulePaused,
  useSuiteScheduleHistory,
  useSuiteSchedules,
  type ScheduleCadence,
  type SuiteSchedule,
} from "src/api/simulate-environments/suiteSchedules";

import SideDrawer from "../../components/SideDrawer";
import {
  SCHEDULE_COPY,
  WEEKDAYS,
  cadenceLabel,
  pad,
  runResultLabel,
} from "./suiteSchedules.copy";

function errorMessage(error: unknown, fallback: string): string {
  // The API client rejects with the response body itself, plus statusCode.
  const failure = error as {
    message?: unknown;
    detail?: unknown;
    response?: { data?: Record<string, unknown> };
  } | null;
  const data = failure?.response?.data ?? failure;
  const message = data?.message ?? data?.detail;
  return typeof message === "string" && message ? message : fallback;
}

function History({ envId, scheduleId }: { envId: string; scheduleId: string }) {
  const { data, isLoading } = useSuiteScheduleHistory(envId, scheduleId);
  if (isLoading) return <CircularProgress size={16} />;
  const runs = data?.runs ?? [];
  if (runs.length === 0) {
    return (
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {SCHEDULE_COPY.noHistory}
      </Typography>
    );
  }
  return (
    <Stack component="ul" spacing={0.75} sx={{ m: 0, p: 0, listStyle: "none" }}>
      {runs.map((run) => (
        <Stack
          component="li"
          key={run.id}
          direction="row"
          spacing={1}
          alignItems="center"
          aria-label={`Run of ${new Date(run.slot_at).toISOString()}`}
        >
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {new Date(run.slot_at).toISOString().slice(0, 16).replace("T", " ")}
          </Typography>
          <Typography sx={{ typography: "s3", flex: 1, minWidth: 0 }}>
            {runResultLabel(run)}
            {run.regression && run.previous_pass_rate != null
              ? ` (was ${run.previous_pass_rate}%)`
              : ""}
          </Typography>
          {run.regression && (
            <Chip size="small" color="error" label={SCHEDULE_COPY.regression} />
          )}
        </Stack>
      ))}
    </Stack>
  );
}

function ScheduleRow({
  envId,
  schedule,
}: {
  envId: string;
  schedule: SuiteSchedule;
}) {
  const [showHistory, setShowHistory] = useState(false);
  const setPaused = useSetSuiteSchedulePaused(envId);
  const remove = useDeleteSuiteSchedule(envId);
  return (
    <Box
      component="li"
      aria-label={schedule.named_suite_name}
      sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}
    >
      <Stack direction="row" spacing={1} alignItems="center">
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s1", fontWeight: 600 }}>
            {schedule.named_suite_name}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {cadenceLabel(schedule)}
            {schedule.environment_version_number != null
              ? ` · environment version ${schedule.environment_version_number}`
              : ""}
          </Typography>
        </Box>
        {schedule.paused && (
          <Chip size="small" variant="outlined" label={SCHEDULE_COPY.paused} />
        )}
        <Button
          size="small"
          variant="outlined"
          disabled={setPaused.isPending}
          onClick={() =>
            setPaused.mutate({
              scheduleId: schedule.id,
              paused: !schedule.paused,
            })
          }
        >
          {schedule.paused ? SCHEDULE_COPY.resume : SCHEDULE_COPY.pause}
        </Button>
        <Button
          size="small"
          aria-expanded={showHistory}
          onClick={() => setShowHistory((open) => !open)}
        >
          {SCHEDULE_COPY.history}
        </Button>
        <Tooltip title={SCHEDULE_COPY.delete} arrow>
          <span>
            <IconButton
              size="small"
              aria-label={SCHEDULE_COPY.delete}
              disabled={remove.isPending}
              onClick={() => remove.mutate({ scheduleId: schedule.id })}
            >
              <Iconify icon="solar:trash-bin-trash-linear" width={14} />
            </IconButton>
          </span>
        </Tooltip>
      </Stack>
      {schedule.last_run && !showHistory && (
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
          Last run: {runResultLabel(schedule.last_run)}
        </Typography>
      )}
      {showHistory && (
        <Box sx={{ mt: 1 }}>
          <History envId={envId} scheduleId={schedule.id} />
        </Box>
      )}
    </Box>
  );
}

function CreateForm({
  envId,
  envVersionId,
  trials,
  onDone,
}: {
  envId: string;
  envVersionId?: string | null;
  trials: number;
  onDone: () => void;
}) {
  const { data: suites = [] } = useNamedSuites(envId);
  const create = useCreateSuiteSchedule(envId);
  const [suiteId, setSuiteId] = useState("");
  const [cadence, setCadence] = useState<ScheduleCadence>("daily");
  const [hour, setHour] = useState(6);
  const [weekday, setWeekday] = useState(0);
  const [threshold, setThreshold] = useState(10);
  const chosenSuite = suiteId || suites[0]?.id || "";

  if (suites.length === 0) {
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {SCHEDULE_COPY.noSuites}
      </Typography>
    );
  }

  const submit = () =>
    create.mutate(
      {
        named_suite_id: chosenSuite,
        cadence,
        hour_utc: hour,
        weekday: cadence === "weekly" ? weekday : null,
        regression_threshold_pts: threshold,
        trials: Math.min(Math.max(trials, 1), 20),
        ...(envVersionId ? { environment_version_id: envVersionId } : {}),
      },
      { onSuccess: onDone },
    );

  return (
    <Stack spacing={1.5} component="form" aria-label={SCHEDULE_COPY.create}>
      <TextField
        select
        size="small"
        label={SCHEDULE_COPY.suite}
        value={chosenSuite}
        onChange={(event) => setSuiteId(event.target.value)}
      >
        {suites.map((suite) => (
          <MenuItem key={suite.id} value={suite.id}>
            {suite.name}
          </MenuItem>
        ))}
      </TextField>
      <Stack direction="row" spacing={1.5}>
        <TextField
          select
          size="small"
          label={SCHEDULE_COPY.cadence}
          value={cadence}
          onChange={(event) =>
            setCadence(event.target.value as ScheduleCadence)
          }
          sx={{ flex: 1 }}
        >
          <MenuItem value="daily">Daily</MenuItem>
          <MenuItem value="weekly">Weekly</MenuItem>
        </TextField>
        {cadence === "weekly" && (
          <TextField
            select
            size="small"
            label={SCHEDULE_COPY.weekday}
            value={weekday}
            onChange={(event) => setWeekday(Number(event.target.value))}
            sx={{ flex: 1 }}
          >
            {WEEKDAYS.map((day, index) => (
              <MenuItem key={day} value={index}>
                {day}
              </MenuItem>
            ))}
          </TextField>
        )}
        <TextField
          select
          size="small"
          label={SCHEDULE_COPY.hour}
          value={hour}
          onChange={(event) => setHour(Number(event.target.value))}
          sx={{ flex: 1 }}
        >
          {Array.from({ length: 24 }, (_, value) => (
            <MenuItem key={value} value={value}>
              {pad(value)}
            </MenuItem>
          ))}
        </TextField>
      </Stack>
      <TextField
        size="small"
        type="number"
        label={SCHEDULE_COPY.threshold}
        value={threshold}
        inputProps={{ min: 1, max: 100 }}
        onChange={(event) =>
          setThreshold(Math.min(Math.max(Number(event.target.value), 1), 100))
        }
      />
      {create.isError && (
        <Alert severity="error">
          {errorMessage(create.error, SCHEDULE_COPY.saveError)}
        </Alert>
      )}
      <Stack direction="row" spacing={1} justifyContent="flex-end">
        <Button size="small" onClick={onDone}>
          {SCHEDULE_COPY.cancel}
        </Button>
        <Button
          size="small"
          variant="contained"
          disabled={!chosenSuite || create.isPending}
          onClick={submit}
        >
          {SCHEDULE_COPY.save}
        </Button>
      </Stack>
    </Stack>
  );
}

interface SuiteSchedulesDrawerProps {
  open: boolean;
  onClose: () => void;
  env: { id: string; name?: string };
  trials: number;
  // The version the header has selected; a new schedule pins it, else the default.
  envVersionId?: string | null;
}

// Schedule (opened from Run simulation ▾): recurring runs of a named suite,
// each slot's result, and pause, resume and delete.
export default function SuiteSchedulesDrawer({
  open,
  onClose,
  env,
  trials,
  envVersionId,
}: SuiteSchedulesDrawerProps) {
  const [creating, setCreating] = useState(false);
  const {
    data: schedules = [],
    isLoading,
    isError,
  } = useSuiteSchedules(env.id, { enabled: open });
  const close = () => {
    setCreating(false);
    onClose();
  };
  return (
    <SideDrawer open={open} onClose={close} width={640}>
      <Stack
        role="dialog"
        aria-label={SCHEDULE_COPY.title}
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography component="h2" sx={{ typography: "m1" }}>
            {SCHEDULE_COPY.title}
          </Typography>
          <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
            {SCHEDULE_COPY.subtitle}
          </Typography>
        </Box>
        <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}>
          <Stack spacing={2}>
            {creating ? (
              <CreateForm
                envId={env.id}
                envVersionId={envVersionId}
                trials={trials}
                onDone={() => setCreating(false)}
              />
            ) : (
              <Box>
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={
                    <Iconify icon="solar:add-circle-linear" width={14} />
                  }
                  onClick={() => setCreating(true)}
                >
                  {SCHEDULE_COPY.create}
                </Button>
              </Box>
            )}
            {isLoading && <CircularProgress size={20} />}
            {isError && (
              <Alert severity="error">{SCHEDULE_COPY.loadError}</Alert>
            )}
            {!isLoading && !isError && schedules.length === 0 && (
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {SCHEDULE_COPY.empty}
              </Typography>
            )}
            {schedules.length > 0 && (
              <Stack
                component="ul"
                spacing={1}
                aria-label={SCHEDULE_COPY.title}
                sx={{ m: 0, p: 0, listStyle: "none" }}
              >
                {schedules.map((schedule) => (
                  <ScheduleRow
                    key={schedule.id}
                    envId={env.id}
                    schedule={schedule}
                  />
                ))}
              </Stack>
            )}
          </Stack>
        </Box>
      </Stack>
    </SideDrawer>
  );
}
