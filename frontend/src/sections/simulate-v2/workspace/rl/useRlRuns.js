import { useEffect, useMemo, useState } from "react";
import { rlRunsOf } from "../../_mock/rlRuns";

const TICK_MS = 30000;

/* The training runs of an environment, as of now. Runs start a few minutes
   after the first key and the live one finishes after two hours, so the clock
   ticks and the list follows it. */
export default function useRlRuns(env, envState) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(t);
  }, []);
  return useMemo(
    () => rlRunsOf(env, envState, now),
    // The runs read these parts of the state and nothing else.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      env?.id,
      envState?.lockedRelease,
      envState?.rlKeys,
      envState?.rlCancelledAt,
      envState?.scenarios,
      now,
    ],
  );
}
