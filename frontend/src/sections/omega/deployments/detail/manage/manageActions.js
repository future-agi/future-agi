import { isBusy } from "../../lib/format";
import { holdOf } from "../../lib/holdState";

const RUN = {
  pause: { kind: "pause", label: "Pause", icon: "pause" },
  start: { kind: "start", label: "Start again", icon: "play" },
  resume: { kind: "resume", label: "Resume", icon: "play" },
};

const NOT_RUNNING = "Nothing is running yet.";
const WAIT = "Wait for the current change to finish.";

/**
 * What an owner or admin can do with a deployment as it is now, in the order
 * the menu and the Settings tab show it. `reason` says why an action cannot be
 * used at the moment, in words; EE refuses it then, and checks again.
 */
export function manageActions(deployment) {
  const hold = holdOf(deployment)?.kind ?? null;
  const live = Number.isSafeInteger(deployment?.liveRevision);
  let blocked = "";
  if (hold === "deleting") blocked = "This deployment is being deleted.";
  else if (isBusy(deployment?.status)) blocked = WAIT;

  let off = "";
  if (hold === "stopped") off = "Resume it first.";
  else if (hold) off = "Start it again first.";

  let run = { ...RUN.pause, reason: blocked || (live ? "" : NOT_RUNNING) };
  if (hold === "stopped") run = { ...RUN.resume, reason: blocked };
  else if (hold && hold !== "deleting") run = { ...RUN.start, reason: blocked };

  return [
    run,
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
      reason: blocked,
      danger: true,
    },
  ];
}

export const manageAction = (deployment, kind) =>
  manageActions(deployment).find((action) => action.kind === kind);

export const DELETE_CONSEQUENCE =
  "This stops the agent and deletes its revisions, settings, stored runs and files for good. Programs that call it get an error. Secrets in the workspace vault stay.";

export const ASK_AN_ADMIN =
  "Only workspace owners and admins can change this deployment. Ask one of them.";
