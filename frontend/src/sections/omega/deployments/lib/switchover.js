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
});

export function switchoverOf(deployment) {
  if (!deployment || isHostOnly(deployment)) return SWITCHOVER.GAP;
  if (deployment.rollbackContinuity === "continuous")
    return SWITCHOVER.CONTINUOUS;
  return deployment.keepTrafficOffer === true && deployment.scale?.max > 1
    ? SWITCHOVER.CHOICE
    : SWITCHOVER.GAP;
}

/** What to do when the second copy itself is in the way. */
export const WITHOUT_SECOND_COPY =
  "switch the choice above off to go on without a second copy";

/**
 * Why a switch asked for with a second copy has no good answer yet, or null
 * for the refusals that mean the same without one. `refresh`: look at the
 * deployment before sending it again. Otherwise nothing was changed.
 * `waiting`: nothing went wrong so far.
 */
export function secondCopyProblem(error) {
  if (!error) return null;
  if (error.code === "deployment_busy")
    return {
      refresh: true,
      message: `Another change is still running, or the second copy is still starting. Refresh in a minute to see where it is. If this comes back, ${WITHOUT_SECOND_COPY}.`,
    };
  // The server answers once the second copy runs. What stands between it and
  // the browser may stop waiting earlier; the server goes on all the same.
  if (error.status === 504)
    return {
      refresh: true,
      waiting: true,
      message:
        "The second copy needs more time to start. The switch goes on by itself once it runs, and this page can take a minute to show it. If it cannot start, nothing changes.",
    };
  if (!error.status || error.status === 502)
    return {
      refresh: true,
      message:
        "The answer was lost, so the switch may be under way. Refresh to see where it is.",
    };
  if (["limit_reached", "validation", "internal"].includes(error.code))
    return {
      refresh: false,
      message: `A second copy of the agent could not be started, so nothing was changed. Try again later, or ${WITHOUT_SECOND_COPY}.`,
    };
  return null;
}
