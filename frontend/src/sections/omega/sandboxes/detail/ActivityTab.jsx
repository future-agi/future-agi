import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { useActivity } from "../api/queries";
import SandboxErrorState from "../components/SandboxErrorState";
import { LoadingRows } from "../components/SessionGate";
import StatePanel from "../components/StatePanel";
import {
  actorLabel,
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
// Outcomes that are a choice or a limit, not a failure, stay in the quiet colour.
const QUIET_OUTCOMES = new Set(["cancelled", "timed_out", "closed", "pending"]);
// A command or code with one of these ran, however it ended.
const RUNS = new Set(["sandbox.exec", "sandbox.code", "sandbox.computer_pipe"]);
const RAN = new Set(["failed", "error", "exited", "aborted"]);

/** One line's outcome: did it happen, did it work, and what to say of it. */
function readOutcome({ verb, outcome, detail }) {
  const ok =
    FINE.has(outcome) || (outcome === "exited" && detail?.exitCode === 0);
  const quiet = ok || !outcome || QUIET_OUTCOMES.has(outcome);
  return {
    ok,
    quiet,
    done: quiet || (RUNS.has(verb) && RAN.has(outcome)),
    words: ok || !outcome ? "" : `${outcome.replace(/_/g, " ")} · `,
  };
}

const WAKE_MS = 2 * 60_000;
/**
 * Waking up is written as two lines, the container's start and "Resumed". The
 * start is left out when the other one is there.
 */
const withoutWakeStarts = (lines) =>
  lines.filter(
    ({ verb, at, detail }) =>
      verb !== "sandbox.start" ||
      !["resume", "auto_resume"].includes(detail?.cause) ||
      !lines.some((other) => {
        const later = Date.parse(other.at) - Date.parse(at);
        return other.verb === "sandbox.resume" && later >= 0 && later < WAKE_MS;
      }),
  );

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
function detailText(line) {
  const d = line.detail || {};
  const parts = [];
  if (SIZED.has(line.verb) && newSizeText(d)) parts.push(newSizeText(d));
  if (typeof d.command === "string") parts.push(`$ ${d.command}`);
  if (typeof d.path === "string") parts.push(d.path);
  if (typeof d.from === "string" && typeof d.to === "string")
    parts.push(`${d.from} → ${d.to}`);
  if (d.recursive === true) parts.push("and everything in it");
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
  if (activity.error)
    return (
      <SandboxErrorState
        compact
        error={activity.error}
        onRetry={() => activity.refetch()}
      />
    );
  const lines = withoutWakeStarts(activity.data ?? []).sort(
    (a, b) => Date.parse(b.at) - Date.parse(a.at),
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
        const detail = detailText(line);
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
              {actorLabel(line.actor)}
            </Typography>
          </Box>
        );
      })}
    </Box>
  );
}

ActivityTab.propTypes = { sandbox: PropTypes.object.isRequired };
