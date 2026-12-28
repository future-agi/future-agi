import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";

import LogViewer from "../components/LogViewer";
import { isAsleep } from "../lib/deploymentStatus";
import { UNDELETED } from "../lib/format";
import {
  holdOf,
  mayBeGone,
  restsAtZero,
  startWaitOf,
} from "../lib/holdState";
import { useLogStream } from "../lib/useLogStream";

const TIME_RANGES = [
  { value: "all", label: "All time", ms: null },
  { value: "15m", label: "Last 15m", ms: 15 * 60 * 1000 },
  { value: "1h", label: "Last 1h", ms: 60 * 60 * 1000 },
  { value: "24h", label: "Last 24h", ms: 24 * 60 * 60 * 1000 },
];

const SEVERITIES = [
  { value: "all", label: "All severities" },
  { value: "error", label: "Error" },
  { value: "warn", label: "Warn" },
  { value: "info", label: "Info" },
  { value: "debug", label: "Debug" },
];

function inferLogSeverity(entry) {
  const raw = String(entry?.level ?? entry?.severity ?? "").toLowerCase();
  if (raw === "error" || raw === "fatal" || raw === "critical") return "error";
  if (raw === "warn" || raw === "warning") return "warn";
  if (raw === "debug" || raw === "trace") return "debug";
  if (raw === "info") return "info";
  const text = String(entry?.line ?? entry?.message ?? "");
  if (/\b(ERROR|FATAL|CRITICAL|Exception|Traceback)\b/i.test(text)) {
    return "error";
  }
  if (/\b(WARN|WARNING)\b/i.test(text)) return "warn";
  if (/\bDEBUG\b/i.test(text)) return "debug";
  if (entry?.stream === "stderr") return "error";
  return "info";
}

// How the server ends a runtime log when no container is up to read.
const NOTHING_RUNNING = "nothing is running";
// Somebody shut it down or starts it again, so no start failed.
const HELD_WORDS = {
  paused: "paused",
  pausing: "being paused",
  starting: "starting again",
  stopped: "stopped",
  deleting: "being deleted",
};

function runtimeEmptyText(deployment, stream, number) {
  if (stream.endReason !== NOTHING_RUNNING)
    return number
      ? `Replica ${number} has printed nothing yet.`
      : "The agent has printed nothing yet.";
  // Another replica can run all the same, and have something to read.
  if (number && !isAsleep(deployment) && !holdOf(deployment))
    return `Replica ${number} does not run now, so there is no output to read. Another replica can have some.`;
  if (startWaitOf(deployment))
    return "The agent is down, so there is no output to read. The server starts it again by itself: press Reload then.";
  // Neither a call nor a restart starts an agent that is held.
  const hold = holdOf(deployment)?.kind;
  if (mayBeGone(deployment) && (!hold || hold === UNDELETED)) {
    if (!Number.isSafeInteger(deployment.liveRevision))
      return "Nothing is running, and a delete of it did not finish, so there is no output to read.";
    return restsAtZero(deployment)
      ? "The agent is asleep, and a delete of it did not finish. What it prints shows here if a call or a restart can still start it: press Reload then."
      : "The agent does not run, and a delete of it did not finish. What it prints shows here if a restart can still start it: press Reload then.";
  }
  if (isAsleep(deployment))
    return "The agent is asleep. What it prints shows here once a call has woken it: press Reload then.";
  const held = HELD_WORDS[hold];
  return held
    ? `This deployment is ${held}, so there is no output to read.`
    : "Nothing is running, so there is no output to read. The build log says why the last start failed.";
}

/**
 * Runtime: what the serving container prints, followed live (EE reads it
 * from Docker; it is not stored). Build: one revision's build and activation
 * log, replayed and followed while an operation is still acting on it.
 */
export default function LogsTab({ deployment }) {
  const [source, setSource] = useState(
    deployment.liveRevision ? "runtime" : "build",
  );
  const revisions = deployment.revisions || [];
  const latest = deployment.operation?.revision ?? revisions[0]?.revision;
  const [revision, setRevision] = useState(latest);
  const [timeRange, setTimeRange] = useState("all");
  const [severity, setSeverity] = useState("all");
  // Each replica prints for itself, and a call goes to one of them.
  const replicas = (deployment.replicas ?? [])
    .map(({ index }) => index)
    .filter(Number.isSafeInteger)
    .sort((a, b) => a - b);
  const [chosen, setChosen] = useState(null);
  const hasReplicas = source === "runtime" && replicas.length > 1;
  // One that is gone after a scale down leaves its place to the first.
  const replica = replicas.includes(chosen) ? chosen : replicas[0];
  const stream = useLogStream(deployment.id, {
    source,
    revision: source === "build" ? revision : undefined,
    replica: hasReplicas ? replica : undefined,
  });

  const filteredStream = useMemo(() => {
    if (timeRange === "all" && severity === "all") return stream;
    const rangeDef = TIME_RANGES.find((r) => r.value === timeRange);
    const cutoff = rangeDef?.ms ? Date.now() - rangeDef.ms : null;
    const lines = (stream.lines || []).filter((entry) => {
      if (cutoff !== null) {
        const ts = Date.parse(entry?.at ?? entry?.ts ?? entry?.timestamp ?? "");
        if (!Number.isFinite(ts) || ts < cutoff) return false;
      }
      if (severity !== "all" && inferLogSeverity(entry) !== severity) {
        return false;
      }
      return true;
    });
    return { ...stream, lines };
  }, [stream, timeRange, severity]);

  const hasActiveFilter = timeRange !== "all" || severity !== "all";

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1.5,
          flexWrap: "wrap",
        }}
      >
        <ToggleButtonGroup
          exclusive
          size="small"
          value={source}
          onChange={(_, value) => value && setSource(value)}
          aria-label="Log source"
        >
          <ToggleButton value="runtime" data-testid="logs-runtime">
            Runtime
          </ToggleButton>
          <ToggleButton value="build" data-testid="logs-build">
            Build
          </ToggleButton>
        </ToggleButtonGroup>
        {source === "build" && (
          <TextField
            select
            size="small"
            value={revision ?? ""}
            onChange={(event) => setRevision(Number(event.target.value))}
            inputProps={{
              "aria-label": "Revision",
              "data-testid": "logs-revision",
            }}
            sx={{ minWidth: 150 }}
          >
            {revisions.map((r) => (
              <MenuItem key={r.revision} value={r.revision}>
                Revision {r.revision}
              </MenuItem>
            ))}
          </TextField>
        )}
        {hasReplicas && (
          <TextField
            select
            size="small"
            value={replica}
            onChange={(event) => setChosen(Number(event.target.value))}
            inputProps={{
              "aria-label": "Replica",
              "data-testid": "logs-replica",
            }}
            sx={{ minWidth: 130 }}
          >
            {replicas.map((index) => (
              <MenuItem key={index} value={index}>
                Replica {index + 1}
              </MenuItem>
            ))}
          </TextField>
        )}
        <TextField
          select
          size="small"
          value={timeRange}
          onChange={(event) => setTimeRange(event.target.value)}
          inputProps={{
            "aria-label": "Time range",
            "data-testid": "logs-time-range",
          }}
          sx={{ minWidth: 130 }}
        >
          {TIME_RANGES.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              {opt.label}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          size="small"
          value={severity}
          onChange={(event) => setSeverity(event.target.value)}
          inputProps={{
            "aria-label": "Severity",
            "data-testid": "logs-severity",
          }}
          sx={{ minWidth: 140 }}
        >
          {SEVERITIES.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              {opt.label}
            </MenuItem>
          ))}
        </TextField>
        <Typography typography="s2" color="text.secondary">
          {source === "runtime"
            ? deployment.liveRevision
              ? `Revision ${deployment.liveRevision}, as it runs. Not stored.${
                  hasReplicas
                    ? ` It has ${replicas.length} replicas, each with its own log: a call is in the log of the replica that took it.`
                    : ""
                }`
              : "Nothing is running."
            : "Build output and activation for this revision. Setup details are hidden."}
        </Typography>
      </Box>
      <LogViewer
        key={`${source}-${revision}-${hasReplicas ? replica : "only"}`}
        stream={filteredStream}
        height={{ xs: 380, sm: 480 }}
        testId={`${source}-log`}
        showRevision={source === "runtime"}
        source={source}
        emptyText={
          hasActiveFilter && (stream.lines?.length ?? 0) > 0
            ? "No log lines match the active filters."
            : source === "runtime"
              ? runtimeEmptyText(
                  deployment,
                  stream,
                  hasReplicas ? replica + 1 : null,
                )
              : "This revision has no log lines."
        }
      />
    </Box>
  );
}

LogsTab.propTypes = { deployment: PropTypes.object.isRequired };
