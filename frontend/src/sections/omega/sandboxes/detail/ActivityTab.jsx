import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { errorToShow } from "src/sections/omega/shared/omegaStates";

import { useActivity } from "../api/queries";
import SandboxErrorState from "../components/SandboxErrorState";
import { LoadingRows } from "../components/SessionGate";
import StatePanel from "../components/StatePanel";
import {
  EMPTY,
  formatBytes,
  formatCpus,
  formatExactTime,
  formatMemoryMb,
  formatMs,
  timeAgo,
  verbLabel,
} from "../lib/format";

const mono = { fontFamily: "monospace", fontSize: 11 };
// What the server says, besides "ok", of something that worked.
const FINE = new Set(["ok", "applied"]);
// A command or code with one of these ran, however it ended.
const RUNS = new Set(["sandbox.exec", "sandbox.code", "sandbox.computer_pipe"]);
const FAILED = new Set(["failed", "error", "exited", "aborted", "overflow"]);
// A choice or a limit, not a failure: these stay in the quiet colour.
const ENDED = new Set(["cancelled", "timed_out", "closed", "idle"]);

/** One line's outcome: did it happen, did it work, and what to say of it. */
function readOutcome({ verb, outcome, detail }) {
  const ok =
    FINE.has(outcome) || (outcome === "exited" && detail?.exitCode === 0);
  const runs = RUNS.has(verb);
  const quiet =
    ok || !outcome || outcome === "pending" || (runs && ENDED.has(outcome));
  let done = quiet || (runs && FAILED.has(outcome));
  // The connection to it broke: it may have run in part, or not at all.
  if (runs && outcome === "runtime_error") done = null;
  // The server's own word: only what comes after it went wrong.
  if (detail?.operationCompleted === true) done = true;
  return {
    ok,
    quiet,
    done,
    words: ok || !outcome ? "" : `${outcome.replace(/_/g, " ")} · `,
  };
}

// One answer of the server holds this many, the newest.
const MOST_LINES = 100;
const WAKE_MS = 2 * 60_000;
// What starts and stops a sandbox.
const LIFE = new Set([
  "sandbox.create",
  "sandbox.restore",
  "sandbox.start",
  "sandbox.pause",
  "sandbox.hibernate",
  "sandbox.resume",
  "sandbox.stop-intent",
  "sandbox.stop-kept-in-place",
]);
/**
 * Waking up is written as two lines, the container's start and "Resumed". The
 * start is left out when "Resumed" is the next thing that happened to the
 * sandbox. `lines` are the newest first.
 */
function withoutWakeStarts(lines) {
  let next = null;
  return lines.filter((line) => {
    if (!LIFE.has(line.verb)) return true;
    const resumed = next?.verb === "sandbox.resume" ? next : null;
    next = line;
    return !(
      resumed &&
      line.verb === "sandbox.start" &&
      ["resume", "auto_resume"].includes(line.detail?.cause) &&
      Date.parse(resumed.at) - Date.parse(line.at) < WAKE_MS
    );
  });
}

const sizeText = (cpus, memoryMb) =>
  typeof cpus === "number" && typeof memoryMb === "number"
    ? `${formatCpus(cpus)}, ${formatMemoryMb(memoryMb)}`
    : null;

/** The size it got, after the one it had before when that is another one. */
function newSizeText(d) {
  const now = sizeText(d.cpus, d.memoryMb);
  const before = sizeText(d.cpusBefore, d.memoryMbBefore);
  return now && before && before !== now ? `${before} → ${now}` : now;
}
const SIZED = new Set(["sandbox.create", "sandbox.restore", "sandbox.resize"]);

/** The detail line of one audit entry: the command, file path or exit, never content. */
function detailText(line, { done }) {
  const d = line.detail || {};
  const parts = [];
  if (SIZED.has(line.verb) && newSizeText(d)) parts.push(newSizeText(d));
  if (typeof d.command === "string") parts.push(`$ ${d.command}`);
  if (typeof d.path === "string") parts.push(d.path);
  if (typeof d.from === "string" && typeof d.to === "string")
    parts.push(`${d.from} → ${d.to}`);
  if (d.recursive === true) parts.push("and everything in it");
  // Such a deletion removes what it can.
  if (d.recursive === true && !done && line.outcome !== "not_found")
    parts.push("some of it may be gone");
  if (typeof d.bytes === "number") parts.push(formatBytes(d.bytes));
  if (d.reclaimedBytes > 0)
    parts.push(`${formatBytes(d.reclaimedBytes)} freed`);
  if (typeof d.exitCode === "number" && d.exitCode >= 0)
    parts.push(`exit ${d.exitCode}`);
  if (typeof d.durationMs === "number") parts.push(formatMs(d.durationMs));
  return parts.join(" · ");
}

export default function ActivityTab({ sandbox }) {
  const activity = useActivity(sandbox.id);
  if (activity.isLoading) return <LoadingRows rows={4} />;
  const error = errorToShow(activity);
  if (error)
    return (
      <SandboxErrorState
        compact
        error={error}
        onRetry={() => activity.refetch()}
      />
    );
  const lines = withoutWakeStarts(
    [...(activity.data ?? [])].sort(
      (a, b) => Date.parse(b.at) - Date.parse(a.at),
    ),
  );
  if (lines.length === 0) {
    return (
      <StatePanel
        compact
        icon="activity"
        title="No activity yet"
        description={
          sandbox.readOnly
            ? "This sandbox belongs to an agent run; its steps are in the run itself."
            : "Commands, file writes, snapshots and lifecycle changes appear here."
        }
      />
    );
  }
  return (
    <Box
      component="ol"
      data-testid="activity-list"
      sx={{
        listStyle: "none",
        m: 0,
        p: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      {lines.map((line, index) => {
        const outcome = readOutcome(line);
        const detail = detailText(line, outcome);
        return (
          <Box
            component="li"
            key={`${line.at}:${index}`}
            data-testid="activity-row"
            data-verb={line.verb}
            sx={{
              px: 2,
              py: 1.25,
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "140px 1fr auto" },
              gap: { xs: 0.25, sm: 2 },
              alignItems: "baseline",
              borderTop: index ? "1px solid" : "none",
              borderColor: "divider",
            }}
          >
            <Typography
              typography="s2"
              color="text.secondary"
              title={formatExactTime(line.at)}
            >
              {timeAgo(line.at)}
            </Typography>
            <Box sx={{ minWidth: 0 }}>
              <Typography typography="s1" color="text.primary">
                {verbLabel(line.verb, outcome.done)}
              </Typography>
              {detail && (
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ ...mono, overflowWrap: "anywhere" }}
                >
                  {detail}
                </Typography>
              )}
            </Box>
            <Typography
              typography="s2"
              sx={{
                color: outcome.quiet ? "text.secondary" : "error.main",
              }}
            >
              {outcome.words}
              {line.actor || EMPTY}
            </Typography>
          </Box>
        );
      })}
      {activity.data.length >= MOST_LINES && (
        <Typography
          component="li"
          typography="s2"
          color="text.secondary"
          data-testid="activity-older"
          sx={{
            px: 2,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          Only the newest {MOST_LINES} actions are shown.
        </Typography>
      )}
    </Box>
  );
}

ActivityTab.propTypes = { sandbox: PropTypes.object.isRequired };
