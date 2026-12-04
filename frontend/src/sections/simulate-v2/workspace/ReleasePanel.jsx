import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { ConfirmDialog } from "src/components/custom-dialog";
import { SectionCard } from "../components/primitives";
import { catalogueOfEnv } from "../_mock/catalogue";
import {
  RELEASE_CHECKS,
  checksStateOf,
  RL_REFUSALS,
  TOOL_FORMATS,
  isToolFormat,
  lockPatch,
  orsCodeOf,
  openSessionPatch,
  rewardLabelOf,
  rlCodeOf,
  rlKeyPatch,
  runChecksPatch,
} from "../_mock/release";
import { envLabelOf } from "../_mock/envVersionKinds";
import { RlClientCode, RlScaleFacts } from "./RlScaleFacts";
import { RlKeyRow, RlRefusal, RlRewardLine, RlSessions } from "./RlAccessParts";
import RlGuideDrawer from "./RlGuideDrawer";
import SideDrawer from "../components/SideDrawer";

/*
  An environment release (catalogue.md, rl.md): five release checks gate
  Ready — it starts, it resets, the reference passes, a wrong answer fails,
  hidden checks don't leak. Until all five pass on this version it's Checks
  pending; an edit makes a new version, so the checks run again. A ready
  release can be locked: tasks, train/test splits and the scorer freeze so
  scores stay comparable, and only a locked release opens RL access.
*/
/* Where each check is fixed when it fails — the tab that holds what it tests. */
const FIX_OF = {
  starts: { label: "Open World & tools", tab: "world" },
  resets: { label: "Open World & tools", tab: "world" },
  reference: { label: "Add scenarios", tab: "scenarios" },
  wrong: { label: "Open Evaluations", tab: "evals" },
  leaks: { label: "Open Contract", tab: "contract" },
};
/* Why a check failed, when the result says. */
const WHY_OF = {
  reference: "There are no scenarios to run the reference answer against.",
};

export default function ReleasePanel({
  env,
  envState,
  patch,
  onCopy,
  onGo,
  own = false,
}) {
  const st = checksStateOf(env, envState);
  const locked = envState?.lockedRelease || null;
  const copied = envState?.copiedFromLocked || null;
  /* A public benchmark's release records its grader and scorer version (T30). */
  const bench = catalogueOfEnv(env)?.benchmark || null;
  /* Versions as the header names them, not the world's internal labels. */
  const shown = (label) => envLabelOf(env, envState, label);
  const [runningHere, setRunning] = useState(false);
  /* RL access opens over Overview; an old /rl link lands here with it open. */
  const { step } = useParams();
  const [rlOpen, setRlOpen] = useState(step === "rl");
  /* The environment page starts them by itself on a new version. */
  const running =
    runningHere ||
    envState?.releaseChecksRunning === st.version ||
    /* A first build runs them as its last step. */
    !!envState?.versionBuild?.first;
  /* Built from scratch and not saved yet: Save comes first, then Lock. */
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const [confirmLock, setConfirmLock] = useState(false);
  useEffect(() => {
    if (!running) return undefined;
    const t = setTimeout(() => {
      patch?.(runChecksPatch(env, envState));
      setRunning(false);
    }, 1600);
    return () => clearTimeout(t);
  }, [runningHere]); // eslint-disable-line react-hooks/exhaustive-deps
  const failed = RELEASE_CHECKS.filter(
    (c) => !running && st.results[c.id] === "failed",
  );

  const status = locked
    ? { label: "Locked", role: "neutral" }
    : running
      ? { label: "Checking", role: "neutral" }
      : st.ready
        ? /* Ready means saved and checked — never before Save. */
          unsaved
          ? { label: "Passed · not saved", role: "warning" }
          : { label: "Ready", role: "success" }
        : { label: "Checks pending", role: "warning" };

  const cell = { typography: "s2", py: 1, px: 1.5 };
  const head = {
    typography: "s3",
    color: "text.tertiary",
    py: 0.75,
    px: 1.5,
    fontWeight: 500,
  };

  return (
    <SectionCard
      title={`Release ${shown(locked?.version || st.version)}`}
      subtitle={
        locked
          ? own
            ? "Frozen so scores stay comparable."
            : "Frozen so scores stay comparable. Copy it to edit."
          : "These checks decide Ready"
      }
      action={
        <StatusBadge
          status={status.label}
          label={status.label}
          role={status.role}
        />
      }
      sx={{ mb: 3 }}
    >
      {/* A copy of a locked release is editable, and its scores don't line up with the locked ones. */}
      {copied && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ px: 1.5, py: 0.75, borderBottom: 1, borderColor: "divider" }}
        >
          <Iconify
            icon="solar:info-circle-linear"
            width={14}
            sx={{ color: "status.warning.fg", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Copy of a locked release · not comparable
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {`Scores don't line up with the locked release${copied.version ? ` ${copied.version}` : ""}.`}
          </Typography>
        </Stack>
      )}
      {/* ── the five release checks ── */}
      <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
        <Box component="thead">
          <Box component="tr" sx={{ borderBottom: 1, borderColor: "divider" }}>
            <Box component="th" sx={{ ...head, textAlign: "left", width: 180 }}>
              Check
            </Box>
            <Box component="th" sx={{ ...head, textAlign: "left" }}>
              What it proves
            </Box>
            <Box
              component="th"
              sx={{ ...head, textAlign: "right", width: 120 }}
            >
              Result
            </Box>
          </Box>
        </Box>
        <Box component="tbody">
          {RELEASE_CHECKS.map((c) => {
            const r = running ? "running" : st.results[c.id];
            return (
              <Box
                component="tr"
                key={c.id}
                sx={{ borderBottom: 1, borderColor: "divider" }}
              >
                <Box component="td" sx={{ ...cell, fontWeight: 500 }}>
                  {c.label}
                </Box>
                <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                  {c.proves}
                  {r === "failed" && (
                    <Box
                      component="div"
                      sx={{ color: "status.danger.fg", mt: 0.25 }}
                    >
                      {WHY_OF[c.id] || "It didn't hold on this version."}{" "}
                      {onGo && FIX_OF[c.id] && (
                        <Box
                          component="button"
                          type="button"
                          onClick={() => onGo(FIX_OF[c.id].tab)}
                          sx={{
                            border: 0,
                            p: 0,
                            background: "none",
                            cursor: "pointer",
                            font: "inherit",
                            fontWeight: 600,
                            color: "text.primary",
                            textDecoration: "underline",
                          }}
                        >
                          {FIX_OF[c.id].label}
                        </Box>
                      )}
                    </Box>
                  )}
                </Box>
                <Box
                  component="td"
                  sx={{
                    ...cell,
                    textAlign: "right",
                    color:
                      r === "passed"
                        ? "status.success.fg"
                        : r === "failed"
                          ? "status.danger.fg"
                          : "text.tertiary",
                  }}
                >
                  {r === "passed"
                    ? "Passed"
                    : r === "failed"
                      ? "Failed"
                      : r === "running"
                        ? "Checking…"
                        : "Pending"}
                </Box>
              </Box>
            );
          })}
        </Box>
      </Box>

      {/* ── what to do next ── */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 1.5, py: 1.25 }}
      >
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {locked
            ? `Locked ${new Date(locked.at).toLocaleDateString(undefined, { day: "numeric", month: "short" })} · train ${locked.splits.train.length} · test ${locked.splits.test.length} scenarios · scorer ${rewardLabelOf(locked.rewardVersion)}${bench ? ` · grader ${bench.name} @ ${bench.pin}` : ""}.${own ? ` Edits make a new version; release ${shown(locked.version)} stays locked.` : " A copy is editable but not comparable."}`
            : st.stale
              ? `Checks last ran on ${shown(st.checkedVersion)}. This is ${shown(st.version)}, so they run again.`
              : running
                ? `Checking ${shown(st.version)} — this takes a few seconds and runs by itself for every new version.`
                : st.ready
                  ? unsaved
                    ? `All passed. Save it as ${shown(st.version)} above — a saved release can then be locked.`
                    : "All passed. Lock to freeze tasks, splits and the scorer."
                  : failed.length
                    ? `${failed.length} check${failed.length === 1 ? "" : "s"} failed — fix ${failed.length === 1 ? "it" : "them"}, then run the checks again.`
                    : "The checks run by themselves once this version is built. Nothing is shown as Ready until all five pass."}
        </Typography>
        {locked ? (
          onCopy &&
          !own && (
            <Button
              size="small"
              variant="outlined"
              onClick={onCopy}
              startIcon={<Iconify icon="solar:copy-linear" width={14} />}
              sx={{
                color: "text.primary",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              Copy to edit
            </Button>
          )
        ) : (
          <>
            <Button
              size="small"
              variant="outlined"
              disabled={!patch || running}
              onClick={() => setRunning(true)}
              sx={{
                color: "text.primary",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              {st.checkedVersion ? "Run checks again" : "Run checks"}
            </Button>
            {/* Disabled says why: a release locks only once all five pass. */}
            {!unsaved && (
              <Tooltip
                arrow
                title={
                  !st.ready && !running
                    ? st.stale
                      ? `The checks passed on ${shown(st.checkedVersion)}, not this version. Run them again; all five must pass to lock.`
                      : "Run the checks first — all five must pass before this release can be locked."
                    : ""
                }
              >
                <span>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    disabled={!patch || !st.ready || running}
                    onClick={() => setConfirmLock(true)}
                    startIcon={
                      <Iconify icon="solar:lock-keyhole-linear" width={14} />
                    }
                    sx={{ flexShrink: 0 }}
                  >
                    Lock this release
                  </Button>
                </span>
              </Tooltip>
            )}
          </>
        )}
      </Stack>

      {/* ── RL access: part of the release it depends on ── */}
      <RlAccessRow
        env={env}
        envState={envState}
        unsaved={unsaved}
        onManage={() => setRlOpen(true)}
      />
      {locked && (
        <RlAccessDrawer
          open={rlOpen}
          onClose={() => setRlOpen(false)}
          env={env}
          envState={envState}
          patch={patch}
        />
      )}

      {confirmLock && (
        <ConfirmDialog
          open
          onClose={() => setConfirmLock(false)}
          PaperProps={{ sx: { maxWidth: 480 } }}
          title={`Lock release ${shown(st.version)}?`}
          content={
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Fixes which scenarios are train and which are test, hides the test
              answers, and pins the scorer. Before locking you can still move
              scenarios between train and test or change the scorer; after, you
              can&apos;t.
            </Typography>
          }
          action={
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => {
                setConfirmLock(false);
                patch?.(lockPatch(env, envState));
              }}
            >
              Lock release
            </Button>
          }
        />
      )}
    </SectionCard>
  );
}
ReleasePanel.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  onCopy: PropTypes.func,
  /* Opens the tab that fixes a failed check. */
  onGo: PropTypes.func,
  /* The user's own environment: no Copy to edit; edits make a new version. */
  own: PropTypes.bool,
};

/* The release's RL access, one line: locked → open, with its keys and
   sessions and Manage; not locked → what it needs first. */
function RlAccessRow({ env, envState, unsaved, onManage }) {
  const locked = envState.lockedRelease;
  const sessions = envState.rlSessions || [];
  const running = sessions.filter((x) => x.status === "Running").length;
  const plural = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ borderTop: 1, borderColor: "divider", px: 1.5, py: 1.25 }}
    >
      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
        RL access
      </Typography>
      {locked ? (
        <>
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
          >
            {[
              `Open on release ${envLabelOf(env, envState, locked.version)}`,
              sessions.length ? plural(sessions.length, "session") : null,
              running ? `${running} running` : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            onClick={onManage}
            sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
          >
            Manage
          </Button>
        </>
      ) : (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {unsaved
            ? "Save this release, then lock it, so rewards stay comparable."
            : "Lock this release first, so rewards stay comparable."}
        </Typography>
      )}
    </Stack>
  );
}
RlAccessRow.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  unsaved: PropTypes.bool,
  onManage: PropTypes.func,
};

/* Everything a trainer needs on a locked release: split, tool format, the
   reward, a workspace key, the code, and the sessions it ran. */
function RlAccessDrawer({ open, onClose, env, envState, patch }) {
  const [split, setSplit] = useState("train");
  const locked = envState.lockedRelease;
  return (
    <SideDrawer open={open} onClose={onClose} width={720}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              RL access
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {`Locked release ${envLabelOf(env, envState, locked.version)} · ${env?.name || "this environment"}`}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          <RlAccess
            env={env}
            envState={envState}
            patch={patch}
            split={split}
            onSplit={setSplit}
          />
        </Box>
      </Box>
    </SideDrawer>
  );
}
RlAccessDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
};

function RlAccess({ env, envState, patch, split, onSplit }) {
  const locked = envState.lockedRelease;
  const keys = envState.rlKeys || [];
  const sessions = envState.rlSessions || [];
  const credits = sessions.reduce((n, s) => n + (s.credits || 0), 0);
  /* Demo: ?rl=capacity or ?rl=credits refuses new sessions; ?rl_format=x is unknown. */
  const [params] = useSearchParams();
  const refusal = RL_REFUSALS[params.get("rl")] || null;
  const format = envState.rlToolFormat || params.get("rl_format") || "openai";
  const reward = rewardLabelOf(locked.rewardVersion);
  const badFormat = !isToolFormat(format);
  const running = sessions.filter((s) => s.status === "Running").length;
  const [guide, setGuide] = useState(false);
  return (
    <Stack spacing={1.5}>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        Your own trainer and model; we run the world, the simulated people and
        the reward. Sessions use the same credits as simulations.
      </Typography>
      <Stack direction="row" spacing={1.5} alignItems="center" flexWrap="wrap">
        <TextField
          select
          size="small"
          value={split}
          onChange={(e) => onSplit(e.target.value)}
          inputProps={{ "aria-label": "Split" }}
          sx={{ minWidth: 200 }}
        >
          <MenuItem value="train">
            {`Train · ${locked.splits.train.length} tasks`}
          </MenuItem>
          <MenuItem value="test">
            {`Test · ${locked.splits.test.length} tasks`}
          </MenuItem>
        </TextField>
        <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
          {split === "test"
            ? "Test tasks are listed for evaluation; their answers and hidden checks are never returned."
            : "Train tasks are for learning; the reward comes from sub-goal checks and judged criteria."}
        </Typography>
      </Stack>

      <RlRefusal refusal={refusal} />

      <TextField
        select
        size="small"
        label="Tool format"
        value={format}
        error={badFormat}
        helperText={
          badFormat
            ? `Unknown format "${format}". Use OpenAI tools, Anthropic tools or MCP.`
            : undefined
        }
        onChange={(e) => patch?.({ rlToolFormat: e.target.value })}
        SelectProps={{
          renderValue: (v) => TOOL_FORMATS.find((f) => f.id === v)?.label || v,
        }}
        sx={{ minWidth: 200, alignSelf: "flex-start" }}
      >
        {badFormat && (
          <MenuItem value={format} disabled>
            {format}
          </MenuItem>
        )}
        {TOOL_FORMATS.map((f) => (
          <MenuItem key={f.id} value={f.id}>
            {f.label}
          </MenuItem>
        ))}
      </TextField>
      {/* The reward can't be farmed (T32): a negative control repeats an
          action and must earn nothing more. */}
      <RlRewardLine
        reward={reward}
        release={envLabelOf(env, envState, locked.version)}
      />

      <RlKeyRow
        created={keys}
        disabled={!patch}
        onCreate={() => {
          const p = rlKeyPatch(envState, split);
          patch?.(p);
          return p.rlKeys[0];
        }}
      />

      <RlClientCode
        sdk={rlCodeOf(env, envState, split, badFormat ? "openai" : format)}
        ors={orsCodeOf(env.id, locked.version, split)}
      />

      {/* At scale (T46): many sessions, never sharing a world, on credits. */}
      <RlScaleFacts
        running={running}
        credits={credits}
        action={
          <>
            <Typography
              sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
            >
              The full loop on this environment: many sessions at once, then the
              test split.
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={() => setGuide(true)}
              startIcon={<Iconify icon="solar:book-2-linear" width={16} />}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Read the guide
            </Button>
          </>
        }
      />
      <RlGuideDrawer
        open={guide}
        onClose={() => setGuide(false)}
        env={env}
        envState={envState}
      />

      <RlSessions
        sessions={sessions}
        releaseOf={(s) =>
          envLabelOf(env, envState, s.release || locked.version)
        }
        tryDisabled={!patch || !!refusal}
        onTry={() => patch?.(openSessionPatch(envState, split, reward))}
      />
    </Stack>
  );
}
RlAccess.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  split: PropTypes.string.isRequired,
  onSplit: PropTypes.func.isRequired,
};
