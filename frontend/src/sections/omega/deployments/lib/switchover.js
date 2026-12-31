import { startWaitOf } from "./holdState";
import { isHostOnly } from "./reach";

// What callers notice while a rollback or redeploy starts another revision.
//
// The server says it on the detail: `rollbackContinuity` is "continuous" while
// at least two copies serve (they are replaced one at a time), and
// `keepTrafficOffer` is true when it can start a second copy for the switch.
//
// Both count only for a deployment with a public address, where calls are
// spread over the copies. Without one, callers reach the first copy directly:
// a second copy takes none of their calls, so nothing is offered or promised.
//
// Nor is the choice offered for a deployment limited to one copy. Each copy
// keeps its own data, and there the second one is not started again after the
// switch: conversations and runs it accepted could not be opened afterwards.

export const SWITCHOVER = Object.freeze({
  /** New calls keep getting answers by themselves. */
  CONTINUOUS: "continuous",
  /** They do when a second copy is started for the switch. */
  CHOICE: "choice",
  /** Nobody gets an answer until the revision has started. */
  GAP: "gap",
  /** Nobody gets one now either: the agent is down. */
  DOWN: "down",
});

export function switchoverOf(deployment) {
  if (startWaitOf(deployment)) return SWITCHOVER.DOWN;
  if (!deployment || isHostOnly(deployment)) return SWITCHOVER.GAP;
  if (deployment.rollbackContinuity === "continuous")
    return SWITCHOVER.CONTINUOUS;
  return deployment.keepTrafficOffer === true && deployment.scale?.max > 1
    ? SWITCHOVER.CHOICE
    : SWITCHOVER.GAP;
}

/**
 * What callers notice where the deployment itself decides it, or null where the
 * release does. The form for a new version, Roll back and Redeploy all say it.
 */
export function switchoverWords(mode, revision) {
  if (mode === SWITCHOVER.DOWN)
    return `The agent answers calls again once revision ${revision} has started.`;
  if (mode === SWITCHOVER.CONTINUOUS)
    return "New conversations and runs keep getting answers: more than one copy is running, and they are replaced one at a time. Calls of LangGraph clients, A2A, MCP and your own routes wait while the first one is replaced.";
  return null;
}

/** The server says that this deployment has a gap, whatever the release promises. */
export const hasBriefGap = (deployment) =>
  deployment?.rollbackContinuity === "brief_interruption";

/** The sign-in step before a request failed: the request itself never left. */
const NOT_SENT = new Set([
  "session_exchange_throttled",
  "session_exchange_unavailable",
  "invalid_session_exchange_response",
  "omega_reauthentication_required",
]);
export const isNotSent = (error) => NOT_SENT.has(error?.code);

/** The request left and no answer came back: the server may have taken it. */
const isUnanswered = ({ code, status }) =>
  code
    ? code === "network_error" || code === "omega_remote_unreachable"
    : !status || status === 502 || status === 504;

/** The server may have taken a request that failed so, or holds an earlier one. */
export const leavesOpen = (error) =>
  Boolean(error) &&
  (error.code === "deployment_busy" ||
    error.code === "omega_remote_timeout" ||
    (!NOT_SENT.has(error.code) && isUnanswered(error)));

/**
 * What became of a request that has no good answer: "asked" when the
 * deployment now shows the change that was asked for, "other" when another one
 * began instead, "" while nothing is known. `before` is the number of the last
 * change when the request was sent.
 */
export function startedSwitch(deployment, { action, revision, error, before }) {
  const operation = deployment?.operation;
  if (!leavesOpen(error) || before === null || !(operation?.seq > before))
    return "";
  if (operation.action === action && operation.revision === revision)
    return "asked";
  // Refused because of that other change: the refusal says so already.
  return error.code === "deployment_busy" ? "" : "other";
}

/**
 * Why a switch asked for with a second copy has no good answer yet, or null
 * for the refusals that mean the same without one.
 *
 * `refresh`: look at the deployment before sending it again. `retry`: the same
 * request can be sent again. `waiting`: nothing went wrong so far.
 * `canSwitchOff`: the choice is on screen, so the text may point at it.
 */
export function secondCopyProblem(error, canSwitchOff) {
  if (!error) return null;
  if (NOT_SENT.has(error.code))
    return {
      retry: true,
      message: `This request was not sent, so it changed nothing. ${error.message}`,
    };
  // The server answers once the second copy runs. The gateway between it and
  // the browser may stop waiting earlier; the server goes on all the same.
  if (error.code === "omega_remote_timeout")
    return {
      refresh: true,
      waiting: true,
      message:
        "The second copy needs more time to start. The switch goes on by itself once it runs, and this page can take a minute to show it. If it cannot start, nothing changes.",
    };
  if (isUnanswered(error))
    return {
      refresh: true,
      message:
        "The answer was lost, so the switch may be under way. Refresh to see where it is.",
    };
  // Often the switch sent a moment ago, which holds the deployment until its
  // second copy runs. Going on without a second copy would be refused as well.
  if (error.code === "deployment_busy")
    return {
      refresh: true,
      message:
        "A change to this deployment is still running, so this one was not started. Refresh in a minute to see where it is.",
    };
  // The deployment lost its public address or its room for a second copy after
  // the question was drawn. The page it reloads makes no such offer.
  if (error.code === "validation")
    return {
      refresh: true,
      message:
        "This agent cannot run a second copy for the switch any more, so nothing was changed. Refresh to see what it can do now.",
    };
  if (error.code === "limit_reached" || error.code === "internal")
    return {
      message: `A second copy of the agent could not be started, so nothing was changed. Try again later${canSwitchOff ? ", or switch the choice above off to go on without a second copy" : ""}.`,
    };
  return null;
}
