import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Portal,
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { activeKeyOf, checksStateOf } from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  autoTestEndsOf,
  previousRunOf,
  testResultsOf,
  testingOf,
  untaggedRunOf,
} from "../../_mock/rlRuns";
import RlCompareView from "./RlCompareView";
import RlGradingDrawer from "./RlGradingDrawer";
import RlEarlierLocksDrawer from "./RlEarlierLocksDrawer";
import RlRunView from "./RlRunView";
import RlRunsTable from "./RlRunsTable";
import useRlRuns from "./useRlRuns";
import { TextLink } from "./RlParts";
import { dateText, earlierLocksText, rlRunIdentityOf } from "./rlFormat";
import { RL_COMPARE_MAX, RL_HELP_COPY, RL_RUNS_COPY } from "./rlCopy";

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
export default function RlTrainingView({ env, envState, onSetup }) {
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
  /* A model checkpoint being scored on test. */
  /* Attempts sent with no run name: a first row of their own. */
  const hasRuns = runs.length > 0;
  const untagged = useMemo(
    () => (hasRuns ? untaggedRunOf(env, envState, Date.now()) : null),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [hasRuns, env?.id, envState?.lockedRelease, envState?.scenarios],
  );
  /* A test run ends in seconds: tick while one is going. */
  const [now, setNow] = useState(() => Date.now());
  /* Manual test runs, and the automatic one each finished run gets. */
  const testingCount =
    Object.keys(testingOf(envState, now)).length +
    runs.filter((r) => (autoTestEndsOf(r) ?? 0) > now).length;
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
      prev.includes(id)
        ? prev.filter((x) => x !== id)
        : prev.length >= RL_COMPARE_MAX
          ? prev
          : [...prev, id],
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
      <Box ref={rootRef}>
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
        />
      </Box>
    );
  }

  const shown = (label) => envLabelOf(env, envState, label);
  const st = checksStateOf(env, envState);
  const earlier = earlierLocksText(env, envState);
  /* Edits since the lock: training stays on the locked version. */
  const edited = locked && st.version !== locked.version;
  const tests = testResultsOf(env, envState, runs, now);
  // Oldest first: compare measures the last run against the first.
  const compareSelected = () => {
    rememberScroll();
    const ordered = selected
      .map(find)
      .filter(Boolean)
      .sort((a, b) => Date.parse(a.startedAt) - Date.parse(b.startedAt))
      .map((r) => r.id);
    setQuery({ rlCompare: ordered.join(","), rlRun: null });
    setSelected([]);
  };

  return (
    <Box ref={rootRef} sx={{ p: 2 }}>
      {/* The picker's own line under the sub-tab row, held hidden while there
          are fewer than two runs to compare, so the list never moves. */}
      <Portal container={() => document.getElementById("rl-tab-actions")}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            minHeight: 32,
            visibility: runs.length > 1 ? "visible" : "hidden",
          }}
        >
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {selected.length
              ? RL_RUNS_COPY.picked(selected.length)
              : RL_RUNS_COPY.pick}
          </Typography>
          <Button
            variant="contained"
            color="primary"
            size="small"
            disabled={selected.length < 2}
            onClick={compareSelected}
          >
            {RL_RUNS_COPY.compare}
          </Button>
          {selected.length > 0 && (
            <Tooltip arrow title={RL_RUNS_COPY.clear}>
              <IconButton
                size="small"
                aria-label={RL_RUNS_COPY.clear}
                onClick={() => setSelected([])}
                sx={{ color: "text.tertiary" }}
              >
                <Iconify icon="solar:close-linear" width={14} />
              </IconButton>
            </Tooltip>
          )}
        </Stack>
      </Portal>

      {edited && (
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            mb: 2,
            overflowWrap: "anywhere",
          }}
        >
          {RL_RUNS_COPY.edited(shown(locked.version))}
        </Typography>
      )}

      {runs.length ? (
        <RlRunsTable
          runs={runs}
          selected={selected}
          onToggle={toggle}
          onOpen={(id) => {
            rememberScroll();
            setQuery({ rlRun: id });
          }}
          tests={tests}
          untagged={untagged}
        />
      ) : (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="center"
          sx={{
            gap: 0.75,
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
            {listening ? RL_RUNS_COPY.listening : RL_RUNS_COPY.empty}
          </Typography>
          {!listening && onSetup && (
            <Button
              size="small"
              variant="outlined"
              onClick={onSetup}
              startIcon={<Iconify icon="solar:cpu-bolt-linear" width={13} />}
              sx={{ ...OUTLINE, ml: 1.5 }}
            >
              {RL_RUNS_COPY.setup}
            </Button>
          )}
        </Stack>
      )}

      {/* Earlier locks keep their scores: their runs open read-only. */}
      {earlier && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ mt: 2, minWidth: 0 }}
        >
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
          >
            {earlier}
          </Typography>
          <TextLink onClick={() => setHelp("earlier")}>
            {RL_HELP_COPY.locks.link}
          </TextLink>
        </Stack>
      )}

      <RlGradingDrawer
        open={help === "grading" || params.get("rlHelp") === "grading"}
        onClose={() => {
          setHelp(null);
          if (params.get("rlHelp")) setQuery({ rlHelp: null });
        }}
        env={env}
        envState={envState}
      />
      <RlEarlierLocksDrawer
        open={help === "earlier"}
        onClose={() => setHelp(null)}
        env={env}
        envState={envState}
      />
    </Box>
  );
}
RlTrainingView.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Opens the RL training drawer (the empty list offers it). */
  onSetup: PropTypes.func,
};
