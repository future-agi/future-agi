/**
 * Pure helpers for reading, summarizing, filtering, and exporting a normalized
 * sandbox log view model.
 */

export const LOG_KEPT_DAYS = 30;

/** 24-hour HH:MM:SS clock string for an epoch-ms timestamp. */
export function formatClock(ms) {
  if (ms == null) return "";
  const numeric = Number(ms);
  if (!Number.isFinite(numeric)) return "";
  return new Date(numeric).toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

/** Human-readable duration: "" when nullish, "Ns" under 60s, else "Nm SSs". */
export function formatSpan(ms) {
  if (ms == null) return "";
  const numeric = Number(ms);
  if (!Number.isFinite(numeric)) return "";
  const s = Math.max(0, Math.round(numeric / 1000));
  return s < 60
    ? `${s}s`
    : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

/** Percentage of total duration: "<1%" below 1%, else rounded whole percent. */
export function shareOf(ms, total) {
  if (ms == null || !total || total <= 0) return "<1%";
  const pct = (ms / total) * 100;
  return pct < 1 ? "<1%" : `${Math.round(pct)}%`;
}

/**
 * One-line summary of a step so the log reads without opening it:
 * - If the step has any error line, find the FIRST error line, walk forward
 *   while consecutive lines are error lines, and return that last error line's
 *   trimmed text (e.g. the exception message at the bottom of a traceback).
 * - Else look at the last non-debug line: if it is a warning, that warning is
 *   the step's headline (e.g. an Epoch candidate "Not kept: ...").
 * - Otherwise return the last info line (falling back to the last non-debug
 *   line), stripped of a leading "$ ".
 * - When `step.lines` is empty, fall back to a backend-provided `step.summary`.
 */
export function summaryOf(step) {
  const lines = step?.lines || [];
  if (!lines.length) {
    return step?.summary ? String(step.summary).trim() : "";
  }
  const first = lines.findIndex((l) => l.level === "error");
  if (first >= 0) {
    let end = first;
    while (lines[end + 1]?.level === "error") end += 1;
    return (lines[end].text || "").trim();
  }
  const reversed = [...lines].reverse();
  const closing = reversed.find((l) => l.level !== "debug");
  const last =
    closing?.level === "warn"
      ? closing
      : reversed.find((l) => l.level === "info") || closing;
  if (last) {
    return (last.text || "").replace(/^\$\s*/, "").trim();
  }
  return step?.summary ? String(step.summary).trim() : "";
}

/**
 * True when a step has no errors and either carries status === "warning" or
 * ends on a warning (its last non-debug line is level === "warn").
 */
export function stepEndedOnWarning(step) {
  if (!step) return false;
  const lines = step.lines || [];
  const hasErrors =
    step.status === "failed" ||
    (step.errorCount != null && step.errorCount > 0) ||
    lines.some((l) => l.level === "error");
  if (hasErrors) return false;
  if (step.status === "warning") return true;
  const closing = [...lines].reverse().find((l) => l.level !== "debug");
  return closing?.level === "warn";
}

/** The first error line of a log, with its step, or null. */
export function firstErrorOf(log) {
  for (const step of log?.steps || []) {
    for (const line of step.lines || []) {
      if (line.level === "error") return { step, line };
    }
  }
  return null;
}

/** Prefer the final runtime-validation failure over errors in dependency cleanup logs. */
export function errorExcerptOf(log, before = 4, after = 2) {
  let runtimeFailure = null;
  const buildSteps =
    log?.kind === "build" && log?.outcome === "failed" ? log.steps || [] : [];
  for (const step of buildSteps) {
    for (const line of step.lines || []) {
      if (/\bRuntimeValidationError:/.test(line.text || "")) {
        runtimeFailure = { step, line };
      }
    }
  }
  const hit = runtimeFailure || firstErrorOf(log);
  if (!hit) return null;
  const { step, line } = hit;
  const lines = step.lines || [];
  let end = lines.indexOf(line);
  while (lines[end + 1]?.level === "error") end += 1;
  return {
    step,
    lines: lines.slice(Math.max(0, end - before), end + 1 + after),
  };
}

/**
 * Map of turn index -> first error line ID for a trial log, merging backend
 * `turnErrorMarkers` with any error lines carrying a `turn` index.
 */
export function errorTurnsOf(trialLog) {
  const out = {};
  const markers = trialLog?.turnErrorMarkers;
  if (markers && typeof markers === "object") {
    Object.entries(markers).forEach(([turn, lineId]) => {
      if (lineId != null) out[turn] = lineId;
    });
  }
  for (const step of trialLog?.steps || []) {
    for (const line of step.lines || []) {
      if (
        line.level === "error" &&
        line.turn != null &&
        out[line.turn] == null
      ) {
        out[line.turn] = line.id;
      }
    }
  }
  return out;
}

/** Plain-text export of a log, matching the download contract. */
export function logText(log, startedAt = log?.sandbox?.startedAt ?? null) {
  const stamp = (line) => {
    if (line.ts) {
      const parsed = Date.parse(line.ts);
      if (Number.isFinite(parsed)) return new Date(parsed).toISOString();
    }
    if (startedAt != null && line.t != null) {
      return new Date(startedAt + line.t).toISOString();
    }
    return "";
  };
  return (log?.steps || [])
    .flatMap((step) => [
      `## ${step.label} (${step.status})`,
      ...(step.lines || []).map((line) => {
        const ts = stamp(line);
        const level = String(line.level || "info")
          .toUpperCase()
          .padEnd(5);
        const source = line.source || "system";
        const body = `${level} [${source}] ${line.text || ""}`;
        return ts ? `${ts} ${body}` : body;
      }),
    ])
    .join("\n");
}

/** Trigger a client-side UTF-8 plain-text file download and defer URL cleanup. */
export function triggerTextDownload(text, filename) {
  const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
