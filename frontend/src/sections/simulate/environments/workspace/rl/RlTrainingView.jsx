import PropTypes from "prop-types";
import { useLayoutEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  Portal,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state/ErrorState";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { useEarlierLocks } from "src/api/rl-training/support";
import { useTrainingRuns } from "src/api/rl-training/trainingRuns";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { ROW_HEIGHT } from "src/theme/sizes";
import RlRunsTable from "./RlRunsTable";
import RlRunsTableSkeleton from "./RlRunsTableSkeleton";
import { TextLink } from "./RlTrainingGuide";
import RlGradingDrawer from "./RlGradingDrawer";
import RlEarlierLocksDrawer from "./RlEarlierLocksDrawer";
import RlRunView from "./RlRunView";
import RlCompareView from "./RlCompareView";
import {
  RL_COMPARE_MAX,
  RL_COMPARE_PARAM,
  RL_COPY,
  RL_HELP_COPY,
  RL_HELP_PARAM,
  RL_PAGE_SIZE,
  RL_RUNS_COPY,
  RL_RUN_PARAM,
  RL_SETUP_PARAM,
  compareIds,
  lockSpan,
} from "./rl.constants";

// The runs skeleton's height (header, ten rows, pager), so an error in its place keeps the foot still.
const SKELETON_HEIGHT = 33 + 10 * ROW_HEIGHT.default + 44;

// While listening for a first run or a held-out test is going, look again this often.
const POLL_MS = 3000;

const hasNoRuns = (body) => Boolean(body) && !body.count;
const anyTesting = (body) =>
  (body?.results ?? []).some((run) => run.held_out?.state === "running");

// Runs › Training runs: each run a trainer sends, with its held-out score. The empty
// list offers the RL training drawer; with a lock and a key it listens for the first run.
// A run (?rlRun=) or a comparison (?rlCompare=a,b) opens in place of the list.
export default function RlTrainingView({ env, actionsSlot = null }) {
  const [params, setParams] = useSearchParams();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(RL_PAGE_SIZE);
  const [selected, setSelected] = useState([]);
  // Earlier locks; How grading works opens from the tab bar's ?rlHelp=grading.
  const [earlierOpen, setEarlierOpen] = useState(false);
  const locks = useEarlierLocks(env.id);
  const earlier = locks.data ?? [];

  const runId = params.get(RL_RUN_PARAM);
  const comparing = runId ? null : compareIds(params.get(RL_COMPARE_PARAM));
  const inPlace = Boolean(runId || comparing);

  const access = useRlAccess(env.id);
  const listeningFor = Boolean(access.data?.locked && access.data.trainerKey);
  // The list is hidden while a run or a comparison is open, so it stops polling then.
  const runs = useTrainingRuns(env.id, {
    page,
    pageSize,
    refetchInterval: ({ state }) =>
      !inPlace &&
      ((listeningFor && hasNoRuns(state.data)) || anyTesting(state.data))
        ? POLL_MS
        : false,
  });
  // The page on screen stays while the next one loads, so the pager never jumps.
  const shown = useRef({ data: null, page, pageSize });
  if (runs.data) shown.current = { data: runs.data, page, pageSize };
  const data = runs.data ?? (runs.isError ? null : shown.current.data);
  const empty = Boolean(data) && !data.count;

  const setParam = (name, value, { push = false } = {}) =>
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        if (value) next.set(name, value);
        else next.delete(name);
        return next;
      },
      { replace: !push },
    );
  const openSetup = () => setParam(RL_SETUP_PARAM, "1");

  // A run or a comparison opens at its top; Back returns to where the list was scrolled.
  const rootRef = useRef(null);
  const listScroll = useRef(0);
  const scroller = () => {
    let el = rootRef.current?.parentElement ?? null;
    while (el && !/(auto|scroll)/.test(getComputedStyle(el).overflowY)) {
      el = el.parentElement;
    }
    return el;
  };
  useLayoutEffect(() => {
    const el = scroller();
    if (!el) return undefined;
    const top = inPlace ? 0 : listScroll.current;
    el.scrollTop = top;
    // The Compare portal lands a frame later and can shorten the frame; set it again then.
    const frame = requestAnimationFrame(() => {
      el.scrollTop = top;
    });
    return () => cancelAnimationFrame(frame);
  }, [inPlace]);
  // Pushed, so the browser's Back returns to the list as the prototype does.
  const openInPlace = (name, value) => {
    listScroll.current = scroller()?.scrollTop ?? 0;
    setParam(name, value, { push: true });
  };
  const openRun = (id) => openInPlace(RL_RUN_PARAM, id);

  const toggle = (run) =>
    setSelected((current) => {
      if (current.some((one) => one.id === run.id))
        return current.filter((one) => one.id !== run.id);
      if (current.length >= RL_COMPARE_MAX) return current;
      return [
        ...current,
        { id: run.id, trains: run.trains, startedAt: run.startedAt },
      ];
    });

  // runs/ waits on rl-access for the active lock, so a failed rl-access fails the list too.
  // A failed background poll keeps what loaded; only a read with nothing to show fails.
  const failed = [runs, access].filter(
    (read) => read.isError && read.data === undefined,
  );
  const loading = !data;
  const earlierLine = RL_HELP_COPY.locks.line(
    earlier.map(lockSpan).join(" · "),
  );
  const lock = access.data?.lock;

  let body;
  if (failed.length) {
    body = (
      <Box
        sx={{
          minHeight: SKELETON_HEIGHT,
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
        }}
      >
        <ErrorState
          title={RL_RUNS_COPY.loadError}
          action={
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              startIcon={<Iconify icon="solar:refresh-linear" width={16} />}
              onClick={() =>
                [...failed, ...(locks.isError ? [locks] : [])].forEach((read) =>
                  read.refetch(),
                )
              }
            >
              {RL_COPY.retry}
            </Button>
          }
        />
      </Box>
    );
  } else if (loading) {
    body = <RlRunsTableSkeleton />;
  } else if (empty) {
    const listening = listeningFor;
    body = (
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
        {!listening && (
          <Button
            size="small"
            variant="outlined"
            onClick={openSetup}
            startIcon={<Iconify icon="solar:cpu-bolt-linear" width={14} />}
            sx={{
              color: "text.primary",
              borderColor: "divider",
              flexShrink: 0,
              ml: 1.5,
            }}
          >
            {RL_RUNS_COPY.setup}
          </Button>
        )}
      </Stack>
    );
  } else {
    body = (
      <RlRunsTable
        data={data}
        page={shown.current.page}
        pageSize={shown.current.pageSize}
        onPageChange={setPage}
        onPageSizeChange={(size) => {
          setPageSize(size);
          setPage(1);
        }}
        pageBusy={!runs.data}
        selected={selected}
        onToggle={toggle}
        onOpenRun={openRun}
      />
    );
  }

  let foot = null;
  if ((loading && !failed.length) || locks.isPending) {
    foot = (
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          display: "flex",
          alignItems: "center",
          gap: 0.5,
        }}
      >
        {RL_HELP_COPY.locks.line("")}
        <Skeleton width={300} sx={{ bgcolor: "divider" }} />
      </Typography>
    );
  } else if (locks.isError && !locks.data && !failed.length) {
    foot = (
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {RL_HELP_COPY.locks.lineError}{" "}
        <TextLink onClick={() => locks.refetch()}>{RL_COPY.retry}</TextLink>
      </Typography>
    );
  } else if (earlier.length > 0) {
    foot = (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minWidth: 0 }}
      >
        <OverflowTooltip title={earlierLine}>
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
          >
            {earlierLine}
          </Typography>
        </OverflowTooltip>
        <TextLink onClick={() => setEarlierOpen(true)}>
          {RL_HELP_COPY.locks.link}
        </TextLink>
      </Stack>
    );
  }

  return (
    <Box ref={rootRef} data-testid="rl-training-view" sx={{ p: 2 }}>
      {runId && (
        <RlRunView
          env={env}
          runId={runId}
          onBack={() => setParam(RL_RUN_PARAM, null)}
        />
      )}
      {comparing && (
        <RlCompareView
          env={env}
          runIds={comparing}
          onBack={() => setParam(RL_COMPARE_PARAM, null)}
          onChangeRuns={(ids) => setParam(RL_COMPARE_PARAM, ids.join(","))}
        />
      )}
      {/* The picker's own line under the sub-tab row, held hidden while the list loads and
          while there are fewer than two named runs to compare, so the list never moves when
          the read lands; dropped on an error. */}
      {!inPlace && actionsSlot && !failed.length && (
        <Portal container={actionsSlot}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              minHeight: 32,
              visibility: data?.namedCount > 1 ? "visible" : "hidden",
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
              onClick={() => {
                // Oldest first: compare/ measures the last run against the first.
                openInPlace(
                  RL_COMPARE_PARAM,
                  [...selected]
                    .sort((a, b) =>
                      (a.startedAt ?? "").localeCompare(b.startedAt ?? ""),
                    )
                    .map((one) => one.id)
                    .join(","),
                );
                setSelected([]);
              }}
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
                  <Iconify icon="solar:close-linear" width={16} />
                </IconButton>
              </Tooltip>
            )}
          </Stack>
        </Portal>
      )}
      {/* Once the list lands, so it never pushes the skeleton down. */}
      {!inPlace && !loading && lock?.stale && (
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            mb: 2,
            overflowWrap: "anywhere",
          }}
        >
          {RL_RUNS_COPY.edited(lock.label)}
        </Typography>
      )}
      {!inPlace && body}
      {/* The earlier-locks line holds a bar while either read loads, so nothing below the table jumps. */}
      {!inPlace && foot && <Box sx={{ mt: 2 }}>{foot}</Box>}
      <RlGradingDrawer
        envId={env.id}
        open={params.get(RL_HELP_PARAM) === "grading"}
        onClose={() => setParam(RL_HELP_PARAM, null)}
      />
      <RlEarlierLocksDrawer
        envId={env.id}
        open={earlierOpen}
        onClose={() => setEarlierOpen(false)}
      />
    </Box>
  );
}

RlTrainingView.propTypes = {
  env: PropTypes.shape({ id: PropTypes.string.isRequired }).isRequired,
  // The compare picker's own line under the sub-tab row.
  actionsSlot: PropTypes.object,
};
