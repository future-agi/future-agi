import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { clickable, focusRing } from "../../components/clickable";
import {
  isHttpsAddress,
  replayOf,
  tryAttemptOf,
  tryCostOf,
  triersOf,
  triesOf,
  tryPatch,
  tryRunningOf,
  tryableOf,
  variantOfScenarioId,
  whoTextOf,
} from "../../_mock/rlRuns";
import { useRoleGates } from "../../_mock/previewRole";
import { Gate } from "./RlParts";
import RlReplay from "./RlReplay";
import { dateTimeText } from "./rlFormat";

const FIELD_SX = {
  "& .MuiInputBase-root": { height: 32, typography: "s2" },
  "& .MuiInputBase-input": { py: 0 },
};
const idOf = (w) => (w.kind === "stock" ? `stock:${w.model}` : w.kind);
const taskLabel = (s) =>
  variantOfScenarioId(s.id)
    ? `${s.title} · ${variantOfScenarioId(s.id)}`
    : s.title;
const resultText = (t, live, secs) =>
  live
    ? `Running · 0:${String(secs).padStart(2, "0")}`
    : t.reward === 1
      ? "Passed"
      : "Failed";
const resultColor = (t, live) =>
  live
    ? "text.secondary"
    : t.reward === 1
      ? "status.success.fg"
      : "status.danger.fg";

function Field({ label, children }) {
  return (
    <Box>
      <Typography sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}>
        {label}
      </Typography>
      {children}
    </Box>
  );
}
Field.propTypes = { label: PropTypes.string, children: PropTypes.node };

/*
  Try a task — the second view of the RL training drawer (user, 8 Dec): pick
  a train task and who plays it, run it once, and read its replay right under
  the form when it finishes. For checking the environment before wiring a
  trainer: does the task make sense, do the tools answer, does a good attempt
  score 1, is it too easy or too hard. Earlier tries are listed below; one
  opens its replay here. Never a test task.
*/
export default function RlTryPanel({ env, envState, patch }) {
  const tasks = tryableOf(envState);
  const triers = triersOf(env, envState);
  const gates = useRoleGates();
  const [taskId, setTaskId] = useState(null);
  const [whoId, setWhoId] = useState(null);
  const [address, setAddress] = useState("");
  const [touched, setTouched] = useState(false);
  const [shownId, setShownId] = useState(null);
  const [now, setNow] = useState(() => Date.now());
  const task = tasks.find((t) => t.id === taskId) || tasks[0] || null;
  const who = triers.find((w) => idOf(w) === whoId) || triers[0];
  const bad = who.kind === "address" && !isHttpsAddress(address);
  const tries = triesOf(envState);
  const byId = new Map((envState?.scenarios || []).map((s) => [s.id, s]));
  const running = tries.some((t) => tryRunningOf(t, now));
  /* The clock ticks while a try plays. */
  useEffect(() => {
    if (!running) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [running]);
  /* "none" = the replay is closed; a new try or a picked one opens it. */
  const shown =
    shownId === "none"
      ? null
      : tries.find((t) => t.id === shownId) || tries[0] || null;
  const shownLive = shown ? tryRunningOf(shown, now) : false;
  const replay = useMemo(() => {
    if (!shown || shownLive) return null;
    const { run, attempt } = tryAttemptOf(env, envState, shown);
    return replayOf(env, run, attempt);
  }, [env, envState, shown, shownLive]);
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
    setShownId(p.rlTries[0].id);
  };
  const titleOf = (t) =>
    byId.get(t.scenarioId) ? taskLabel(byId.get(t.scenarioId)) : t.scenarioId;
  const secsOf = (t) =>
    Math.max(0, Math.floor((now - Date.parse(t.at)) / 1000));
  return (
    <Box>
      {!task ? (
        <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
          Add scenarios first: each one is a task.
        </Typography>
      ) : (
        <Stack spacing={2}>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Play one train task once, before you spend credits on training. See
            what your model will see, and check a good attempt scores 1.
          </Typography>
          <Field label="Task">
            <TextField
              select
              fullWidth
              size="small"
              value={task.id}
              onChange={(e) => setTaskId(e.target.value)}
              inputProps={{ "aria-label": "Task to try" }}
              SelectProps={{
                renderValue: (v) => taskLabel(byId.get(v) || { id: v }),
              }}
              sx={FIELD_SX}
            >
              {tasks.map((s) => (
                <MenuItem key={s.id} value={s.id}>
                  {taskLabel(s)}
                </MenuItem>
              ))}
            </TextField>
          </Field>
          <Field label="Played by">
            <Stack spacing={1}>
              <TextField
                select
                fullWidth
                size="small"
                value={idOf(who)}
                onChange={(e) => setWhoId(e.target.value)}
                inputProps={{ "aria-label": "Who plays the task" }}
                SelectProps={{
                  renderValue: (v) =>
                    triers.find((w) => idOf(w) === v)?.label || v,
                }}
                sx={FIELD_SX}
              >
                {triers.map((w) => (
                  <MenuItem key={idOf(w)} value={idOf(w)}>
                    {w.label}
                  </MenuItem>
                ))}
              </TextField>
              {who.kind === "address" && (
                <TextField
                  fullWidth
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
                    ...FIELD_SX,
                    "& .MuiFormHelperText-root": {
                      mx: 0,
                      typography: "s3",
                    },
                  }}
                />
              )}
            </Stack>
          </Field>
          <Stack direction="row" alignItems="center" spacing={1.5}>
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
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              {`${tryCostOf(who)} · graded like any attempt`}
            </Typography>
          </Stack>

          {shown && (
            <Box sx={{ pt: 1, borderTop: 1, borderColor: "divider" }}>
              <Stack
                direction="row"
                alignItems="baseline"
                spacing={1}
                sx={{ pt: 1.5, pb: 1 }}
              >
                <Typography
                  noWrap
                  sx={{
                    typography: "s1",
                    fontWeight: 600,
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {`${titleOf(shown)} · ${whoTextOf(env, envState, shown.who)}`}
                </Typography>
                <Typography
                  sx={{
                    typography: "s2",
                    color: resultColor(shown, shownLive),
                    fontVariantNumeric: "tabular-nums",
                    flexShrink: 0,
                  }}
                >
                  {resultText(shown, shownLive, secsOf(shown))}
                </Typography>
                <IconButton
                  size="small"
                  aria-label="Close replay"
                  onClick={() => setShownId("none")}
                  sx={{ alignSelf: "center", flexShrink: 0, ml: 0.5 }}
                >
                  <Iconify icon="solar:close-linear" width={16} />
                </IconButton>
              </Stack>
              {shownLive ? (
                <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                  Playing in a sandbox. The replay shows here when it finishes.
                </Typography>
              ) : (
                replay && (
                  <RlReplay
                    env={env}
                    envState={envState}
                    replay={replay}
                    keyId={shown.id}
                  />
                )
              )}
            </Box>
          )}

          {tries.some((t) => t.id !== shown?.id) && (
            <Box>
              <Typography
                sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}
              >
                {shown ? "Earlier tries" : "Your tries"}
              </Typography>
              {tries
                .filter((t) => t.id !== shown?.id)
                .slice(0, 8)
                .map((t) => {
                  const live = tryRunningOf(t, now);
                  return (
                    <Stack
                      key={t.id}
                      direction="row"
                      alignItems="center"
                      spacing={1.5}
                      {...clickable(() => setShownId(t.id), {
                        label: `Show try ${t.id}`,
                      })}
                      sx={{
                        minHeight: 32,
                        borderTop: 1,
                        borderColor: "divider",
                        cursor: "pointer",
                        "&:hover": { bgcolor: "action.hover" },
                        ...focusRing,
                      }}
                    >
                      <Typography
                        noWrap
                        sx={{ typography: "s2", flex: 1, minWidth: 0 }}
                      >
                        {titleOf(t)}
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {` · ${whoTextOf(env, envState, t.who)}`}
                        </Box>
                      </Typography>
                      <Typography
                        sx={{
                          typography: "s2",
                          color: resultColor(t, live),
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {resultText(t, live, secsOf(t))}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        {dateTimeText(t.at)}
                      </Typography>
                    </Stack>
                  );
                })}
            </Box>
          )}
        </Stack>
      )}
    </Box>
  );
}
RlTryPanel.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no tries. */
  patch: PropTypes.func,
};
