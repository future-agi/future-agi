import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import LogViewer from "../components/LogViewer";
import {
  deriveDeploymentStatus,
  isClosing,
  lastFailureOf,
} from "../lib/deploymentStatus";
import { relativeTime } from "../lib/format";
import {
  holdFailureOf,
  mayBeGone,
  runsWhileStopped,
} from "../lib/holdState";
import { isHostOnly } from "../lib/reach";
import { useLogStream } from "../lib/useLogStream";

function BuildLog({ id, revision }) {
  const stream = useLogStream(id, { source: "build", revision });
  return (
    <LogViewer
      stream={stream}
      height={260}
      testId="failure-build-log"
      source="build"
      emptyText="This revision has no log lines."
    />
  );
}

BuildLog.propTypes = {
  id: PropTypes.string.isRequired,
  revision: PropTypes.number.isRequired,
};

/** What a held deployment is, in a sentence; the note above says the rest. */
function heldNow(hold, deployment) {
  if (isClosing(deployment))
    return "This deployment is being stopped. It may still answer for a moment.";
  // A stop holds calls at the public address. One without it that keeps
  // running still answers on the machine it runs on.
  if (isHostOnly(deployment) && runsWhileStopped(deployment))
    return "This deployment is stopped.";
  const words = {
    deleting: "is being deleted",
    starting: "is starting again",
    undeleted: "was not fully deleted",
  };
  return `Nothing is serving: this deployment ${words[hold] ?? `is ${hold}`}.`;
}

/**
 * What serves now, and whether calls are answered. The live revision alone
 * does not say: the server keeps it while the deployment is stopped or paused.
 */
function servingNow(status, deployment) {
  const { hold, isLive, servingRevision, replicas, health } = status;
  if (hold) return { text: heldNow(hold, deployment), serves: false };
  if (!isLive) return { text: "Nothing is serving.", serves: false };
  const live = `Revision ${servingRevision} is still the live one`;
  if (replicas.asleep) return { text: `${live}. It is asleep.`, serves: true };
  if (replicas.wake === "waking")
    return { text: `${live}. It is waking.`, serves: true };
  if (
    health.state === "unreachable" ||
    (replicas.known && replicas.ready === 0 && replicas.total > 0)
  )
    return { text: `${live}, but it does not answer.`, serves: false };
  if (health.state === "unhealthy")
    return { text: `${live}, but it is not healthy.`, serves: false };
  return health.state === "healthy"
    ? { text: `Revision ${servingRevision} keeps serving.`, serves: true }
    : { text: `${live}.`, serves: true };
}

/** Whether the note above the tabs (HoldNotice) already gives the reason. */
function isToldAbove(deployment, hold) {
  const kind = holdFailureOf(deployment)?.kind;
  return kind === "start" ? hold === "paused" : kind === "pause" && !hold;
}

/**
 * Why the last deploy (or rollback, or restart) failed or was cancelled, in
 * the server's own words, what serves meanwhile, and that revision's build log
 * on request. Nothing while the last operation is fine.
 */
export default function LastFailure({ deployment, healthProbe = null }) {
  const [logOpen, setLogOpen] = useState(false);
  const logId = useId();
  const failure = lastFailureOf(deployment);
  if (!failure) return null;
  const { outcome, word, revision, reason, at } = failure;
  const cancelled = outcome === "cancelled";
  const status = deriveDeploymentStatus(deployment, healthProbe);
  const { text, serves } = servingNow(status, deployment);
  const severity = serves ? "warning" : "error";
  const servedThen =
    status.hold ||
    status.isWaiting ||
    mayBeGone(deployment) ||
    (status.isLive && !serves);
  const canReadLog = Number.isSafeInteger(revision) && revision >= 1;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Alert
        severity={cancelled ? "info" : severity}
        data-testid="deployment-last-failure"
        action={
          canReadLog ? (
            <Button
              size="small"
              color="inherit"
              onClick={() => setLogOpen((open) => !open)}
              aria-expanded={logOpen}
              aria-controls={logId}
              data-testid="failure-log-toggle"
              sx={{ whiteSpace: "nowrap" }}
            >
              {logOpen ? "Hide build log" : "Show build log"}
            </Button>
          ) : null
        }
      >
        <Typography typography="s1" fontWeight="fontWeightMedium">
          {`The last ${word}${canReadLog ? ` (revision ${revision})` : ""} ${cancelled ? "was cancelled" : "failed"}${at ? ` ${relativeTime(at)}` : ""}.`}{" "}
          {text}
        </Typography>
        {!isToldAbove(deployment, status.hold) && (
          <Typography
            typography="s2"
            sx={{ mt: 0.5, overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}
          >
            {/* The reason was written when it failed. Once the deployment is
                held or does not answer, a "revision 1 keeps serving" in it is
                no longer so. */}
            {servedThen && reason ? "Reason at that time: " : ""}
            {reason || "The server gave no reason."}
          </Typography>
        )}
      </Alert>
      <Box id={logId} hidden={!logOpen}>
        {logOpen && canReadLog && (
          <BuildLog id={deployment.id} revision={revision} />
        )}
      </Box>
    </Box>
  );
}

LastFailure.propTypes = {
  deployment: PropTypes.object.isRequired,
  healthProbe: PropTypes.object,
};
