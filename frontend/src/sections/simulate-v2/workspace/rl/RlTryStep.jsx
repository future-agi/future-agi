import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { clickable, focusRing } from "../../components/clickable";
import {
  isHttpsAddress,
  tryCostOf,
  triersOf,
  triesOf,
  triesSummaryOf,
  tryPatch,
  tryRunningOf,
  tryableOf,
  variantOfScenarioId,
  whoTextOf,
} from "../../_mock/rlRuns";
import { useRoleGates } from "../../_mock/previewRole";
import { Gate, KvRows } from "./RlParts";
import { dateTimeText } from "./rlFormat";

const SELECT_SX = {
  minWidth: 280,
  "& .MuiInputBase-root": { height: 28, typography: "s2" },
  "& .MuiInputBase-input": { py: 0 },
};
const idOf = (w) => (w.kind === "stock" ? `stock:${w.model}` : w.kind);
const taskLabel = (s) =>
  variantOfScenarioId(s.id)
    ? `${s.title} · ${variantOfScenarioId(s.id)}`
    : s.title;

/*
  Try a task: play one train task once, before anything is spent on
  training. Pick the task and who plays it; the attempt opens in the attempt
  drawer with its grade. Never a test task. Never blocks locking.
*/
export default function RlTryStep({ env, envState, patch, onOpenTry }) {
  const tasks = tryableOf(envState);
  const triers = triersOf(env, envState);
  const [taskId, setTaskId] = useState(null);
  const [whoId, setWhoId] = useState(null);
  const [address, setAddress] = useState("");
  const [touched, setTouched] = useState(false);
  const task = tasks.find((t) => t.id === taskId) || tasks[0] || null;
  const who = triers.find((w) => idOf(w) === whoId) || triers[0];
  const bad = who.kind === "address" && !isHttpsAddress(address);
  const tries = triesOf(envState);
  const byId = new Map((envState?.scenarios || []).map((s) => [s.id, s]));
  const gates = useRoleGates();
  /* A try plays for a few seconds; the clock ticks while one runs, and the
     replay opens by itself when the try started here finishes. */
  const [now, setNow] = useState(() => Date.now());
  const [waiting, setWaiting] = useState(null);
  const running = tries.some((t) => tryRunningOf(t, now));
  useEffect(() => {
    if (!running) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [running]);
  useEffect(() => {
    const t = tries.find((x) => x.id === waiting);
    if (t && !tryRunningOf(t, now)) {
      setWaiting(null);
      onOpenTry(t);
    }
  }, [tries, waiting, now, onOpenTry]);
  const play = () => {
    const p = tryPatch(
      env,
      envState,
      task.id,
      who.kind === "address"
        ? { kind: "address", address }
        : { kind: who.kind, model: who.model },
    );
    if (!p) return;
    patch(p);
    setNow(Date.now());
    setWaiting(p.rlTries[0].id);
  };
  if (!tasks.length)
    return (
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        Add scenarios first: each one is a task.
      </Typography>
    );
  return (
    <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
      <KvRows
        keyWidth={100}
        rows={[
          {
            k: "Task",
            v: (
              <TextField
                select
                size="small"
                value={task.id}
                onChange={(e) => setTaskId(e.target.value)}
                inputProps={{ "aria-label": "Task to try" }}
                SelectProps={{
                  renderValue: (v) => taskLabel(byId.get(v) || { id: v }),
                }}
                sx={SELECT_SX}
              >
                {tasks.map((s) => (
                  <MenuItem key={s.id} value={s.id}>
                    {taskLabel(s)}
                  </MenuItem>
                ))}
              </TextField>
            ),
          },
          {
            k: "Played by",
            v: (
              <Stack direction="row" alignItems="center" spacing={1}>
                <TextField
                  select
                  size="small"
                  value={idOf(who)}
                  onChange={(e) => setWhoId(e.target.value)}
                  inputProps={{ "aria-label": "Who plays the task" }}
                  SelectProps={{
                    renderValue: (v) =>
                      triers.find((w) => idOf(w) === v)?.label || v,
                  }}
                  sx={SELECT_SX}
                >
                  {triers.map((w) => (
                    <MenuItem key={idOf(w)} value={idOf(w)}>
                      {w.label}
                    </MenuItem>
                  ))}
                </TextField>
                {who.kind === "address" && (
                  <TextField
                    size="small"
                    placeholder="https://your-model.example.com/v1"
                    value={address}
                    error={touched && bad}
                    onChange={(e) => setAddress(e.target.value)}
                    onBlur={() => setTouched(true)}
                    helperText={
                      touched && bad
                        ? "Use an https address"
                        : "OpenAI chat format"
                    }
                    inputProps={{ "aria-label": "Model address" }}
                    sx={{
                      flex: 1,
                      minWidth: 200,
                      "& .MuiInputBase-root": { height: 28, typography: "s2" },
                      "& .MuiInputBase-input": { py: 0 },
                      "& .MuiFormHelperText-root": { mx: 0, typography: "s3" },
                    }}
                  />
                )}
              </Stack>
            ),
          },
          {
            k: "Run",
            v: (
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {tryCostOf(who)}
              </Typography>
            ),
            action: (
              <Gate reason={gates.canRun ? "" : gates.runReason}>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={!patch || bad || running || !gates.canRun}
                  onClick={play}
                >
                  {running ? "Running…" : "Run this task"}
                </Button>
              </Gate>
            ),
          },
          {
            k: "Tries",
            v: (
              <Typography
                sx={{
                  typography: "s2",
                  color: tries.length ? "text.primary" : "text.tertiary",
                }}
              >
                {triesSummaryOf(envState) || "None yet"}
              </Typography>
            ),
          },
        ]}
      />
      {tries.slice(0, 5).map((t) => {
        const live = tryRunningOf(t, now);
        const secs = Math.max(0, Math.floor((now - Date.parse(t.at)) / 1000));
        return (
          <Stack
            key={t.id}
            direction="row"
            alignItems="center"
            spacing={1.5}
            {...(live
              ? {}
              : clickable(() => onOpenTry(t), { label: `Open try ${t.id}` }))}
            sx={{
              px: 1.5,
              minHeight: 32,
              borderTop: 1,
              borderColor: "divider",
              cursor: live ? "default" : "pointer",
              "&:hover": live ? {} : { bgcolor: "action.hover" },
              ...focusRing,
            }}
          >
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", width: 100 }}
            >
              Try
            </Typography>
            <Typography noWrap sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
              {byId.get(t.scenarioId)
                ? taskLabel(byId.get(t.scenarioId))
                : t.scenarioId}
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {` · ${whoTextOf(env, envState, t.who)}`}
              </Box>
            </Typography>
            <Typography
              sx={{
                typography: "s2",
                color: live
                  ? "text.secondary"
                  : t.reward === 1
                    ? "text.secondary"
                    : "status.danger.fg",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {live
                ? `Running · 0:${String(secs).padStart(2, "0")}`
                : t.reward === 1
                  ? "Passed"
                  : "Failed"}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {dateTimeText(t.at)}
            </Typography>
            <Iconify
              icon="solar:alt-arrow-right-linear"
              width={14}
              sx={{ color: live ? "transparent" : "text.tertiary" }}
            />
          </Stack>
        );
      })}
    </Box>
  );
}
RlTryStep.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no tries. */
  patch: PropTypes.func,
  /* Opens a try's attempt in the attempt drawer. */
  onOpenTry: PropTypes.func.isRequired,
};
