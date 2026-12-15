import { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";
import { fDateTime } from "src/utils/format-time";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { formatLatency } from "src/sections/projects/LLMTracing/formatters";
import { useLLMTracingStoreShallow } from "src/sections/projects/LLMTracing/states";
import LLMTracingTraceDetailDrawer from "src/sections/projects/LLMTracing/LLMTracingTraceDetailDrawer";
import EmptyState from "../../../components/EmptyState";
import { CALL_TRACES_COPY } from "./callTraces.constants";
import { linkSx } from "./participants/sequenceLayout";
import { usePageVisible } from "src/hooks/useEpochSocket";
import {
  MIN_FALLBACK_POLL_MS,
  backedOffPollMs,
  isDocumentHidden,
} from "src/hooks/useEnvironmentStatusSocket";

const MONO = "ui-monospace, Menlo, monospace";
const MISSING_ROOT_POLL_MS = MIN_FALLBACK_POLL_MS;
const MAX_MISSING_ROOT_POLLS = 10;
const ROOT_POLL_GRACE_MS = 10 * 60 * 1000;

function isWithinRootGrace(completedAt, nowMs = Date.now()) {
  if (typeof completedAt !== "string") return false;
  const completedMs = Date.parse(completedAt);
  return (
    Number.isFinite(completedMs) && nowMs - completedMs <= ROOT_POLL_GRACE_MS
  );
}

// A span status as the tracer sends it ("OK", "ERROR"), in sentence case.
const statusLabel = (status) =>
  status.toUpperCase() === "OK"
    ? "OK"
    : status.charAt(0).toUpperCase() + status.slice(1).toLowerCase();

export default function CallTracesPanel({
  traces,
  projectId,
  testExecutionId,
  callExecutionId = null,
  isCallLive = false,
  runCompletedAt,
  isError = false,
  isLoading = false,
  isFetching = false,
  onRetry,
  onPoll,
  onMountedChange,
  openTrace = null,
}) {
  const { setTraceDetailDrawerOpen, setVisibleTraces, resetStates } =
    useLLMTracingStoreShallow((state) => ({
      setTraceDetailDrawerOpen: state.setTraceDetailDrawerOpen,
      setVisibleTraces: state.setVisibleTraces,
      resetStates: state.resetStates,
    }));

  useEffect(() => {
    setVisibleTraces(
      traces.map((trace) => ({ traceId: trace.traceId, projectId })),
    );
  }, [traces, projectId, setVisibleTraces]);

  // Before the effects below can open a trace: an open trace with no panel mounted is cleared as stale.
  useLayoutEffect(() => {
    onMountedChange?.(true);
    return () => {
      onMountedChange?.(false);
      // resetStates leaves the URL key behind; the setter removes it.
      setTraceDetailDrawerOpen(null);
      resetStates();
    };
  }, [onMountedChange, setTraceDetailDrawerOpen, resetStates]);

  // A trace asked for from another tab (a Participants step) opens with the panel, which mounts per request.
  const [opening] = useState(openTrace);
  useEffect(() => {
    if (!opening) return;
    setTraceDetailDrawerOpen({
      traceId: opening.traceId,
      projectId,
      testExecutionId,
      // The step's own span, so the trace opens on it rather than at its root.
      ...(opening.spanId ? { spanId: opening.spanId } : {}),
    });
  }, [opening, projectId, testExecutionId, setTraceDetailDrawerOpen]);

  // Called with no arguments, so the click event never reaches refetch as its options.
  const retry = onRetry ? () => onRetry() : undefined;
  const poll = onPoll ?? onRetry;
  // Kept in a ref so parent re-renders never reset the 3 s poll timer.
  const pollRef = useRef(poll);
  useEffect(() => {
    pollRef.current = poll;
  }, [poll]);

  // Include liveness so a long live call gets a fresh post-completion grace budget.
  const pollKey = `${testExecutionId ?? ""}:${callExecutionId ?? ""}:${isCallLive ? "live" : "done"}`;
  const [pollState, setPollState] = useState({ key: pollKey, attempts: 0 });
  if (pollState.key !== pollKey) {
    setPollState({ key: pollKey, attempts: 0 });
  }

  const pageVisible = usePageVisible();
  const hasMissingRoot = traces.some((trace) => trace.name == null);
  const withinPollWindow = isCallLive || isWithinRootGrace(runCompletedAt);
  const canPoll =
    Boolean(poll) &&
    pageVisible &&
    !isDocumentHidden() &&
    hasMissingRoot &&
    !isError &&
    !isFetching &&
    withinPollWindow &&
    pollState.attempts < MAX_MISSING_ROOT_POLLS;

  useEffect(() => {
    if (!canPoll) return undefined;
    const delayMs = backedOffPollMs(MISSING_ROOT_POLL_MS, pollState.attempts);
    const timer = setTimeout(() => {
      setPollState((prev) =>
        prev.key === pollKey
          ? { key: prev.key, attempts: prev.attempts + 1 }
          : prev,
      );
      pollRef.current?.();
    }, delayMs);
    return () => clearTimeout(timer);
  }, [canPoll, pollKey, pollState.attempts]);
  // A read with nothing to show yet: the first read (including an offline/paused first read where isFetching is false),
  // or a read again in flight after a failed one. It is shown as loading, never as "No trace for this call", and Retry
  // is offered again only once that read has failed. A successful empty result keeps saying so while it refreshes.
  const reading =
    traces.length === 0 && (isLoading || (isError && isFetching));

  if (isError && traces.length === 0 && !reading) {
    return (
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={CALL_TRACES_COPY.error}
        action={
          retry ? (
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              startIcon={<Iconify icon="solar:refresh-linear" width={16} />}
              onClick={retry}
            >
              {CALL_TRACES_COPY.retry}
            </Button>
          ) : undefined
        }
      />
    );
  }

  return (
    <Stack sx={{ minHeight: 0, flex: 1 }}>
      {reading ? (
        <ContentSkeleton variant="panel" label={CALL_TRACES_COPY.loading} />
      ) : traces.length === 0 ? (
        <EmptyState
          icon="solar:graph-new-linear"
          title={CALL_TRACES_COPY.empty}
        />
      ) : (
        <>
          {/* Rows read earlier stay listed; the note is gone while a read again is in flight. */}
          {isError && !isFetching ? <RefreshFailed onRetry={retry} /> : null}
          <Stack
            divider={
              <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
            }
          >
            {traces.map((trace) => (
              <TraceRow
                key={trace.traceId}
                trace={trace}
                onOpen={() => {
                  setTraceDetailDrawerOpen({
                    traceId: trace.traceId,
                    projectId,
                    testExecutionId,
                  });
                  if (trace.name == null && !isFetching) {
                    retry?.();
                  }
                }}
              />
            ))}
          </Stack>
        </>
      )}
      <LLMTracingTraceDetailDrawer readOnly />
    </Stack>
  );
}
CallTracesPanel.propTypes = {
  traces: PropTypes.arrayOf(
    PropTypes.shape({
      traceId: PropTypes.string.isRequired,
      name: PropTypes.string,
      startTime: PropTypes.string,
      status: PropTypes.string,
      latencyMs: PropTypes.number,
    }),
  ).isRequired,
  projectId: PropTypes.string,
  testExecutionId: PropTypes.string,
  callExecutionId: PropTypes.string,
  isCallLive: PropTypes.bool,
  runCompletedAt: PropTypes.string,
  isError: PropTypes.bool,
  isLoading: PropTypes.bool,
  isFetching: PropTypes.bool,
  // Reads the call's traces again; without it the failure is said with no Retry.
  onRetry: PropTypes.func,
  onPoll: PropTypes.func,
  onMountedChange: PropTypes.func,
  openTrace: PropTypes.shape({
    traceId: PropTypes.string.isRequired,
    spanId: PropTypes.string,
  }),
};

// The rows on screen are from an earlier read; the latest read of them failed. Said above the rows, with a Retry
// when the owner can read again.
function RefreshFailed({ onRetry }) {
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="center"
      sx={{ px: 1, py: 1 }}
    >
      <Typography role="alert" sx={{ typography: "s3", color: "error.main" }}>
        {CALL_TRACES_COPY.refreshError}
      </Typography>
      {onRetry ? (
        <Typography
          component="button"
          type="button"
          onClick={onRetry}
          sx={linkSx}
        >
          {CALL_TRACES_COPY.retry}
        </Typography>
      ) : null}
    </Stack>
  );
}
RefreshFailed.propTypes = {
  onRetry: PropTypes.func,
};

function TraceRow({ trace, onOpen }) {
  const hasRoot = trace.name != null;
  return (
    <ButtonBase
      onClick={onOpen}
      sx={{
        width: "100%",
        display: "block",
        textAlign: "left",
        px: 1,
        py: 1,
        "&:hover": { bgcolor: "action.hover" },
      }}
    >
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography
          noWrap
          sx={{
            flex: 1,
            minWidth: 0,
            typography: "s2",
            fontWeight: "fontWeightSemiBold",
            fontFamily: MONO,
            color: hasRoot ? "text.primary" : "text.subtitle",
          }}
        >
          {hasRoot ? trace.name : CALL_TRACES_COPY.noRoot}
        </Typography>
        {trace.status && (
          <StatusBadge
            status={trace.status}
            label={statusLabel(trace.status)}
            variant="dot"
          />
        )}
      </Stack>
      <Stack
        direction="row"
        spacing={1.5}
        sx={{
          mt: 0.25,
          typography: "s3",
          color: "text.subtitle",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {trace.startTime && <span>{fDateTime(trace.startTime)}</span>}
        {trace.latencyMs != null && (
          <span>{formatLatency(trace.latencyMs)}</span>
        )}
        {!hasRoot && (
          <Box component="span" sx={{ fontFamily: MONO }}>
            {trace.traceId}
          </Box>
        )}
      </Stack>
    </ButtonBase>
  );
}
TraceRow.propTypes = {
  trace: PropTypes.shape({
    traceId: PropTypes.string.isRequired,
    name: PropTypes.string,
    startTime: PropTypes.string,
    status: PropTypes.string,
    latencyMs: PropTypes.number,
  }).isRequired,
  onOpen: PropTypes.func.isRequired,
};
