import { useEffect, useRef } from "react";

import { startedSwitch } from "../../lib/switchover";

/**
 * A question whose request got no answer stays open, and the server can go on
 * with the change all the same. The deployment, which the page keeps reading,
 * then shows it: `onStarted(operation)` is called once for that.
 *
 * -> { noteSent, isOvertaken }: call `noteSent()` with each request.
 * `isOvertaken`: another change began instead, so the question speaks of a
 * deployment that is no longer the one on screen.
 */
export function useUnansweredSwitch(
  deployment,
  { action, revision, error, onStarted },
) {
  const before = useRef(null);
  const told = useRef(false);
  const seen = startedSwitch(deployment, {
    action,
    revision,
    error,
    before: before.current,
  });
  const { operation } = deployment;
  useEffect(() => {
    if (seen !== "asked" || told.current) return;
    told.current = true;
    onStarted(operation);
  }, [seen, operation, onStarted]);
  return {
    noteSent: () => {
      before.current = operation?.seq ?? 0;
    },
    isOvertaken: seen === "other",
  };
}

export default useUnansweredSwitch;
