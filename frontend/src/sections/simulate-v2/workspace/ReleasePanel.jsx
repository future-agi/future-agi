import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { SectionCard } from "../components/primitives";
import { catalogueOfEnv } from "../_mock/catalogue";
import {
  LOCK_NEEDS_BOTH,
  RELEASE_CHECKS,
  canLockSplit,
  checksStateOf,
  isRlEnv,
  rewardLabelOf,
  rlUnavailableReasonOf,
  runChecksPatch,
} from "../_mock/release";
import { envLabelOf } from "../_mock/envVersionKinds";
import RlLockDialog from "./rl/RlLockDialog";
import RlUnlockDialog from "./rl/RlUnlockDialog";
import useRlRuns from "./rl/useRlRuns";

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
  const [, setParams] = useSearchParams();
  const st = checksStateOf(env, envState);
  const locked = envState?.lockedRelease || null;
  const copied = envState?.copiedFromLocked || null;
  /* A public benchmark's release records its grader and scorer version (T30). */
  const bench = catalogueOfEnv(env)?.benchmark || null;
  /* Versions as the header names them, not the world's internal labels. */
  const shown = (label) => envLabelOf(env, envState, label);
  const [runningHere, setRunning] = useState(false);
  /* The environment page starts them by itself on a new version. */
  const running =
    runningHere ||
    envState?.releaseChecksRunning === st.version ||
    /* A first build runs them as its last step. */
    !!envState?.versionBuild?.first;
  /* Built from scratch and not saved yet: Save comes first, then Lock. */
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const [confirmLock, setConfirmLock] = useState(false);
  const [confirmUnlock, setConfirmUnlock] = useState(false);
  /* A lock needs both splits. */
  const bothSplits = canLockSplit(envState);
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
          <>
            {own && patch && (
              <Button
                size="small"
                variant="outlined"
                onClick={() => setConfirmUnlock(true)}
                sx={{
                  color: "text.primary",
                  borderColor: "divider",
                  flexShrink: 0,
                }}
              >
                Unlock
              </Button>
            )}
            {onCopy && !own && (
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
            )}
          </>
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
                    : !bothSplits
                      ? LOCK_NEEDS_BOTH
                      : ""
                }
              >
                <span>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    disabled={!patch || !st.ready || running || !bothSplits}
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

      {/* ── RL training: one line; it opens the RL training drawer
          (?rlSetup=1). An environment without one says why here, and only
          here. ── */}
      {isRlEnv(env) ? (
        <RlAccessRow
          env={env}
          envState={envState}
          unsaved={unsaved}
          onOpen={
            onGo
              ? () =>
                  setParams(
                    (prev) => {
                      const next = new URLSearchParams(prev);
                      next.set("rlSetup", "1");
                      return next;
                    },
                    { replace: true },
                  )
              : null
          }
        />
      ) : (
        <RlAccessRow
          env={env}
          envState={envState}
          unavailable={rlUnavailableReasonOf(env)}
        />
      )}

      {confirmLock && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(st.version)}
          onClose={() => setConfirmLock(false)}
        />
      )}
      {confirmUnlock && locked && (
        <RlUnlockDialog
          envState={envState}
          patch={patch}
          version={shown(locked.version)}
          onClose={() => setConfirmUnlock(false)}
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

/* The release's RL training, one line: locked → open, with its runs (the
   same list Runs › Training runs shows); not locked → what it needs first.
   Both open the RL training drawer. `unavailable` = this kind of
   environment has none: the reason, no button. */
function RlAccessRow({ env, envState, unsaved, onOpen, unavailable }) {
  const locked = unavailable ? null : envState.lockedRelease;
  const runs = useRlRuns(env, unavailable ? null : envState);
  const running = runs.filter((r) => r.status === "Running").length;
  const plural = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ borderTop: 1, borderColor: "divider", px: 1.5, py: 1.25 }}
    >
      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
        RL training
      </Typography>
      <Typography
        noWrap
        sx={{
          typography: "s3",
          color: locked ? "text.secondary" : "text.tertiary",
          flex: 1,
        }}
      >
        {unavailable ||
          (locked
            ? [
                `Open on ${envLabelOf(env, envState, locked.version)}`,
                runs.length ? plural(runs.length, "run") : null,
                running ? `${running} running` : null,
              ]
                .filter(Boolean)
                .join(" · ")
            : unsaved
              ? "Save this release, then lock it, so rewards stay comparable."
              : "Lock this release first, so rewards stay comparable.")}
      </Typography>
      {onOpen && (
        <Button
          size="small"
          variant="outlined"
          onClick={onOpen}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          Open RL training
        </Button>
      )}
    </Stack>
  );
}
RlAccessRow.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  unsaved: PropTypes.bool,
  onOpen: PropTypes.func,
  unavailable: PropTypes.string,
};
