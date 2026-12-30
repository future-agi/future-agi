import { useEffect, useRef } from "react";

import { isBusy } from "../../lib/format";
import { leavesOpen, startedSwitch } from "../../lib/switchover";

/**
 * A question whose request got no answer stays open, and the server can go on
 * with the change all the same. The deployment, which the page keeps reading,
 * then shows it: `onStarted(operation)` is called once for that.
 *
 * What was sent is remembered apart from the error on screen: a new choice or
 * another reason takes that error away, and the change goes on.
 *
 * `expected` is the revision that was live when the question was drawn. Once
 * another one is, the server refuses the press. Is it the one a roll back asks
 * for, then nothing is left to ask, and `onDone()` is called once.
 *
 * -> `noteSent()`: to be called with each request.
 *    `isOvertaken`: the question speaks of a deployment that is no longer the
 *    one on screen; `isStale`: because another revision is live.
 *    `isOver`: a request was refused because of another change, which has ended.
 *    `isUnanswered`: a request got no answer, in this press or one before.
 */
export function useUnansweredSwitch(
  deployment,
  { action, revision, expected, isPending, error, onStarted, onDone },
) {
  // The change before the last request, and the error that leaves it open.
  const request = useRef(null);
  const told = useRef(false);
  const { operation, liveRevision } = deployment;
  if (request.current && !isPending && leavesOpen(error)) {
    request.current.error = error;
    // Refused because of another change: that is an answer.
    if (error.code !== "deployment_busy") request.current.unanswered = true;
  }

  const seen = isPending
    ? ""
    : startedSwitch(deployment, {
        action,
        revision,
        error: request.current?.error,
        before: request.current?.seq ?? null,
      });
  const isStale = !isPending && seen !== "asked" && liveRevision !== expected;
  const isOver =
    error?.code === "deployment_busy" &&
    Boolean(operation && request.current) &&
    !isBusy(operation.status) &&
    (operation.seq > request.current.seq || request.current.wasBusy);
  const isDone = isStale && Boolean(onDone) && liveRevision === revision;

  useEffect(() => {
    if (told.current || (seen !== "asked" && !isDone)) return;
    told.current = true;
    if (isDone) onDone();
    else onStarted(operation);
  }, [seen, isDone, operation, onStarted, onDone]);

  return {
    noteSent: () => {
      // The one before may still be on its way.
      const { error: open, unanswered } = request.current ?? {};
      if (seen === "" && open && (unanswered || !isOver)) return;
      request.current = {
        seq: operation?.seq ?? 0,
        wasBusy: isBusy(operation?.status),
        error: null,
        unanswered: false,
      };
    },
    isOvertaken: seen === "other" || isStale,
    isStale,
    isOver,
    isUnanswered: Boolean(request.current?.unanswered),
  };
}

export default useUnansweredSwitch;
