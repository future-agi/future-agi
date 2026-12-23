import { isBusy } from "./format";

/**
 * What keeps a deployment from answering calls although its last change
 * succeeded, or null when nothing does. EE leaves `status` at the last change
 * ("live") while an agent is paused, stopped or being deleted, so a page that
 * reads only the status calls an agent live that nobody can reach.
 *
 * - `paused` (`suspended`): shut down by a person, no container runs. While EE
 *   carries it out the mark is already set, so the running change tells
 *   `pausing` and `starting` apart. The list has no running change and says
 *   `paused` until the agent is live again.
 * - `stopped` (`stopped`): a hold on calls, set through the API.
 * - `deleting`: on its way out; the list hides it.
 */
export function holdOf(deployment) {
  if (!deployment) return null;
  const { deletion, stopped, suspended, status, operation } = deployment;
  if (deletion?.status === "deleting") {
    return { kind: "deleting", since: deletion.acceptedAt ?? null };
  }
  if (stopped || status === "stopped") {
    return {
      kind: "stopped",
      since: stopped?.at ?? null,
      reason: stopped?.reason || null,
    };
  }
  if (!suspended) return null;
  const changing = isBusy(status) ? operation?.action : null;
  return {
    kind:
      changing === "unsuspend"
        ? "starting"
        : changing === "suspend"
          ? "pausing"
          : "paused",
    since: suspended.at ?? null,
  };
}

/**
 * The last pause or start again when it failed, with the server's reason, or
 * null. A failed start leaves the agent paused, a failed pause leaves it
 * running. Only the detail says it; the list has no last operation.
 */
export function holdFailureOf(deployment) {
  const operation = deployment?.operation;
  if (operation?.status !== "failed") return null;
  const failed = { suspend: "pause", unsuspend: "start" }[operation.action];
  return failed ? { kind: failed, reason: operation.message || null } : null;
}

/** Why the last delete did not finish, or null. The deployment is still there. */
export function deleteFailureOf(deployment) {
  if (deployment?.deletion?.status !== "failed") return null;
  return deployment.deletion.error || "Something could not be removed.";
}
