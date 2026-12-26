// What a deployment's tracing does right now, from the server's `observe`
// answer ({enabled, link, projectId, linkError}). Turned on and traces
// arriving are two facts: a deployment can be traced while its link to Observe
// is still being made, is broken, or was never set up on this server.

import { isCustomerSafe } from "src/sections/omega/shared/customerSafe";

import { isBusy } from "./format";
import { holdOf } from "./holdState";
import { observeLinkState } from "./runMetrics";

/** Where no trace of this workspace can reach Observe, whatever the setting of a deployment is. */
export const TRACES_NOT_SENT =
  "This server does not send deployment traces to Observe. An administrator maps this workspace to Future AGI Observe to turn it on.";

/**
 * Whether traces can reach Observe: the server says it for the workspace
 * (`limits`) and in the detail of a deployment (`observe`). An older server says
 * it in neither place for a new one: then this is undefined, and no reason to
 * claim anything.
 */
export function tracesAreSent(limits, observe) {
  if (typeof limits?.sendsTraces === "boolean") return limits.sendsTraces;
  return observe?.link === "off" ? false : undefined;
}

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

/**
 * What is waiting, in a sentence, or null. Every deploy sends the setting
 * again, so "on" is often no change at all, and the sentence does not call it
 * one. A new version is no advice while the server refuses it.
 */
export function pendingTracingText(deployment) {
  const from = pendingRevisionOf(deployment);
  if (from === null) return null;
  const live = tracedRevision(deployment);
  const canDeploy = !holdOf(deployment) && !isBusy(deployment.status);
  if (deployment.observe.enabled)
    return `Tracing is on for revision ${from} and later. Revision ${live} runs with the setting it started with.`;
  return `Saved: tracing is off from revision ${from}. Revision ${live} keeps the setting it started with.${canDeploy ? " Deploy a new version to use the change now." : ""}`;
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

const TEXTS_KEPT_OUT =
  "What was asked and answered is kept out of this workspace's traces, whatever you choose here. They show the steps, their names, times and token counts.";
const MASKED_KINDS = {
  email: "email addresses",
  phone: "phone numbers",
  card: "card numbers",
  "api-key": "API keys",
  own: "what this server's own rules find",
};

/** What is replaced in the traces: only the kinds that the server names. */
function maskedText(kinds) {
  const known = (Array.isArray(kinds) ? kinds : []).filter(
    (kind) => MASKED_KINDS[kind],
  );
  if (!known.length)
    return "Personal data that the server finds in traces is replaced before they are sent.";
  const words = known.map((kind) => MASKED_KINDS[kind]);
  const last = words.pop();
  const what = words.length ? `${words.join(", ")} and ${last}` : last;
  const verb = known.length === 1 && known[0] === "own" ? "is" : "are";
  const label = known[0] === "own" ? "[masked]" : `[${known[0]}]`;
  return `In traces, ${what} ${verb} replaced before they are sent, for example with ${label}.`;
}

/**
 * What the server lets pass of this workspace's traces, whatever the setting of
 * the deployment says, and whom to ask for a change, in the server's words:
 * only the server knows who runs it. Null when there is nothing to say, or an
 * older server does not say it.
 */
export function traceRuleOf(deployment) {
  const rule = deployment?.observe?.contentRule;
  const noContent = rule?.content === false;
  if (!noContent && rule?.masked !== true) return null;
  const change =
    typeof rule.change === "string" && isCustomerSafe(rule.change)
      ? ` ${rule.change}`
      : "";
  return {
    noContent,
    text: `${noContent ? TEXTS_KEPT_OUT : maskedText(rule.kinds)}${change}`,
  };
}

/** -> {state, projectId, projectName, reason} */
export function tracingStateOf(deployment) {
  const observe = deployment?.observe;
  const link = observeLinkState(deployment);
  const state = !observe
    ? TRACING.UNKNOWN
    : observe.enabled === false
      ? TRACING.OFF
      : LINK_STATES[link.kind] ||
        (observe.enabled === true ? TRACING.NOT_LINKED : TRACING.UNKNOWN);
  return {
    state,
    projectId: link.projectId || null,
    projectName: observe?.projectName || null,
    reason: link.reason || null,
  };
}
