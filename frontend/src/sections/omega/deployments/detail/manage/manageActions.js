import { UNDELETED, isBusy } from "../../lib/format";
import { holdOf } from "../../lib/holdState";

const RUN = {
  pause: { kind: "pause", label: "Pause", icon: "pause" },
  start: { kind: "start", label: "Start again", icon: "play" },
  resume: { kind: "resume", label: "Resume", icon: "play" },
};

const NOT_RUNNING = "Nothing is running.";
const WAIT = "Wait for the current change to finish.";
const LEAVING = "This deployment is being deleted.";
const SILENT = "It does not answer. Restart it first.";

/**
 * What an owner or admin can do with a deployment as it is now, in the order
 * the menu and the Settings tab show it. `reason` says why an action cannot be
 * used at the moment, in words. EE refuses it then too, except for a new token
 * of an agent that is down after a failed delete: that is a restart too, and
 * when it fails nobody knows which token counts. A restart shows whether such
 * an agent can still run.
 */
export function manageActions(deployment) {
  const hold = holdOf(deployment)?.kind ?? null;
  const live = Number.isSafeInteger(deployment?.liveRevision);
  const undeleted = hold === UNDELETED;
  let blocked = "";
  if (hold === "deleting") blocked = LEAVING;
  else if (isBusy(deployment?.status)) blocked = WAIT;

  let off = "";
  if (hold === "stopped") off = "Resume it first.";
  else if (hold && !undeleted) off = "Start it again first.";

  const pause = { ...RUN.pause, reason: blocked || (live ? "" : NOT_RUNNING) };
  let run = [pause];
  // A stop holds the calls and keeps the agent running, so it can still be
  // shut down.
  if (hold === "stopped")
    run = [
      { ...RUN.resume, reason: blocked },
      ...(deployment.suspended ? [] : [pause]),
    ];
  else if (hold && !undeleted && hold !== "deleting")
    run = [{ ...RUN.start, reason: blocked }];

  return [
    ...run,
    {
      kind: "restart",
      label: "Restart",
      icon: "refresh",
      reason: blocked || off || (live ? "" : NOT_RUNNING),
    },
    {
      kind: "token",
      label: "New access token",
      icon: "key",
      reason:
        blocked || off || (undeleted ? (live ? SILENT : NOT_RUNNING) : ""),
    },
    {
      kind: "delete",
      label: "Delete",
      icon: "trash",
      reason: blocked,
      danger: true,
    },
  ];
}

export const manageAction = (deployment, kind) =>
  manageActions(deployment).find((action) => action.kind === kind);

export const DELETE_CONSEQUENCE =
  "This stops the agent and deletes its revisions, settings, logs, stored runs and files for good, and the preview deployments, hosted databases, custom domains and access keys that belong to it. Programs that call it get an error. Secrets in the workspace vault stay.";

export const ASK_AN_ADMIN =
  "Only owners and admins of the organization can change this deployment. Ask one of them.";
