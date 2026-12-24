import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { pushNoticeOf } from "../../lib/githubPush";
import { errorText } from "./SettingsPrimitives";

const TRYING_READ_MS = 5_000;
const SLOW_READ_MS = 60_000;
/** A push is tried for about two hours; a page left open does not ask forever. */
const MAX_READS = 120;

/** When the page asks again, or null when nothing changes by itself. */
function readDelay(notice, now) {
  if (notice.trying) return TRYING_READ_MS;
  if (notice.ended) return null;
  if (notice.due == null) return SLOW_READ_MS;
  return Math.min(
    SLOW_READ_MS,
    Math.max(TRYING_READ_MS, notice.due - now + 2_000),
  );
}

/**
 * The line of a connected repository about the newest pushed commit when it is
 * not live, with the button that starts the next try at once. It follows the
 * push by itself until it is live or was given up.
 */
export default function GithubPushNotice({
  deployment,
  source,
  canManage,
  onSource,
  onLive,
}) {
  const api = useDeploymentsApi();
  const line = useRef(null);
  const latest = useRef({ onSource, onLive });
  latest.current = { onSource, onLive };
  const [reads, setReads] = useState(0);
  const [pressing, setPressing] = useState(false);
  const [error, setError] = useState("");

  const notice = source?.connected
    ? pushNoticeOf(source.unfinishedPush, deployment)
    : null;
  const connected = Boolean(source?.connected);
  const shown = Boolean(notice);
  const wasShown = useRef(shown);
  // What a person or the server changed on the deployment moves its pushes too.
  const deploymentState = [
    deployment.id,
    deployment.status,
    deployment.liveRevision,
    Boolean(deployment.stopped),
    Boolean(deployment.suspended),
  ].join("|");
  const seenState = useRef(deploymentState);

  useEffect(() => {
    if (wasShown.current && !shown) latest.current.onLive?.();
    if (!shown && connected) setError("");
    wasShown.current = shown;
  }, [shown, connected]);

  const waiting =
    notice && reads < MAX_READS ? readDelay(notice, Date.now()) : null;
  useEffect(() => {
    if (!connected || pressing) return undefined;
    const changed = seenState.current !== deploymentState;
    if (!changed && waiting === null) return undefined;
    let ended = false;
    const timer = setTimeout(
      async () => {
        seenState.current = deploymentState;
        let next = null;
        try {
          next = await api.getGithubSource(deployment.id);
        } catch {
          // The line stays as it is; the next read may work again.
        }
        if (ended) return;
        if (next) latest.current.onSource(next);
        setReads((count) => count + 1);
      },
      changed ? 0 : waiting,
    );
    return () => {
      ended = true;
      clearTimeout(timer);
    };
    // A new answer or a new count plans the next read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id, deploymentState, source, reads, pressing]);

  const tryNow = async () => {
    setPressing(true);
    setError("");
    try {
      latest.current.onSource(await api.retryGithubSource(deployment.id));
      setReads(0);
    } catch (err) {
      const now = await api.getGithubSource(deployment.id).catch(() => null);
      if (now) latest.current.onSource(now);
      setError(
        now && !now.connected
          ? "The repository is no longer connected."
          : errorText(err, "The push could not be tried again."),
      );
    } finally {
      setPressing(false);
      // The button goes away while the push is tried; the line keeps the focus.
      line.current?.focus();
    }
  };

  const mayTry =
    canManage && notice?.canTry && typeof api?.retryGithubSource === "function";
  return (
    <>
      {notice ? (
        <Alert
          ref={line}
          tabIndex={-1}
          role="status"
          severity={notice.ended ? "warning" : "info"}
          variant="outlined"
          data-testid="github-push-notice"
          action={
            mayTry ? (
              <Button
                size="small"
                color="inherit"
                disabled={pressing}
                onClick={tryNow}
                data-testid="github-push-try-now"
              >
                Try now
              </Button>
            ) : undefined
          }
        >
          {notice.text}
          {reads >= MAX_READS && !notice.ended
            ? " This line is no longer updated. Reload the page to see how it ended."
            : ""}
        </Alert>
      ) : null}
      {error ? (
        <Alert
          severity="error"
          variant="outlined"
          data-testid="github-push-error"
        >
          {error}
        </Alert>
      ) : null}
    </>
  );
}

GithubPushNotice.propTypes = {
  deployment: PropTypes.object.isRequired,
  source: PropTypes.object,
  canManage: PropTypes.bool.isRequired,
  onSource: PropTypes.func.isRequired,
  onLive: PropTypes.func,
};
