import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Button,
  MenuItem,
  Select,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useRunSandboxLogs } from "src/api/simulate-environments/sandboxLogs";
import { LogViewer } from "src/sections/simulate/components/logs";

const HOST_LINE = {
  sandbox: "Your agent ran in this sandbox, next to the worlds.",
  platform: (h) =>
    `Your agent runs on ${h.label}. Its own logs stay there; this covers the worlds and every call to it.`,
  endpoint: (h) =>
    `Your agent runs on ${h.label}. This covers the worlds and every call we made to it.`,
  builtin: "Your agent runs in Future AGI on our model.",
};

/**
 * The run page's Logs tab: the run sandbox's log, narrowed to one world or
 * one scenario when asked. A scenario opens its trial drawer from here.
 */
export default function RunLogsTab({
  executionId,
  isRunning = false,
  tasks = [],
  onOpenTrial,
}) {
  const logQuery = useRunSandboxLogs(executionId, {
    enabled: Boolean(executionId),
    live: isRunning,
  });
  const log = logQuery?.log ?? logQuery?.data ?? null;
  const isLoading = Boolean(logQuery?.isLoading);
  const error = logQuery?.error ?? null;

  const [world, setWorld] = useState("all");
  const [trial, setTrial] = useState("all");

  const worlds = useMemo(() => {
    const set = new Set();
    Object.values(log?.trialSpans || {}).forEach((span) => {
      if (span?.world) set.add(span.world);
    });
    (log?.steps || []).forEach((step) => {
      (step.lines || []).forEach((line) => {
        if (line?.world) set.add(line.world);
      });
    });
    return [...set].sort();
  }, [log]);

  const trials = useMemo(() => {
    const byId = new Map();
    const keysByCallId = new Map();
    Object.entries(log?.trialSpans || {}).forEach(([spanKey, span]) => {
      const callId = span?.callExecutionId || span?.call_execution_id || null;
      if (callId) {
        if (!keysByCallId.has(callId)) keysByCallId.set(callId, new Set());
        keysByCallId.get(callId).add(spanKey);
      }
    });
    (tasks || []).forEach((t) => {
      if (!t?.id) return;
      const matchKeys = new Set([
        t.id,
        t.trialKey || `${t.id}#0`,
        ...(keysByCallId.get(t.id) || []),
      ]);
      byId.set(t.id, {
        id: t.id,
        key: t.trialKey || `${t.id}#0`,
        matchKeys,
        callExecutionId: t.id,
        title: t.title || t.scenario || t.name || t.id,
      });
    });
    Object.entries(log?.trialSpans || {}).forEach(([spanKey, span]) => {
      const callExecutionId =
        span?.callExecutionId || span?.call_execution_id || null;
      const id = callExecutionId || spanKey;
      if (byId.has(id)) {
        byId.get(id).matchKeys.add(spanKey);
        return;
      }
      byId.set(id, {
        id,
        key: spanKey,
        matchKeys: new Set([
          spanKey,
          ...(callExecutionId ? [callExecutionId] : []),
        ]),
        callExecutionId,
        title: span?.title || span?.scenario || spanKey,
      });
    });
    return [...byId.values()];
  }, [tasks, log]);

  // The picker filters log lines: shown while lines exist or may still come,
  // and only with more than one scenario, like the worlds picker.
  const hasLines = (log?.steps?.length || 0) > 0;
  const showScenarios =
    trials.length > 1 && (hasLines || isRunning || (isLoading && !log));

  const selectedTrial = useMemo(
    () =>
      !showScenarios || trial === "all"
        ? null
        : trials.find((t) => t.id === trial) || null,
    [showScenarios, trial, trials],
  );

  const shown = useMemo(() => {
    if (!log || (world === "all" && !selectedTrial)) return log;
    const filteredSteps = (log.steps || [])
      .map((step) => {
        const lines = (step.lines || []).filter((line) => {
          const worldMatch =
            world === "all" || !line.world || line.world === world;
          const trialMatch =
            !selectedTrial ||
            !line.trialKey ||
            selectedTrial.matchKeys?.has(line.trialKey) ||
            line.trialKey === selectedTrial.key ||
            line.trialKey === selectedTrial.id ||
            line.trialKey.startsWith(`${selectedTrial.id}#`);
          return worldMatch && trialMatch;
        });
        if (!lines.length) return null;
        return {
          ...step,
          lines,
          errorCount: null,
          warningCount: null,
          summary: "",
          durationSharePct: null,
        };
      })
      .filter(Boolean);
    return {
      ...log,
      live: filteredSteps.length > 0 ? log.live : false,
      slowestStepId: null,
      steps: filteredSteps,
    };
  }, [log, world, selectedTrial]);

  const hostLine = log?.host ? HOST_LINE[log.host.kind] : null;
  const hostText =
    typeof hostLine === "function" ? hostLine(log.host) : hostLine;

  const emptyText = selectedTrial
    ? "No lines for this scenario."
    : world !== "all"
      ? "No lines for this world."
      : "This run hasn't started a sandbox yet.";

  const handleDownload = shown ? logQuery?.download : undefined;
  // No host line and nothing to pick: no empty bar above the message.
  const showBar =
    (isLoading && !log) ||
    Boolean(hostText) ||
    showScenarios ||
    worlds.length > 1;

  return (
    <Stack spacing={2} sx={{ flex: 1, minHeight: 0 }}>
      {showBar && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          flexWrap="wrap"
          useFlexGap
        >
          <Typography
            sx={{
              typography: "s2",
              color: "text.secondary",
              flex: 1,
              minWidth: 240,
            }}
          >
            {isLoading && !log ? (
              <Skeleton
                variant="rounded"
                width={320}
                height={12}
                sx={{ bgcolor: "divider" }}
              />
            ) : (
              hostText
            )}
          </Typography>
          {worlds.length > 1 && (
            <Select
              size="small"
              value={world}
              onChange={(e) => setWorld(e.target.value)}
              inputProps={{ "aria-label": "Filter by world" }}
              sx={{ typography: "s2", height: 32 }}
            >
              <MenuItem value="all" sx={{ typography: "s2" }}>
                All worlds
              </MenuItem>
              {worlds.map((w) => (
                <MenuItem key={w} value={w} sx={{ typography: "s2" }}>
                  {`World ${w}`}
                </MenuItem>
              ))}
            </Select>
          )}
          {showScenarios && (
            <Select
              size="small"
              value={trial}
              onChange={(e) => setTrial(e.target.value)}
              inputProps={{ "aria-label": "Filter by scenario" }}
              sx={{ typography: "s2", height: 32, maxWidth: 280 }}
            >
              <MenuItem value="all" sx={{ typography: "s2" }}>
                All scenarios
              </MenuItem>
              {trials.map((t) => (
                <MenuItem key={t.id} value={t.id} sx={{ typography: "s2" }}>
                  {t.title}
                </MenuItem>
              ))}
            </Select>
          )}
          {selectedTrial?.callExecutionId && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onOpenTrial?.(selectedTrial.callExecutionId)}
              endIcon={
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              }
            >
              Open scenario
            </Button>
          )}
        </Stack>
      )}
      <LogViewer
        log={shown}
        loading={isLoading}
        error={error}
        onRetry={logQuery?.refetch}
        retrying={Boolean(logQuery?.isFetching)}
        fill
        emptyText={emptyText}
        onDownload={handleDownload}
        onLoadMore={logQuery?.hasMore ? logQuery.loadMore : undefined}
        loadingMore={Boolean(logQuery?.loadingMore)}
      />
    </Stack>
  );
}

RunLogsTab.propTypes = {
  executionId: PropTypes.string,
  isRunning: PropTypes.bool,
  tasks: PropTypes.arrayOf(PropTypes.object),
  onOpenTrial: PropTypes.func,
};
