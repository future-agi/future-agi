import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  LOCK_NEEDS_BOTH,
  activeKeyOf,
  canLockSplit,
  checksStateOf,
  runChecksPatch,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  baselineOf,
  previousRunOf,
  testResultsOf,
  testRunPatch,
  testingOf,
  untaggedRunOf,
} from "../../_mock/rlRuns";
import RlCompareView from "./RlCompareView";
import RlGradingDrawer from "./RlGradingDrawer";
import RlTroubleDrawer from "./RlTroubleDrawer";
import RlEarlierLocksDrawer from "./RlEarlierLocksDrawer";
import RlExamDialog from "./RlExamDialog";
import RlLockDialog from "./RlLockDialog";
import RlRunView from "./RlRunView";
import RlRunsTable from "./RlRunsTable";
import useRlRuns from "./useRlRuns";
import { TextLink } from "./RlParts";
import { dateText, earlierLocksText, rlRunIdentityOf } from "./rlFormat";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/*
  Runs › Training runs (Nikhil, 8 Dec): each run your trainer sends, scored on
  the test split in its own row. How to connect a trainer is the RL training
  drawer (the header button); the empty list offers it. Before the first run,
  with a lock and a key, it says it is listening. A run (?rlRun=) and a
  comparison (?rlCompare=a,b) open in place.
*/
export default function RlTrainingView({
  env,
  envState,
  patch,
  onGo,
  onSetup,
}) {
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
  const scroller = () => {
    let el = rootRef.current?.parentElement || null;
    while (el && !/(auto|scroll)/.test(getComputedStyle(el).overflowY))
      el = el.parentElement;
    return el;
  };
  useEffect(() => {
    const el = scroller();
    if (!el) return;
    el.scrollTop = openedId ? 0 : listScroll.current;
  }, [openedId]);
  const rememberScroll = () => {
    listScroll.current = scroller()?.scrollTop || 0;
  };

  /* The help drawers: "grading" (How grading works), "trouble" or "earlier". */
  const [help, setHelp] = useState(null);
  const [confirm, setConfirm] = useState(null);
  /* A model checkpoint being scored on test. */
  const [exam, setExam] = useState(null);
  /* Attempts sent with no run name: a first row of their own. */
  const hasRuns = runs.length > 0;
  const untagged = useMemo(
    () => (hasRuns ? untaggedRunOf(env, envState, Date.now()) : null),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [hasRuns, env?.id, envState?.lockedRelease, envState?.scenarios],
  );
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
  const find = (id) =>
    runs.find((r) => r.id === id) ||
    (untagged && id === untagged.id ? untagged : null) ||
    null;
  const back = () => setQuery({ rlRun: null, rlCompare: null });
  const shownVersion = (label) => envLabelOf(env, envState, label);
  /* Runs picked in the list to compare, like simulation runs. */
  const [selected, setSelected] = useState([]);
  const toggle = (id) =>
    setSelected((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );

  /* ── A run or a comparison, in place ── */
  /* ?rlCompare=a,b,… — two or more runs of one way in, earliest first (the
     baseline). One id alone compares it with the run before it. */
  const identity = rlRunIdentityOf(runs);
  const picked = (params.get("rlCompare") || "")
    .split(",")
    .map(find)
    .filter(Boolean);
  const sameWay = picked.filter((r) => r.way === picked[0]?.way);
  const compared =
    sameWay.length === 1 && previousRunOf(runs, sameWay[0])
      ? [previousRunOf(runs, sameWay[0]), sameWay[0]]
      : sameWay;
  if (locked && compared.length >= 2) {
    const ordered = [...compared].sort(
      (x, y) => Date.parse(x.startedAt) - Date.parse(y.startedAt),
    );
    return (
      <Box ref={rootRef} sx={{ p: 2 }}>
        <RlCompareView
          runs={ordered}
          all={runs}
          identity={identity}
          subtitle={`${shownVersion(locked.version)} locked ${dateText(locked.at)}`}
          onBack={back}
          onChange={(next) =>
            setQuery({ rlCompare: next.join(","), rlRun: null })
          }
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

  const shown = (label) => envLabelOf(env, envState, label);
  const st = checksStateOf(env, envState);
  const bothSplits = canLockSplit(envState);
  const earlier = earlierLocksText(env, envState);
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
  const tests = testResultsOf(env, envState, runs, now);
  const base = baselineOf(envState);

  return (
    <Box ref={rootRef} sx={{ p: 2 }}>
      <Stack spacing={2}>
        {/* One line on what these are, so they never read as Epochs (those
            improve your agent). */}
        <Stack direction="row" alignItems="center" spacing={1}>
          <Typography
            noWrap
            sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
          >
            Your trainer improving a model on this environment · each run scored
            on the test split
          </Typography>
          <TextLink onClick={() => setHelp("grading")} sx={{ flexShrink: 0 }}>
            How grading works
          </TextLink>
        </Stack>

        {edited && patch && (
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
              {`${shown(st.version)} has edits · training stays on ${shown(locked.version)}`}
            </Typography>
            <Tooltip arrow title={bothSplits ? "" : LOCK_NEEDS_BOTH}>
              <span>
                <Button
                  size="small"
                  variant="outlined"
                  disabled={!bothSplits}
                  onClick={lockAgain}
                  startIcon={
                    <Iconify icon="solar:lock-keyhole-linear" width={14} />
                  }
                  sx={OUTLINE}
                >
                  {`Lock ${shown(st.version)}`}
                </Button>
              </span>
            </Tooltip>
          </Stack>
        )}

        {runs.length > 1 && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ minHeight: 32 }}
          >
            <Typography
              sx={{
                typography: "s2",
                color: "text.secondary",
                flex: 1,
                minWidth: 0,
              }}
            >
              Select two or more runs to compare
            </Typography>
            {selected.length > 0 && (
              <>
                <Typography
                  sx={{ typography: "s2", color: "text.secondary", mr: 0.5 }}
                >
                  {`${selected.length} selected`}
                </Typography>
                {(() => {
                  const ways = new Set(
                    selected.map((id) => find(id)?.way).filter(Boolean),
                  );
                  const why =
                    selected.length < 2
                      ? "Pick one more run"
                      : ways.size > 1
                        ? "Pick runs of the same way in"
                        : "";
                  return (
                    <Tooltip arrow title={why}>
                      <span>
                        <Button
                          variant="contained"
                          color="primary"
                          size="small"
                          disabled={!!why}
                          onClick={() => {
                            rememberScroll();
                            setQuery({
                              rlCompare: selected.join(","),
                              rlRun: null,
                            });
                            setSelected([]);
                          }}
                          startIcon={
                            <Iconify
                              icon="solar:transfer-horizontal-linear"
                              width={16}
                            />
                          }
                        >
                          Compare
                        </Button>
                      </span>
                    </Tooltip>
                  );
                })()}
                <Tooltip arrow title="Clear selection">
                  <IconButton size="small" onClick={() => setSelected([])}>
                    <Iconify
                      icon="solar:close-linear"
                      width={16}
                      sx={{ color: "text.tertiary" }}
                    />
                  </IconButton>
                </Tooltip>
              </>
            )}
          </Stack>
        )}

        {runs.length ? (
          <RlRunsTable
            runs={runs}
            selected={selected}
            onToggle={toggle}
            identity={identity}
            onOpen={(id) => {
              rememberScroll();
              setQuery({ rlRun: id });
            }}
            tests={tests}
            now={now}
            untagged={untagged}
            baseline={base}
            onScore={
              patch
                ? (run) => {
                    /* A model checkpoint is scored through its address. */
                    if (run.way === "model") {
                      setExam(run);
                      return;
                    }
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
                : "No training runs yet"}
            </Typography>
            {!listening && onSetup && (
              <Button
                size="small"
                variant="outlined"
                onClick={onSetup}
                startIcon={<Iconify icon="solar:cpu-bolt-linear" width={14} />}
                sx={{ ...OUTLINE, ml: 1.5 }}
              >
                Set up RL training
              </Button>
            )}
          </Stack>
        )}

        {/* Earlier locks keep their scores: their runs open read-only. */}
        {earlier && (
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {earlier}
            </Typography>
            <TextLink onClick={() => setHelp("earlier")}>
              See their runs
            </TextLink>
          </Stack>
        )}

        <Box>
          <TextLink
            onClick={() => setHelp("trouble")}
            sx={{ typography: "s2", color: "text.secondary" }}
          >
            Something not working?
          </TextLink>
        </Box>
      </Stack>

      <RlGradingDrawer
        open={help === "grading"}
        onClose={() => setHelp(null)}
        env={env}
        envState={envState}
      />
      <RlEarlierLocksDrawer
        open={help === "earlier"}
        onClose={() => setHelp(null)}
        env={env}
        envState={envState}
      />
      <RlTroubleDrawer
        open={help === "trouble"}
        onClose={() => setHelp(null)}
      />
      {exam && (
        <RlExamDialog
          run={exam}
          onClose={() => setExam(null)}
          onScore={(address) => {
            const at = Date.now();
            patch?.(testRunPatch(env, envState, exam, at, { address }));
            setNow(at);
          }}
        />
      )}
      {confirm === "lock" && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(st.version)}
          onClose={() => setConfirm(null)}
        />
      )}
    </Box>
  );
}
RlTrainingView.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no lock or test changes. */
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
  /* Opens the RL training drawer (the empty list offers it). */
  onSetup: PropTypes.func,
};
