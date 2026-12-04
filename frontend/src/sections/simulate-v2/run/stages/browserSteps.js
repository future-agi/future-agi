/*
  What the browser stage reads from a run's steps: how a target is worded on
  one line, when each step ended, and which one the run failed on.
*/
import { blockedAttemptsOf } from "../../_mock/browserAgents";

export const SPEEDS = [1, 1.5, 2];

const clip = (s, n = 34) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

/** A selector in plain words: `button:has-text('Add')` → `Add`. The raw one stays in the tooltip. */
export const shortTarget = (target = "") => {
  const t = String(target).trim();
  if (!t) return "";
  const part = (p) => {
    const text = p.match(/:has-text\(['"](.+?)['"]\)/);
    if (text) return text[1];
    const attr = p.match(/\[(?:name|type)=['"]?([^\]'"]+)['"]?\]/);
    if (attr) return attr[1];
    if (/^[#.]/.test(p)) return p.slice(1);
    return p.replace(/\[[^\]]*\]/g, "").trim() || p;
  };
  if (!/[#.[\]:>]/.test(t)) return clip(t);
  return clip(
    t
      .split(">>")
      .map((p) => part(p.trim()))
      .join(" › "),
  );
};

/** Seconds into the run when each step finished. */
export const endTimes = (steps = []) => {
  let acc = 0;
  return steps.map((s) => {
    acc += (s.duration || 0) / 1000;
    return acc;
  });
};

/** The step the run failed on, if it did and that step was played. */
export const failedIndexOf = (task, playedCount) =>
  task?.failStep != null && task.failStep < playedCount ? task.failStep : null;

/** Pages the browser tried to open and was refused, by the step they followed. */
export const blockedAfter = (task, sites = []) => {
  const byStep = {};
  blockedAttemptsOf(task, sites).forEach((b) => {
    byStep[b.after] = b;
  });
  return byStep;
};

/** One step as a row: verb, target, typed value, the reason given. Actors join a browser run too. */
export const lineOf = (step = {}) => {
  if (step.role === "actor")
    return {
      verb: "actor",
      target: step.actorName || "",
      raw: "",
      value: "",
      reason: step.text || "",
    };
  return {
    verb: step.action || step.tool || step.kind || "step",
    target: shortTarget(step.target || step.obs || step.text || ""),
    raw: step.target || "",
    value: step.value || "",
    reason: step.thought || step.note || "",
  };
};
