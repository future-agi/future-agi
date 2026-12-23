// What a deployment's tracing does right now, from the server's `observe`
// answer ({enabled, link, projectId, linkError}). Turned on and traces
// arriving are two facts: a deployment can be traced while its link to Observe
// is still being made, is broken, or was never set up on this server.

import { observeLinkState } from "./runMetrics";

export const TRACING = Object.freeze({
  /** The server says nothing about tracing. */
  UNKNOWN: "unknown",
  OFF: "off",
  ON: "on",
  /** On, and the link to Observe is being made. */
  LINKING: "linking",
  /** On, but traces do not reach Observe. */
  FAILING: "failing",
  /** On, but this server sends nothing to Observe. */
  NOT_LINKED: "not-linked",
});

const LABELS = {
  [TRACING.OFF]: "Tracing off",
  [TRACING.ON]: "Tracing on",
  [TRACING.LINKING]: "Tracing on, linking to Observe",
  [TRACING.FAILING]: "Tracing on, traces are not arriving",
  [TRACING.NOT_LINKED]: "Tracing on, not linked to Observe",
};

const LINK_STATES = {
  linked: TRACING.ON,
  pending: TRACING.LINKING,
  failing: TRACING.FAILING,
};

/** The setting the server holds, or null when it does not trace deployments. */
export function tracingSettingOf(deployment) {
  const observe = deployment?.observe;
  if (typeof observe?.enabled !== "boolean") return null;
  return {
    enabled: observe.enabled,
    captureContent: observe.enabled && observe.captureContent !== false,
  };
}

/**
 * The revision a change is made on. A stopped or paused deployment has one
 * too, though it serves nothing: the server takes a change there as well.
 */
export function tracedRevision(deployment) {
  const revision = deployment?.liveRevision;
  return Number.isSafeInteger(revision) && revision >= 1 ? revision : null;
}

/**
 * The revision a saved change starts with, while the live one still runs with
 * the setting it started with; null when nothing is waiting.
 */
function pendingRevisionOf(deployment) {
  const from = deployment?.observe?.appliesFromRevision;
  const live = tracedRevision(deployment);
  return Number.isSafeInteger(from) && live !== null && from > live
    ? from
    : null;
}

/** What is waiting, in a sentence, or null. */
export function pendingTracingText(deployment) {
  const from = pendingRevisionOf(deployment);
  if (from === null) return null;
  const word = deployment.observe.enabled ? "on" : "off";
  return `Saved: tracing is ${word} from revision ${from}. Revision ${tracedRevision(deployment)} keeps the setting it started with. Deploy a new version to use the change now.`;
}

/** Where this deployment's traces go: the setting alone sends none. */
export function traceTargetText(deployment) {
  const { kind, reason } = observeLinkState(deployment);
  if (kind === "linked")
    return "When it is on, every run sends a trace to this deployment's own Observe project.";
  if (kind === "pending")
    return "This deployment is being linked to its own Observe project. Traces arrive there once it is.";
  if (kind === "failing")
    return `Traces do not reach Observe now: ${reason || "the link failed."}`;
  return "This server sends no traces to Observe, so this setting has no effect until an administrator connects it.";
}

/** -> {state, label, projectId, projectName, reason}; label is null when unknown. */
export function tracingStateOf(deployment) {
  const observe = deployment?.observe;
  const link = observeLinkState(deployment);
  const state = !observe
    ? TRACING.UNKNOWN
    : observe.enabled === false
      ? TRACING.OFF
      : LINK_STATES[link.kind] ||
        (observe.enabled === true ? TRACING.NOT_LINKED : TRACING.UNKNOWN);
  const from = pendingRevisionOf(deployment);
  return {
    state,
    label:
      from === null
        ? LABELS[state] || null
        : `Tracing ${state === TRACING.OFF ? "off" : "on"} from revision ${from}`,
    projectId: link.projectId || null,
    projectName: observe?.projectName || null,
    reason: link.reason || null,
  };
}
