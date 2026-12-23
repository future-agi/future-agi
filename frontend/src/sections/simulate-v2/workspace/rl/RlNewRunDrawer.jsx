import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  MenuItem,
  Radio,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import SideDrawer from "../../components/SideDrawer";
import { useSimStore } from "../../store";
import {
  activeKeyOf,
  canLockSplit,
  checksStateOf,
  isRlEnv,
  nextSplitOf,
  rlKeyPatch,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  RL_WAYS,
  attemptsPerTaskOf,
  costEstimateOf,
  isHttpsAddress,
  nextRunNameOf,
  rlCommandOf,
  rlRunsOf,
  startedRunPatch,
} from "../../_mock/rlRuns";
import { rlAgentNameOf } from "../../_mock/rlBrowser";
import { rlWaysOf, trainableTasksOf } from "../../_mock/rlWays";
import { useRoleGates } from "../../_mock/previewRole";
import RlCostLine from "./RlCostLine";
import RlLockDialog from "./RlLockDialog";
import { RlNewKeyDialog } from "./RlKeyDialogs";
import { CopyButton, KvRows, TextLink } from "./RlParts";
import { dateText, permReasonsOf } from "./rlFormat";

const compactInputSx = {
  "& .MuiInputBase-root": { typography: "s2", height: 32 },
  "& .MuiOutlinedInput-input": { py: 0 },
};
const mono = { fontFamily: "ui-monospace, Menlo, monospace" };
const BOX = { border: 1, borderColor: "divider", borderRadius: 1 };

/* One numbered part of the form: number, title, then its field. */
function Part({ n, title, children }) {
  return (
    <Stack direction="row" spacing={1.25}>
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          width: 12,
          flexShrink: 0,
          fontVariantNumeric: "tabular-nums",
          lineHeight: "20px",
        }}
      >
        {n}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          sx={{ typography: "s2", fontWeight: 600, mb: 0.75, lineHeight: "20px" }}
        >
          {title}
        </Typography>
        {children}
      </Box>
    </Stack>
  );
}
Part.propTypes = {
  n: PropTypes.number.isRequired,
  title: PropTypes.string.isRequired,
  children: PropTypes.node,
};

/* A way in, as one pickable row: the radio pattern of the connect drawers. */
function WayRow({ way, picked, onPick }) {
  const off = !way.enabled;
  const row = (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      role="radio"
      aria-checked={picked}
      aria-disabled={off}
      tabIndex={off ? -1 : 0}
      onClick={off ? undefined : onPick}
      onKeyDown={(e) => {
        if (!off && (e.key === "Enter" || e.key === " ")) {
          e.preventDefault();
          onPick();
        }
      }}
      sx={{
        ...BOX,
        px: 1.5,
        minHeight: 44,
        cursor: off ? "not-allowed" : "pointer",
        opacity: off ? 0.6 : 1,
        borderColor: picked ? "text.primary" : "divider",
        bgcolor: picked ? "action.selected" : "transparent",
        "&:hover": off ? {} : { bgcolor: picked ? "action.selected" : "action.hover" },
      }}
    >
      <Radio
        size="small"
        checked={!!picked}
        disabled={off}
        tabIndex={-1}
        sx={{ p: 0, color: "text.disabled", "&.Mui-checked": { color: "text.primary" } }}
      />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s2", fontWeight: 500 }}>
          {RL_WAYS[way.way]}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {off ? way.reason : way.label}
        </Typography>
      </Box>
    </Stack>
  );
  return row;
}
WayRow.propTypes = {
  way: PropTypes.object.isRequired,
  picked: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
};

/*
  New training run, from Simulate › RL training. One form in the order a run
  needs it — environment, what trains, the tasks, attempts, a name — then a
  review to start from. It reuses the environment's own RL training parts:
  the ways in (rlWaysOf), the lock (RlLockDialog), the cost line (RlCostLine),
  the trainer key (rlKeyPatch + RlNewKeyDialog) and the trainer command.
  `initial` pre-fills it for Re-run: { envId, drive, address, fromRunId }.
*/
export default function RlNewRunDrawer({ open, onClose, initial, onStarted }) {
  const { state, dispatch } = useSimStore();
  const navigate = useNavigate();
  const perm = permReasonsOf(useRoleGates());
  const envs = useMemo(
    () => (state.myEnvironments || []).filter(isRlEnv),
    [state.myEnvironments],
  );
  const [envId, setEnvId] = useState("");
  const [drive, setDrive] = useState(null);
  const [address, setAddress] = useState("");
  const [name, setName] = useState("");
  const [nameTouched, setNameTouched] = useState(false);
  const [review, setReview] = useState(false);
  const [dialog, setDialog] = useState(null);
  const [revealed, setRevealed] = useState(null);

  /* Opening starts from the Re-run's setup, else the environment that is
     ready to train (locked) first. */
  useEffect(() => {
    if (!open) return;
    const ready = envs.find((e) => state.byEnv[e.id]?.lockedRelease);
    setEnvId(initial?.envId || ready?.id || envs[0]?.id || "");
    setDrive(initial?.drive || null);
    setAddress(initial?.address || "");
    setName("");
    setNameTouched(false);
    setReview(false);
    setRevealed(null);
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const env = envs.find((e) => e.id === envId) || null;
  const envState = useMemo(
    () => (env && state.byEnv[env.id]) || {},
    [env, state.byEnv],
  );
  const patch = (p) =>
    env && dispatch({ type: "patchEnvState", envId: env.id, patch: p });
  const locked = envState.lockedRelease || null;
  const shown = (label) => envLabelOf(env, envState, label);
  const checks = env ? checksStateOf(env, envState) : null;
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const canLock = !!checks?.ready && !unsaved && canLockSplit(envState);

  const ways = env ? rlWaysOf(env, envState) : [];
  const pickedWay =
    ways.find((w) => w.id === drive && w.enabled) ||
    ways.find((w) => w.enabled) ||
    null;
  const way = pickedWay?.way || null;
  const runs = useMemo(
    () => (env ? rlRunsOf(env, envState) : []),
    [env, envState],
  );
  const suggested = way
    ? nextRunNameOf(runs, way, rlAgentNameOf(env, envState))
    : "";
  const runName = nameTouched ? name : suggested;
  const nameTaken = runs.some((r) => r.name === runName.trim());

  const split = locked ? locked.splits : nextSplitOf(envState);
  /* Before the lock, the split it would lock; a way's skipped tasks are
     only known on a locked split. */
  const tasks = !locked
    ? split.train?.length || 0
    : pickedWay
      ? trainableTasksOf(env, envState, pickedWay.id)
      : 0;
  const skipped = locked ? (split.train?.length || 0) - tasks : 0;
  const perTask = attemptsPerTaskOf(envState);
  const cost = costEstimateOf(envState);
  const credits = tasks * perTask * cost.each;
  const hosted = pickedWay?.id === "train_my_model";
  const key = activeKeyOf(envState);
  const keyLive = !!key && !key.revokedAt;

  const blocker = !env
    ? "Pick an environment"
    : !locked
      ? "Lock a release first"
      : !pickedWay
        ? "Nothing here can train"
        : hosted && !isHttpsAddress(address)
          ? "Add your model's https address"
          : !runName.trim()
            ? "Name the run"
            : nameTaken
              ? "A run already has this name"
              : "";
  const startBlocker = blocker || (!keyLive ? "Create a trainer key first" : perm.key);

  const createKey = () => {
    const rand = (n) =>
      Array.from({ length: n }, () =>
        "abcdefghijklmnopqrstuvwxyz0123456789".charAt(
          Math.floor(Math.random() * 36),
        ),
      ).join("");
    const api = `fi_rl_${rand(24)}`;
    const secret = `fi_sk_${rand(32)}`;
    const p = rlKeyPatch(envState, "train", api.slice(-4));
    patch(p);
    setRevealed({ id: p.rlKeys[0].id, api, secret });
    setDialog("key");
  };

  const start = () => {
    if (startBlocker) return;
    const p = startedRunPatch(envState, {
      name: runName,
      way,
      drive: pickedWay.id,
      perTask,
      address: hosted ? address : null,
      fromRunId: initial?.fromRunId || null,
    });
    patch(p);
    onStarted?.(env.id, p.rlStartedRuns.at(-1).id);
    onClose();
  };

  const command = env
    ? hosted
      ? rlCommandOf("train_my_model", env, runName)
          .replace('"trials": 20', `"run": "${runName.trim()}", "trials": ${perTask}`)
          .replace(
            "https://your-model.example.com/v1",
            address.trim() || "https://your-model.example.com/v1",
          )
      : rlCommandOf("whole_agent", env, runName).split("\n").at(-1)
    : "";

  const setup = (
    <Stack spacing={2.5}>
      <Part n={1} title="Environment">
        <TextField
          select
          size="small"
          fullWidth
          value={envId}
          onChange={(e) => {
            setEnvId(e.target.value);
            setDrive(null);
            setNameTouched(false);
          }}
          inputProps={{ "aria-label": "Environment" }}
          SelectProps={{
            MenuProps: { sx: { zIndex: 10000 } },
            displayEmpty: true,
            renderValue: (v) =>
              envs.find((e) => e.id === v)?.name || "Pick an environment",
          }}
          sx={{ ...compactInputSx, "& .MuiSelect-select": { typography: "s2", py: 0 } }}
        >
          {envs.map((e) => {
            const es = state.byEnv[e.id] || {};
            return (
              <MenuItem key={e.id} value={e.id} sx={{ typography: "s2", gap: 1.5 }}>
                <Box component="span" sx={{ flex: 1 }}>
                  {e.name}
                </Box>
                <Box component="span" sx={{ color: "text.tertiary" }}>
                  {es.lockedRelease ? "Locked" : "Not locked"}
                </Box>
              </MenuItem>
            );
          })}
        </TextField>
        {env && (
          <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
            {locked
              ? `Trains on ${shown(locked.version)} · locked ${dateText(locked.at)}`
              : "Not locked yet: training needs a fixed set of tasks."}
          </Typography>
        )}
      </Part>

      <Part n={2} title="What to train">
        <Stack spacing={1} role="radiogroup" aria-label="What to train">
          {ways.map((w) => (
            <WayRow
              key={w.id}
              way={w}
              picked={pickedWay?.id === w.id}
              onPick={() => {
                setDrive(w.id);
                setNameTouched(false);
              }}
            />
          ))}
        </Stack>
        {hosted && (
          <TextField
            size="small"
            fullWidth
            value={address}
            onChange={(e) => setAddress(e.target.value)}
            placeholder="https://your-model.example.com/v1"
            error={!!address.trim() && !isHttpsAddress(address)}
            helperText={
              address.trim() && !isHttpsAddress(address)
                ? "Needs an https address"
                : "Your model's address · we call it for every step"
            }
            inputProps={{ "aria-label": "Model address", style: mono }}
            sx={{ mt: 1, ...compactInputSx }}
          />
        )}
      </Part>

      <Part n={3} title="Training and held-out tasks">
        <Box sx={BOX}>
          <KvRows
            keyWidth={96}
            rows={[
              {
                k: "Training",
                v: (
                  <Tooltip arrow title="Sent to your trainer, graded 1 or 0">
                    <span>
                      {`${tasks} tasks`}
                      {skipped > 0 && pickedWay?.id === "whole_agent" && (
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {` · ${skipped} with simulated actors skipped`}
                        </Box>
                      )}
                    </span>
                  </Tooltip>
                ),
              },
              {
                k: "Held-out",
                v: (
                  <Tooltip arrow title="Never sent to your trainer. Scores each checkpoint.">
                    <span>{`${split.test?.length || 0} tasks`}</span>
                  </Tooltip>
                ),
              },
            ]}
          />
        </Box>
        {env && !locked && (
          <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 1 }}>
            <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
              {canLock
                ? "Locking fixes the tasks, the split and the scorer."
                : unsaved
                  ? "Save the release first"
                  : !canLockSplit(envState)
                    ? "Needs tasks in training and held-out"
                    : "Release checks must pass first"}
            </Typography>
            {!canLock && (
              <TextLink
                onClick={() => {
                  onClose();
                  navigate(paths.dashboard.simulate.environmentDetail(env.id));
                }}
              >
                Open environment
              </TextLink>
            )}
            {canLock ? (
              <Tooltip arrow title={perm.lock}>
                <span>
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={!!perm.lock}
                    onClick={() => setDialog("lock")}
                    sx={{ color: "text.primary", borderColor: "divider" }}
                  >
                    {`Lock ${shown(checks.version)}`}
                  </Button>
                </span>
              </Tooltip>
            ) : null}
          </Stack>
        )}
      </Part>

      <Part n={4} title="Attempts">
        <Box sx={{ typography: "s2" }}>
          {env && locked ? (
            <RlCostLine envState={envState} patch={patch} tasks={tasks} />
          ) : (
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              Set once the release is locked
            </Typography>
          )}
        </Box>
      </Part>

      <Part n={5} title="Run name">
        <TextField
          size="small"
          fullWidth
          value={runName}
          disabled={!way}
          onChange={(e) => {
            setNameTouched(true);
            setName(e.target.value);
          }}
          error={nameTaken}
          helperText={nameTaken ? "A run already has this name" : " "}
          inputProps={{ "aria-label": "Run name", style: mono }}
          sx={compactInputSx}
        />
      </Part>
    </Stack>
  );

  const summary = env && pickedWay && (
    <Stack spacing={2}>
      <Box sx={BOX}>
        <KvRows
          keyWidth={110}
          rows={[
            { k: "Environment", v: env.name },
            { k: "Release", v: locked ? shown(locked.version) : "—" },
            {
              k: "Trains",
              v: `${RL_WAYS[way]} · ${pickedWay.label}`,
            },
            ...(hosted ? [{ k: "Model address", v: <Box component="span" sx={mono}>{address.trim()}</Box> }] : []),
            { k: "Tasks", v: `${tasks} training · ${split.test?.length || 0} held-out` },
            {
              k: "Attempts",
              v: `${(tasks * perTask).toLocaleString()} · ${perTask} per task`,
            },
            {
              k: "Cost",
              v: (
                <Tooltip arrow title={`${cost.each} credits per attempt · cancelled attempts are free`}>
                  <span>{`≈ ${credits.toLocaleString()} credits`}</span>
                </Tooltip>
              ),
            },
            { k: "Run name", v: <Box component="span" sx={mono}>{runName}</Box> },
            {
              k: "Trainer key",
              v: keyLive ? (
                <Box component="span" sx={mono}>{key.masked}</Box>
              ) : (
                <Box component="span" sx={{ color: "status.warning.fg" }}>
                  {key ? "Revoked" : "None yet"}
                </Box>
              ),
              action: !keyLive && (
                <Tooltip arrow title={perm.key}>
                  <span>
                    <TextLink disabled={!!perm.key} onClick={createKey}>
                      Create key
                    </TextLink>
                  </span>
                </Tooltip>
              ),
            },
          ]}
        />
      </Box>
      <Box>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.75 }}>
          {hosted
            ? "What Start sends · we run your agent and call your model"
            : "Run this where your trainer runs · attempts land in this run"}
        </Typography>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1}
          sx={{ ...BOX, px: 1.5, py: 1, bgcolor: "background.neutral" }}
        >
          <Typography
            component="pre"
            sx={{
              ...mono,
              typography: "s3",
              m: 0,
              flex: 1,
              minWidth: 0,
              whiteSpace: "pre-wrap",
              wordBreak: "break-all",
            }}
          >
            {command}
          </Typography>
          <CopyButton value={command} label="Copy command" />
        </Stack>
      </Box>
    </Stack>
  );

  return (
    <SideDrawer open={open} onClose={onClose} width={{ xs: "100%", sm: 560 }}>
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 2.5, py: 2, borderBottom: 1, borderColor: "divider" }}
        >
          {review && (
            <IconButton size="small" onClick={() => setReview(false)} aria-label="Back">
              <Iconify icon="solar:arrow-left-linear" width={16} />
            </IconButton>
          )}
          <Typography sx={{ flex: 1, fontSize: 16, lineHeight: "24px", fontWeight: 600 }}>
            {review ? "Review and start" : "New training run"}
          </Typography>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>

        <Box sx={{ px: 2.5, py: 2.5, flex: 1, minHeight: 0, overflowY: "auto" }}>
          {review ? summary : setup}
        </Box>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 2.5, py: 1.5, borderTop: 1, borderColor: "divider" }}
        >
          <Typography sx={{ typography: "s2", color: "text.secondary", flex: 1 }}>
            {env && locked && pickedWay
              ? `≈ ${credits.toLocaleString()} credits`
              : ""}
          </Typography>
          <Button
            size="small"
            onClick={review ? () => setReview(false) : onClose}
            sx={{ color: "text.secondary" }}
          >
            {review ? "Back" : "Cancel"}
          </Button>
          <Tooltip arrow title={review ? startBlocker : blocker}>
            <span>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={!!(review ? startBlocker : blocker)}
                onClick={review ? start : () => setReview(true)}
              >
                {review ? "Start training" : "Review"}
              </Button>
            </span>
          </Tooltip>
        </Stack>
      </Stack>

      {dialog === "lock" && env && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(checks.version)}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog === "key" && revealed && (
        <RlNewKeyDialog
          apiKey={revealed.api}
          secretKey={revealed.secret}
          onClose={() => setDialog(null)}
        />
      )}
    </SideDrawer>
  );
}
RlNewRunDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  /* Re-run: { envId, drive, address, fromRunId }. */
  initial: PropTypes.object,
  /* (envId, runId) once a run has started. */
  onStarted: PropTypes.func,
};
