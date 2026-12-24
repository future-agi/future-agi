import { isBusy } from "../../lib/format";
import { holdOf } from "../../lib/holdState";

const RUN = {
  pause: { kind: "pause", label: "Pause", icon: "pause" },
  start: { kind: "start", label: "Start again", icon: "play" },
  resume: { kind: "resume", label: "Resume", icon: "play" },
};

const LEAVING = {
  deleting: "This deployment is being deleted.",
  undeleted: "It does not run, and a delete of it did not finish.",
};
const NOT_RUNNING = "Nothing is running.";
const WAIT = "Wait for the current change to finish.";

/**
 * What an owner or admin can do with a deployment as it is now, in the order
 * the menu and the Settings tab show it. `reason` says why an action cannot be
 * used at the moment, in words. EE refuses it then too, except for an agent
 * that is down after a failed delete: there it tries and fails, because what
 * it needs may be gone.
 */
export function manageActions(deployment) {
  const hold = holdOf(deployment)?.kind ?? null;
  const live = Number.isSafeInteger(deployment?.liveRevision);
  const blocked = LEAVING[hold] || (isBusy(deployment?.status) ? WAIT : "");

  let off = "";
  if (hold === "stopped") off = "Resume it first.";
  else if (hold) off = "Start it again first.";

  const pause = { ...RUN.pause, reason: blocked || (live ? "" : NOT_RUNNING) };
  let run = [pause];
  // A stop holds the calls and keeps the agent running, so it can still be
  // shut down.
  if (hold === "stopped")
    run = [
      { ...RUN.resume, reason: blocked },
      ...(deployment.suspended ? [] : [pause]),
    ];
  else if (hold && !LEAVING[hold]) run = [{ ...RUN.start, reason: blocked }];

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
      reason: blocked || off,
    },
    {
      kind: "delete",
      label: "Delete",
      icon: "trash",
      reason: hold === "undeleted" ? "" : blocked,
      danger: true,
    },
  ];
}

export const manageAction = (deployment, kind) =>
  manageActions(deployment).find((action) => action.kind === kind);

export const DELETE_CONSEQUENCE =
  "This stops the agent and deletes its revisions, settings, logs, stored runs and files for good, and the preview deployments, hosted databases, custom domains and access keys that belong to it. Programs that call it get an error. Secrets in the workspace vault stay.";

export const ASK_AN_ADMIN =
  "Only workspace owners and admins can change this deployment. Ask one of them.";
