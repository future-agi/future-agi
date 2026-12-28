import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Button from "@mui/material/Button";

import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import { isBusy, relativeTime } from "../../lib/format";
import {
  deleteFailureOf,
  hasRunSince,
  holdFailureOf,
  holdOf,
  isStartingAgain,
  restsAtZero,
  runsWhileStopped,
  startWaitOf,
  startWaitWords,
} from "../../lib/holdState";
import { isHostOnly } from "../../lib/reach";
import { manageAction } from "./manageActions";
import ManageDialog from "./ManageDialog";

const ASK = {
  start: "start it again",
  resume: "resume it",
  pause: "pause it",
};

const sentences = (...parts) => parts.filter(Boolean).join(" ");

const RESTART_SHOWS = "A restart shows whether it can still run.";

/** What the agent does after a delete that failed, and what may be missing. */
function leftOf(hold, deployment) {
  if (hold?.kind === "undeleted")
    return sentences(
      "It answers no calls, and part of it may be gone already.",
      Number.isSafeInteger(deployment.liveRevision) && RESTART_SHOWS,
    );
  if (hold?.kind === "paused" && !hasRunSince(deployment))
    return "Part of it may be gone already, so it may not start again.";
  const isResting =
    !hold && restsAtZero(deployment) && !isBusy(deployment.status);
  if ((isResting || hold?.kind === "paused") && hasRunSince(deployment))
    return "It has run since then, but part of what belongs to it may be gone already.";
  if (isResting)
    return `It is asleep, and part of it may be gone already, so the next call may not start it. ${RESTART_SHOWS}`;
  return !hold && deployment.health?.status === "ok"
    ? "The agent still runs, but part of what belongs to it may be gone already."
    : "Part of it may be gone already.";
}

function wordsOf(hold, deployment) {
  const { name } = deployment;
  // After a delete that failed nobody knows that.
  const kept = deleteFailureOf(deployment)
    ? ""
    : "Its settings, revisions and stored runs are kept.";
  const failed = holdFailureOf(deployment);
  const waits = startWaitWords(deployment);
  if (waits) {
    // Whoever asked for a pause must know that the server will start it.
    const unpaused = failed?.kind === "pause";
    return {
      title: `${name} is ${isStartingAgain(deployment) ? "starting again" : "down"}`,
      // The server's own words say what it does about it.
      text: sentences(
        waits,
        unpaused && "The last pause failed.",
        unpaused && failed.reason && `Reason at that time: ${failed.reason}`,
      ),
      action: unpaused ? "pause" : undefined,
      severity: "warning",
    };
  }
  if (!hold) {
    if (failed?.kind !== "pause") return null;
    return {
      title: `${name} could not be paused`,
      text: failed.reason || "The server gave no reason.",
      action: "pause",
      severity: "warning",
    };
  }
  const since = hold.since ? ` ${relativeTime(hold.since)}` : "";
  switch (hold.kind) {
    case "paused":
      if (failed?.kind === "start") {
        return {
          title: `${name} could not be started again`,
          text: sentences(
            failed.reason,
            `It is still paused and answers no calls.`,
            kept,
          ),
          action: "start",
          severity: "error",
        };
      }
      return {
        title: `${name} is paused`,
        text: sentences(`It was shut down${since} and answers no calls.`, kept),
        action: "start",
      };
    case "pausing":
      return {
        title: `${name} is being paused`,
        text: sentences("It stops answering calls in a moment.", kept),
      };
    case "starting":
      return {
        title: `${name} is starting again`,
        text: "It answers calls as soon as it is ready, usually in under a minute.",
      };
    case "stopped":
      if (deployment.stopped?.closing === true)
        return {
          title: `${name} is being stopped`,
          text: sentences(
            "It was stopped through the API and may still answer for a moment.",
            kept,
          ),
          reason: hold.reason,
          action: "resume",
        };
      return {
        title: `${name} is stopped`,
        // A stop holds calls at the public address. An agent without one that
        // keeps running still answers at its own address.
        text:
          isHostOnly(deployment) && runsWhileStopped(deployment)
            ? `It was stopped${since} through the API: its schedules do not run and it cannot be changed. Programs on the machine it runs on can still call it. To shut it down, pause it.`
            : sentences(
                `It was stopped${since} through the API: it answers no calls and its schedules do not run.`,
                kept,
              ),
        reason: hold.reason,
        action: "resume",
      };
    case "deleting":
      return {
        title: `${name} is being deleted`,
        text: "It leaves the list once everything is removed.",
      };
    default:
      return null;
  }
}

/**
 * On every tab of a deployment that answers no calls although its last change
 * succeeded: what happened, what is kept, and the button that undoes it. Also
 * one that is down and that the server starts again, and a delete that did not
 * finish, which leaves the deployment in the list.
 */
export default function HoldNotice({ deployment, onDeleted }) {
  const canManage = useCanManageDeployments();
  const [kind, setKind] = useState(null);
  const hold = holdOf(deployment);
  const failure = deleteFailureOf(deployment);
  const words = deployment ? wordsOf(hold, deployment) : null;

  const button = (name) => {
    const action = manageAction(deployment, name);
    if (!canManage || !action) return null;
    return (
      <Button
        size="small"
        color="inherit"
        disabled={Boolean(action.reason)}
        onClick={() => setKind(name)}
        data-testid={`notice-${name}`}
      >
        {name === "delete" ? "Delete again" : action.label}
      </Button>
    );
  };

  if (!words && !failure) return null;
  return (
    <>
      {words && (
        <Alert
          severity={words.severity || "info"}
          variant="outlined"
          sx={{ mb: 2 }}
          action={words.action ? button(words.action) : null}
          data-testid="hold-notice"
          data-hold={hold?.kind}
          data-waiting={startWaitOf(deployment) ? "true" : undefined}
        >
          <AlertTitle>{words.title}</AlertTitle>
          {words.text}
          {words.reason && ` Reason: ${words.reason}`}
          {words.action &&
            !canManage &&
            ` Ask an owner or admin of the organization to ${ASK[words.action]}.`}
        </Alert>
      )}
      {failure && (
        <Alert
          severity="error"
          variant="outlined"
          sx={{ mb: 2 }}
          action={button("delete")}
          data-testid="delete-failed-notice"
        >
          <AlertTitle>{deployment.name} was not fully deleted</AlertTitle>
          {sentences(failure, leftOf(hold, deployment))}
          {!canManage &&
            ` Ask an owner or admin of the organization to delete it again.`}
        </Alert>
      )}
      <ManageDialog
        kind={kind}
        deployment={deployment}
        onClose={() => setKind(null)}
        onDeleted={onDeleted}
      />
    </>
  );
}

HoldNotice.propTypes = {
  deployment: PropTypes.object.isRequired,
  onDeleted: PropTypes.func,
};
