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
  return deployment.keepTrafficOffer === true
    ? SWITCHOVER.CHOICE
    : SWITCHOVER.GAP;
}

/**
 * Why a switch asked for with a second copy was not accepted, or null for the
 * refusals that mean the same without one (someone else changed the
 * deployment). `refresh`: the switch may be under way, so look before sending
 * it again. Otherwise nothing was changed.
 */
export function secondCopyProblem(error) {
  if (!error) return null;
  if (error.code === "deployment_busy")
    return {
      refresh: true,
      message:
        "Another change is still running, or the second copy is still starting. Refresh to see where it is.",
    };
  if (!error.status)
    return {
      refresh: true,
      message:
        "The answer was lost, so the switch may be under way. Refresh to see where it is.",
    };
  if (["limit_reached", "validation", "internal"].includes(error.code))
    return {
      refresh: false,
      message:
        "A second copy of the agent could not be started, so nothing was changed. Switch the choice above off to go on without it, or try again later.",
    };
  return null;
}
