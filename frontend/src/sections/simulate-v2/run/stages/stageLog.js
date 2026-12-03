/*
  What the tool and terminal stages read from a run: one row per call or
  command, with whatever the run recorded about how it went. Nothing is made
  up — a status comes from the call log, the step itself, or the step the run
  failed at; an exit code or file count shows only when the output states it.
*/

export const fmtMs = (ms) => {
  if (ms == null) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  return `${s < 10 ? s.toFixed(1) : Math.round(s)} s`;
};

const errored = (task, i) => task.verdict === "failed" && task.failStep === i;

/** Short `key=value` form of a call's arguments, for one line. */
export const shortArgs = (args) => {
  if (args == null) return "";
  if (typeof args !== "object") return String(args);
  return Object.entries(args)
    .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join("  ");
};

/** Pretty form of a result: JSON when it is JSON, else the text as it came. */
export const prettyResult = (r) => {
  if (r == null) return "";
  if (typeof r !== "string") return JSON.stringify(r, null, 2);
  try {
    const v = JSON.parse(r);
    return typeof v === "object" ? JSON.stringify(v, null, 2) : r;
  } catch {
    return r;
  }
};

/**
 * One row per tool call so far. status: ok | warn (a fault the agent got past)
 * | error (a call that failed, or the step the run failed at).
 */
export const toolRows = (task, visible) => {
  const used = new Set();
  const calls = task.callLog?.calls || [];
  return visible.map((s, i) => {
    const call = calls.find((c) => c.name === s.tool && !used.has(c.id));
    if (call) used.add(call.id);
    const fault = call?.fault;
    let status = "ok";
    let note = null;
    if (s.error || s.status === "error" || s.failed) {
      status = "error";
      note = typeof s.error === "string" ? s.error : null;
    } else if (fault) {
      status = fault.outcome === "failed" ? "error" : "warn";
      note = fault.note;
    } else if (call && call.status && call.status !== "ok") {
      status = "error";
    } else if (errored(task, i)) {
      status = "error";
    }
    return {
      id: s.id,
      n: i + 1,
      tool: s.tool,
      args: s.args,
      result: s.result,
      ms: s.ms,
      status,
      note,
    };
  });
};

const FAIL_OUT =
  /\b[1-9]\d* (failed|errors?)\b|\bFAILED\b|Traceback|command not found|\bexit (code|status):? [1-9]/;
const FILES_OUT = /(\d+) files?,?\s*\+(\d+)\s*[−-](\d+)/;

/** One row per command so far, with the files it changed when it says so. */
export const commandRows = (task, visible) =>
  visible.map((s, i) => {
    const out = String(s.out ?? "");
    const failed =
      (s.exit != null && Number(s.exit) !== 0) ||
      (s.exit == null && FAIL_OUT.test(out));
    const m = out.match(FILES_OUT);
    return {
      id: s.id,
      n: i + 1,
      cmd: s.cmd,
      out,
      lines: out.split("\n"),
      ms: s.ms,
      exit: s.exit ?? null,
      failed: failed || (s.exit == null && errored(task, i) && !out),
      files: m
        ? { n: Number(m[1]), add: Number(m[2]), del: Number(m[3]) }
        : null,
    };
  });

export const sumMs = (rows, upTo = rows.length) =>
  rows.slice(0, upTo).reduce((a, r) => a + (r.ms || 0), 0);
