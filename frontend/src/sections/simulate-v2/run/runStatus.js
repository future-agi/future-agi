import { staleSince } from "../_mock/optimizationRuns";

const FINISHED_RAW = ["passed", "failed", "completed", "finished", "done"];

/* "timed_out" -> "Timed out": a status we don't know shows its own name. */
const sentenceCase = (raw) => {
  const text = raw.replace(/[_-]+/g, " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
};

/* Recorded runs carry status "running" until they finish, then "passed" /
   "failed" — which is the verdict, not the state. Trials are always done.
   A status we don't know shows as its own name, never as "Finished". */
export const runStatus = (r) => {
  const raw = String(r?.status || "")
    .toLowerCase()
    .trim();
  if (r?.kind === "trial") return "Finished";
  /* The spending limit or the person stopped new scenarios starting. */
  if (r?.finishedAt && r?.budget?.stoppedBy) return "Stopped";
  /* Asked to stop, still finishing what had started. */
  if (r?.stopping && !r?.finishedAt) return "Stop requested";
  /* Unfinished for over a day, or lost to infrastructure: Interrupted —
     not an agent failure; Retry interrupted picks it up. */
  if ((raw === "running" || raw === "queued") && !r.finishedAt && staleSince(r))
    return "Interrupted";
  if (raw === "queued" || raw === "pending") return "Queued";
  if (raw === "running" && !r.finishedAt) return "Running";
  if (["cancelled", "canceled", "stopped", "aborted"].includes(raw))
    return "Stopped";
  if (["error", "errored", "crashed", "interrupted"].includes(raw))
    return "Interrupted";
  if (FINISHED_RAW.includes(raw)) return "Finished";
  if (!raw) return "Finished";
  /* A run still marked running but already finished reads as finished. */
  if (raw === "running") return "Finished";
  return sentenceCase(raw);
};
