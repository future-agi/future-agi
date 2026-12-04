import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  Collapse,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import {
  LOCK_NEEDS_BOTH,
  activeKeyOf,
  canLockSplit,
  checksStateOf,
  rewardLabelOf,
  runChecksPatch,
  splitOf,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  costEstimateOf,
  previousRunOf,
  testResultsOf,
  testRunPatch,
  testingOf,
} from "../../_mock/rlRuns";
import RlGuideDrawer from "../RlGuideDrawer";
import RlCompareView from "./RlCompareView";
import RlConnect from "./RlConnect";
import RlLockDialog from "./RlLockDialog";
import RlRunView from "./RlRunView";
import RlRunsTable from "./RlRunsTable";
import RlSplitDrawer from "./RlSplitDrawer";
import RlUnlockDialog from "./RlUnlockDialog";
import useRlRuns from "./useRlRuns";
import { TextLink } from "./RlParts";
import { dateText, earlierLocksText } from "./rlFormat";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/* One step of the guide: its number (a tick once done), name, state on the
   right, and its body while it is the step to do. */
function Step({ n, done, active, title, state, stateColor, action, children }) {
  return (
    <Box sx={{ borderTop: n > 1 ? 1 : 0, borderColor: "divider" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 1.5, minHeight: 44 }}
      >
        <Box
          sx={{
            width: 20,
            height: 20,
            borderRadius: "50%",
            flexShrink: 0,
            display: "grid",
            placeItems: "center",
            typography: "s3",
            fontVariantNumeric: "tabular-nums",
            border: 1,
            borderColor: done
              ? "status.success.fg"
              : active
                ? "text.primary"
                : "divider",
            color: done
              ? "status.success.fg"
              : active
                ? "text.primary"
                : "text.tertiary",
          }}
        >
          {done ? <Iconify icon="solar:check-read-linear" width={12} /> : n}
        </Box>
        <Typography
          sx={{
            typography: "s2",
            fontWeight: active ? 600 : 500,
            color: done || active ? "text.primary" : "text.tertiary",
            width: 200,
            flexShrink: 0,
          }}
        >
          {title}
        </Typography>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            flex: 1,
            minWidth: 0,
            color:
              stateColor ||
              (active || done ? "text.secondary" : "text.tertiary"),
          }}
        >
          {state}
        </Typography>
        {action}
      </Stack>
      {children && <Box sx={{ pl: 6.5, pr: 1.5, pb: 1.5 }}>{children}</Box>}
    </Box>
  );
}
Step.propTypes = {
  n: PropTypes.number.isRequired,
  done: PropTypes.bool,
  active: PropTypes.bool,
  title: PropTypes.string.isRequired,
  state: PropTypes.node,
  stateColor: PropTypes.string,
  action: PropTypes.node,
  children: PropTypes.node,
};

/*
  The RL training tab, one page: a Setup box (an accordion) with two steps —
  lock a release, connect your trainer — then the training runs right below
  it, each scored on the test split in its own row. Setup is open until a
  trainer has sent runs, then folds to a one-line summary. Before the first
  run the runs section says it is listening. A run (?rlRun=) and a
  comparison (?rlCompare=a,b) open in place.
*/
export default function RlTrainingView({ env, envState, patch, onGo }) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const locked = envState?.lockedRelease || null;
  const key = activeKeyOf(envState);
  const keyLive = !!key && !key.revokedAt;
  /* Waiting for the first session: look for it every few seconds. */
  const listeningFor = locked && keyLive;
  const runs = useRlRuns(env, envState, listeningFor ? 3000 : undefined);
  const listening = listeningFor && runs.length === 0;

  /* Opening a run or a comparison starts at its top (the back arrow is
     there); going back returns to where you were in the list. */
  const rootRef = useRef(null);
  const listScroll = useRef(0);
  const openedId = params.get("rlRun") || params.get("rlCompare") || null;
  useEffect(() => {
    let el = rootRef.current?.parentElement || null;
    while (el && !/(auto|scroll)/.test(getComputedStyle(el).overflowY))
      el = el.parentElement;
    if (!el) return;
    if (openedId) {
      el.scrollTop = 0;
    } else {
      el.scrollTop = listScroll.current;
    }
  }, [openedId]);
  const rememberScroll = () => {
    let el = rootRef.current?.parentElement || null;
    while (el && !/(auto|scroll)/.test(getComputedStyle(el).overflowY))
      el = el.parentElement;
    listScroll.current = el?.scrollTop || 0;
  };

  const [guide, setGuide] = useState(false);
  /* Review split opens in a drawer here, so the flow stays on this tab. */
  const [splitOpen, setSplitOpen] = useState(false);
  const [confirm, setConfirm] = useState(null);
  /* The setup accordion: null = follow the default (open until a trainer
     has sent runs). Locking or creating a key pins it open, so it never
     folds under you while you work in it; your toggle decides after that. */
  const [setupOpen, setSetupOpen] = useState(null);

  /* A test run ends in seconds: tick while one is going. */
  const [now, setNow] = useState(() => Date.now());
  const testingCount = Object.keys(testingOf(envState, now)).length;
  useEffect(() => {
    if (!testingCount) return undefined;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [testingCount]);

  const setQuery = (changes) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        Object.entries(changes).forEach(([k, v]) =>
          v == null ? next.delete(k) : next.set(k, v),
        );
        return next;
      },
      { replace: false },
    );
  const find = (id) => runs.find((r) => r.id === id) || null;
  const back = () => setQuery({ rlRun: null, rlCompare: null });

  /* ── A run or a comparison, in place ── */
  const [cmpA, cmpB] = (params.get("rlCompare") || "").split(",");
  if (locked && find(cmpA)) {
    const a = find(cmpA);
    /* Only a run of the same way in is compared. */
    const other = find(cmpB);
    const b = other?.way === a.way ? other : previousRunOf(runs, a);
    if (b)
      return (
        <Box ref={rootRef} sx={{ p: 2 }}>
          <RlCompareView
            a={a}
            b={b}
            runs={runs}
            onBack={back}
            onPick={(x, y) => setQuery({ rlCompare: `${x},${y}`, rlRun: null })}
          />
        </Box>
      );
  }
  const runId = params.get("rlRun");
  if (locked && find(runId)) {
    return (
      <Box ref={rootRef} sx={{ p: 2 }}>
        <RlRunView
          env={env}
          envState={envState}
          run={find(runId)}
          runs={runs}
          onBack={back}
          onCompare={(x, y) =>
            setQuery({ rlCompare: `${x},${y}`, rlRun: null })
          }
        />
      </Box>
    );
  }

  /* ── The release: checks, split, lock ── */
  const shown = (label) => envLabelOf(env, envState, label);
  const st = checksStateOf(env, envState);
  const split = splitOf(envState);
  const tasks = split.train.length + split.test.length;
  const checksRunning =
    envState?.releaseChecksRunning === st.version ||
    !!envState?.versionBuild?.first;
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const failed = Object.values(st.results).filter((r) => r === "failed").length;
  const bothSplits = canLockSplit(envState);
  const lockHint = unsaved
    ? "Save this release first"
    : !st.ready && !checksRunning
      ? "All five checks must pass"
      : !bothSplits
        ? LOCK_NEEDS_BOTH
        : "";
  const canLock =
    !!patch && st.ready && !checksRunning && !unsaved && bothSplits;
  const earlier = earlierLocksText(env, envState);
  const version = locked ? shown(locked.version) : shown(st.version);
  const lockLine = locked
    ? [
        version,
        `locked ${dateText(locked.at)}`,
        `Train ${locked.splits.train.length}`,
        `Test ${locked.splits.test.length}`,
        `Reward ${rewardLabelOf(locked.rewardVersion)}`,
      ].join(" · ")
    : null;
  /* Edits since the lock: training stays on the locked version. */
  const edited = locked && st.version !== locked.version;
  const lockAgain = () => {
    if (st.ready) return setConfirm("lock");
    const next = { ...envState, ...runChecksPatch(env, envState) };
    patch?.(runChecksPatch(env, envState));
    if (checksStateOf(env, next).ready) setConfirm("lock");
    else onGo("overview");
    return null;
  };
  const toSplit = () =>
    navigate(
      `${paths.dashboard.simulate.environmentStep(env.id, "scenarios")}?split=all`,
    );

  const dialogs = (
    <>
      <RlSplitDrawer
        open={splitOpen}
        onClose={() => setSplitOpen(false)}
        envState={envState}
        patch={patch}
        version={version}
        onOpenScenarios={toSplit}
      />
      <RlGuideDrawer
        open={guide}
        onClose={() => setGuide(false)}
        env={env}
        envState={envState}
      />
      {confirm === "lock" && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(st.version)}
          onClose={() => setConfirm(null)}
        />
      )}
      {confirm === "unlock" && locked && (
        <RlUnlockDialog
          envState={envState}
          patch={patch}
          version={version}
          onClose={() => setConfirm(null)}
        />
      )}
    </>
  );

  const editedBanner = edited && patch && (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        px: 1.5,
        minHeight: 40,
      }}
    >
      <Iconify
        icon="solar:info-circle-linear"
        width={14}
        sx={{ color: "status.warning.fg", flexShrink: 0 }}
      />
      <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
        {`${shown(st.version)} has edits · training stays on ${version}`}
      </Typography>
      <Tooltip arrow title={bothSplits ? "" : LOCK_NEEDS_BOTH}>
        <span>
          <Button
            size="small"
            variant="outlined"
            disabled={!bothSplits}
            onClick={lockAgain}
            startIcon={<Iconify icon="solar:lock-keyhole-linear" width={14} />}
            sx={OUTLINE}
          >
            {`Lock ${shown(st.version)}`}
          </Button>
        </span>
      </Tooltip>
    </Stack>
  );

  /* ── One page: the setup box (an accordion), then the training runs ── */
  const step = !locked ? 1 : !keyLive ? 2 : 3;
  const setupDone = step === 3;
  const open = setupOpen ?? !(setupDone && runs.length > 0);
  const cost = costEstimateOf(envState);
  const summary = [
    locked
      ? `${version} locked ${dateText(locked.at)}`
      : `${version} not locked`,
    locked
      ? `Train ${locked.splits.train.length} · Test ${locked.splits.test.length}`
      : null,
    /* The key only matters once there is a lock to train on. */
    !locked
      ? null
      : keyLive
        ? `key ${key.masked}`
        : key
          ? "key revoked"
          : "no key yet",
    locked ? `≈ ${cost.credits.toLocaleString()} credits per run` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const tests = testResultsOf(env, envState, runs, now);
  const running = runs.filter((r) => r.status === "Running").length;
  const credits = runs.reduce((n, r) => n + r.credits, 0);

  return (
    <Box ref={rootRef} sx={{ p: 2 }}>
      <Stack spacing={2}>
        <Box>
          <Typography sx={{ typography: "s1", fontWeight: 600 }}>
            Train your model on this environment
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Your trainer calls this environment. We run the world and score
            every attempt.
          </Typography>
        </Box>

        <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
          {/* The accordion's head: what is set up, in one line. */}
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            role="button"
            tabIndex={0}
            aria-expanded={open}
            onClick={() => setSetupOpen(!open)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                setSetupOpen(!open);
              }
            }}
            sx={{
              px: 1.5,
              minHeight: 44,
              cursor: "pointer",
              borderBottom: open ? 1 : 0,
              borderColor: "divider",
              "&:hover": { bgcolor: "action.hover" },
              "&:focus-visible": { outline: 2, outlineColor: "primary.main" },
            }}
          >
            {/* Same 20px slot as the step circles, so the columns line up. */}
            <Box
              sx={{
                width: 20,
                flexShrink: 0,
                display: "grid",
                placeItems: "center",
              }}
            >
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={16}
                sx={{
                  color: "text.secondary",
                  transform: open ? "none" : "rotate(-90deg)",
                  transition: "transform 150ms ease",
                }}
              />
            </Box>
            <Typography
              sx={{
                typography: "s2",
                fontWeight: 600,
                width: 200,
                flexShrink: 0,
              }}
            >
              Setup
            </Typography>
            <Typography
              noWrap
              sx={{
                typography: "s2",
                color: "text.secondary",
                flex: 1,
                minWidth: 0,
              }}
            >
              {summary}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                flexShrink: 0,
                color: setupDone ? "status.success.fg" : "text.tertiary",
              }}
            >
              {setupDone ? "Done" : `Step ${step} of 2`}
            </Typography>
          </Stack>

          <Collapse in={open} unmountOnExit>
            <Step
              n={1}
              done={!!locked}
              active={step === 1}
              title="Lock a release"
              state={
                locked
                  ? lockLine
                  : `${version} · checks ${st.ready ? "5 of 5 passed" : failed ? `${failed} failed` : "pending"} · Train ${split.train.length} · Test ${split.test.length}`
              }
              stateColor={!locked && failed ? "status.danger.fg" : undefined}
              action={
                locked
                  ? patch && (
                      <TextLink onClick={() => setConfirm("unlock")}>
                        Unlock
                      </TextLink>
                    )
                  : null
              }
            >
              {step === 1 && (
                <Stack direction="row" alignItems="center" spacing={1.5}>
                  <Typography
                    sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}
                  >
                    {tasks
                      ? "Locking fixes the tasks, the split and the scorer, so rewards stay comparable."
                      : "Add scenarios first: each one is a task."}
                  </Typography>
                  {!st.ready && (
                    <TextLink onClick={() => onGo("overview")}>
                      View checks
                    </TextLink>
                  )}
                  <TextLink
                    onClick={() => setSplitOpen(true)}
                    disabled={!tasks}
                  >
                    Review split
                  </TextLink>
                  {patch && (
                    <Tooltip arrow title={lockHint}>
                      <span>
                        <Button
                          size="small"
                          variant="contained"
                          color="primary"
                          disabled={!canLock}
                          onClick={() => {
                            setSetupOpen(true);
                            setConfirm("lock");
                          }}
                          startIcon={
                            <Iconify
                              icon="solar:lock-keyhole-linear"
                              width={14}
                            />
                          }
                        >
                          {`Lock ${version}`}
                        </Button>
                      </span>
                    </Tooltip>
                  )}
                </Stack>
              )}
            </Step>
            <Step
              n={2}
              done={setupDone}
              active={step === 2}
              title="Connect your trainer"
              state={
                step < 2
                  ? "Key and command, once locked"
                  : keyLive
                    ? `Key ${key.masked}`
                    : key
                      ? "Key revoked · create a new one"
                      : "Create a key, then run the command"
              }
            >
              {step >= 2 && (
                <RlConnect
                  onKeyCreated={() => setSetupOpen(true)}
                  env={env}
                  envState={envState}
                  patch={patch}
                  runs={runs}
                  onOpenGuide={() => setGuide(true)}
                />
              )}
            </Step>
            {earlier && (
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  px: 1.5,
                  py: 1,
                  borderTop: 1,
                  borderColor: "divider",
                }}
              >
                {earlier}
              </Typography>
            )}
          </Collapse>
        </Box>

        {editedBanner}

        {/* ── The training runs, always right below setup ── */}
        <Box>
          <Typography sx={{ typography: "s1", fontWeight: 600, mb: 1 }}>
            {runs.length ? `Training runs · ${runs.length}` : "Training runs"}
            {running > 0 && (
              <Box
                component="span"
                sx={{
                  typography: "s2",
                  fontWeight: 400,
                  color: "text.secondary",
                }}
              >
                {` · ${running} running`}
              </Box>
            )}
          </Typography>
          {runs.length ? (
            <RlRunsTable
              runs={runs}
              onOpen={(id) => {
                rememberScroll();
                setQuery({ rlRun: id });
              }}
              tests={tests}
              now={now}
              onScore={
                patch
                  ? (run) => {
                      const at = Date.now();
                      patch(testRunPatch(env, envState, run, at));
                      setNow(at);
                    }
                  : null
              }
            />
          ) : (
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="center"
              spacing={0.75}
              sx={{
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
                minHeight: 72,
                px: 2,
              }}
            >
              {listening && (
                <Box
                  component="span"
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor: "status.success.fg",
                    "@keyframes rl-listen": { "50%": { opacity: 0.3 } },
                    animation: "rl-listen 1.6s ease-in-out infinite",
                  }}
                />
              )}
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {listening
                  ? "Listening for your trainer · runs, replays and test scores show here"
                  : step === 1
                    ? "No runs yet · lock a release, then connect your trainer"
                    : "No runs yet · create a key, then run the command"}
              </Typography>
            </Stack>
          )}
        </Box>
      </Stack>
      {dialogs}
    </Box>
  );
}
RlTrainingView.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no lock, key or test changes. */
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
};
