import { isCustomerSafe } from "src/sections/omega/shared/customerSafe";

import { UNDELETED, isBusy } from "./format";

/** The server's own words where a customer can read them, else null. */
const serverWords = (text) => (isCustomerSafe(text) ? text.trim() : null);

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
 * - `undeleted`: a delete failed and the agent does not run. EE does not say
 *   how far the delete came. It takes the previews and domains away first, so
 *   an agent can also run on after a failed delete: that one is not held.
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
  if (!suspended) {
    return deleteFailureOf(deployment) && !isBusy(status) && isDown(deployment)
      ? { kind: UNDELETED, since: deletion.completedAt ?? null }
      : null;
  }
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

// EE's last sentence about an agent that is down. It has no field of its own.
const START_WAIT = new RegExp(
  `(?:^| )(${[
    "Revision \\d+ waits for its turn to start again on this server\\.",
    "Revision \\d+ ended soon after it started\\. The server starts it again after a wait, longer each time\\.",
    "Revision \\d+ is down\\. The server keeps trying to start it again\\.",
    "Revision \\d+ is starting again\\. Calls are answered as soon as it is up\\.",
    "This server keeps trying to start it\\.",
  ].join("|")})$`,
);

/**
 * EE's own words about an agent that is down and that EE starts again by
 * itself, or null. The record goes on naming the live revision, or says that
 * the last change failed: neither tells that the agent comes back alone. It is
 * no hold: a rollback, a restart and a new version are possible.
 */
export function startWaitOf(deployment) {
  if (!deployment || holdOf(deployment) || isBusy(deployment.status))
    return null;
  return START_WAIT.exec(deployment.message ?? "")?.[1] ?? null;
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
  return failed
    ? { kind: failed, reason: serverWords(operation.message) }
    : null;
}

/** A replica that EE has shut down to rest, or is about to. */
const RESTING_STATES = new Set(["stopped", "draining"]);

const isResting = ({ state, status }) =>
  RESTING_STATES.has(
    String(state || status || "")
      .trim()
      .toLowerCase(),
  );

/** Scaled to zero: every replica rests, and the next call starts one. */
export const restsAtZero = ({ replicas, scale }) =>
  scale?.min === 0 &&
  Array.isArray(replicas) &&
  replicas.length > 0 &&
  replicas.every(isResting);

/** EE has started it, and it has not answered yet. */
export const isStartingAgain = (deployment) =>
  / is starting again\./.test(startWaitOf(deployment) ?? "");

/**
 * EE's sentence and what it means for callers; null while nothing waits. EE
 * says it only while no copy runs, however many the agent has.
 */
export function startWaitWords(deployment) {
  const waits = startWaitOf(deployment);
  // That sentence says itself when calls are answered.
  return waits && !isStartingAgain(deployment)
    ? `${waits} Until it runs, it answers no calls.`
    : waits;
}

/**
 * Nothing of it runs: no revision is live, or the live one does not answer
 * EE's own check although it is not asleep.
 */
export const isDown = (deployment) =>
  deployment.liveRevision === null ||
  (deployment.health?.status === "unreachable" && !restsAtZero(deployment));

/**
 * Whether the containers of a stopped agent run on. Behind a public address a
 * stop only holds the calls. Where the agent answers calls itself, EE also
 * shuts it down (an older EE does not), and then nothing answers EE's check.
 */
export const runsWhileStopped = (deployment) =>
  holdOf(deployment)?.kind === "stopped" &&
  !deployment.suspended &&
  !deployment.stopped?.closing &&
  Number.isSafeInteger(deployment.liveRevision) &&
  deployment.health?.status !== "unreachable";

/**
 * Why the last delete did not finish, or null. EE keeps that delete on the
 * record until the next one, also when somebody deploys the agent again. It is
 * over once a new version went live after it, whatever failed since then. A
 * restart, a rollback or a start again shows only that the agent itself is
 * still there, so the note stays. EE's list has no revisions, so the page reads
 * them (api/queries.js, useRowsAfterDelete).
 */
export function deleteFailureOf(deployment) {
  const { deletion, revisions } = deployment ?? {};
  if (deletion?.status !== "failed") return null;
  const failedAt = Date.parse(deletion.completedAt);
  if (
    revisions?.some(
      ({ createdAt, liveAt }) => liveAt && Date.parse(createdAt) > failedAt,
    )
  )
    return null;
  return serverWords(deletion.error) || "Something could not be removed.";
}

/**
 * Whether it ran after the delete that failed: a revision went live since, by
 * a restart too. A copy that went to rest later is no sign: EE gives the same
 * time to one whose start it refused before it began.
 */
export function hasRunSince({ deletion, revisions }) {
  const failedAt = Date.parse(deletion?.completedAt);
  return (
    Array.isArray(revisions) &&
    revisions.some(({ liveAt }) => Date.parse(liveAt) > failedAt)
  );
}

/**
 * After a delete that failed, an agent that nothing shows to be running: it
 * does not answer, or it sleeps, and what the next call would start may be
 * gone. EE goes on naming its live revision. One that ran since then is only
 * asleep. EE's list has no revisions, so there it is not known yet.
 */
export const mayBeGone = (deployment) =>
  Boolean(deleteFailureOf(deployment)) &&
  (isDown(deployment) ||
    (restsAtZero(deployment) &&
      Array.isArray(deployment.revisions) &&
      !hasRunSince(deployment)));
