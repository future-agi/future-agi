import { useEffect, useMemo, useState } from "react";
import { rlRunsOf } from "../../_mock/rlRuns";

const TICK_MS = 30000;

/* The training runs of an environment, as of now. Runs start a few minutes
   after the first key and the live one finishes after two hours, so the clock
   ticks and the list follows it. `tickMs` is shorter while a page waits
   for the first run. */
export default function useRlRuns(env, envState, tickMs = TICK_MS) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), tickMs);
    return () => clearInterval(t);
  }, [tickMs]);
  return useMemo(
    () => rlRunsOf(env, envState, now),
    // The runs read these parts of the state and nothing else.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      env?.id,
      envState?.lockedRelease,
      envState?.rlKeys,
      envState?.rlCancelledAt,
      envState?.rlStartedRuns,
      envState?.rlStoppedRuns,
      envState?.rlHiddenRuns,
      envState?.scenarios,
      now,
    ],
  );
}
