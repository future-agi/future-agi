import PropTypes from "prop-types";
import { useEffect, useState } from "react";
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
  previousRunOf,
  testResultsOf,
  testRunPatch,
  testingOf,
} from "../../_mock/rlRuns";
import { RlScaleFacts } from "../RlScaleFacts";
import RlGuideDrawer from "../RlGuideDrawer";
import RlCompareView from "./RlCompareView";
import RlConnect from "./RlConnect";
import RlLockDialog from "./RlLockDialog";
import RlRunView from "./RlRunView";
import RlRunsTable from "./RlRunsTable";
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
  The RL training tab. Until the first training run arrives it is a guide of
  three steps — lock a release, connect your trainer, wait for the first
  session — so there is always one next thing to do. Once runs arrive it is
  the results: the runs, each scored on the test split in its own row, with
  the connection one click away. A run (?rlRun=) and a comparison
  (?rlCompare=a,b) open in place.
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

  const [guide, setGuide] = useState(false);
  const [confirm, setConfirm] = useState(null);
  const [showConnect, setShowConnect] = useState(false);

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
        <Box sx={{ p: 2 }}>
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
      <Box sx={{ p: 2 }}>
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

  /* ── Results: once a trainer has sent runs ── */
  if (locked && runs.length) {
    const tests = testResultsOf(env, envState, runs, now);
    const running = runs.filter((r) => r.status === "Running").length;
    const credits = runs.reduce((n, r) => n + r.credits, 0);
    return (
      <Box sx={{ p: 2 }}>
        <Stack spacing={2}>
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary", flex: 1 }}
            >
              {lockLine}
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {" · "}
              </Box>
              {keyLive ? (
                <Box component="span" sx={{ fontFamily: "monospace" }}>
                  {key.masked}
                </Box>
              ) : (
                <Box component="span" sx={{ color: "status.danger.fg" }}>
                  {key ? "Key revoked" : "No key"}
                </Box>
              )}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={() => setShowConnect((v) => !v)}
              endIcon={
                <Iconify
                  icon={
                    showConnect
                      ? "solar:alt-arrow-up-linear"
                      : "solar:alt-arrow-down-linear"
                  }
                  width={14}
                />
              }
              sx={OUTLINE}
            >
              Connection
            </Button>
          </Stack>

          <Collapse in={showConnect || !keyLive} unmountOnExit>
            <Stack spacing={1.5}>
              <RlConnect
                env={env}
                envState={envState}
                patch={patch}
                runs={runs}
                onOpenGuide={() => setGuide(true)}
              />
              <RlScaleFacts running={running} credits={credits} />
              <Stack direction="row" alignItems="center" spacing={1.5}>
                <Typography
                  sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}
                >
                  {earlier ||
                    `${version} stays fixed while it is locked, so rewards stay comparable.`}
                </Typography>
                {patch && (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => setConfirm("unlock")}
                    startIcon={
                      <Iconify
                        icon="solar:lock-keyhole-linear"
                        width={14}
                      />
                    }
                    sx={OUTLINE}
                  >
                    {`Unlock ${version}`}
                  </Button>
                )}
              </Stack>
            </Stack>
          </Collapse>

          {editedBanner}

          <Box>
            <Typography sx={{ typography: "s1", fontWeight: 600, mb: 1 }}>
              {`Training runs · ${runs.length}`}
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
            <RlRunsTable
              runs={runs}
              onOpen={(id) => setQuery({ rlRun: id })}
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
          </Box>
        </Stack>
        {dialogs}
      </Box>
    );
  }

  /* ── The guide: three steps, one to do at a time ── */
  const step = !locked ? 1 : !keyLive ? 2 : 3;
  return (
    <Box sx={{ p: 2 }}>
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
                <TextLink onClick={toSplit} disabled={!tasks}>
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
                        onClick={() => setConfirm("lock")}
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
            done={step > 2}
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
                env={env}
                envState={envState}
                patch={patch}
                runs={runs}
                onOpenGuide={() => setGuide(true)}
              />
            )}
          </Step>
          <Step
            n={3}
            active={step === 3}
            title="Your first training run"
            state={
              listening ? (
                <Stack
                  component="span"
                  direction="row"
                  alignItems="center"
                  spacing={0.75}
                >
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
                  <span>Listening for your trainer · runs show here</span>
                </Stack>
              ) : (
                "Runs, replays and test scores show here"
              )
            }
          />
        </Box>

        {editedBanner}
        {earlier && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {earlier}
          </Typography>
        )}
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
