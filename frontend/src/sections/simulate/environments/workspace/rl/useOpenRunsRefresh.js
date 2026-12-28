import { useEffect, useRef } from "react";
import { focusManager, useQueryClient } from "@tanstack/react-query";
import { IDLE_MS, LIVE_MS } from "./rlPolling";

const hasRunningTest = (run) =>
  [run.heldOut].flat().some((test) => test?.state === "running");

const openRunsPollMs = (runs, runsCanStart) => {
  if (runs.some((run) => run.state === "running" || hasRunningTest(run)))
    return LIVE_MS;
  const canResume = runs.some((run) => run.state !== "cancelled");
  return runsCanStart && canResume ? IDLE_MS : false;
};

export default function useOpenRunsRefresh(queryKeys, runs, { runsCanStart }) {
  const queryClient = useQueryClient();
  const shownKeys = useRef(queryKeys);
  useEffect(() => {
    shownKeys.current = queryKeys;
  });
  const pollMs = openRunsPollMs(runs, runsCanStart);
  useEffect(() => {
    if (!pollMs) return undefined;
    const refreshTogether = () => {
      if (!focusManager.isFocused()) return;
      shownKeys.current.forEach((queryKey) =>
        queryClient.invalidateQueries({ queryKey }, { cancelRefetch: false }),
      );
    };
    const timer = setInterval(refreshTogether, pollMs);
    return () => clearInterval(timer);
  }, [pollMs, queryClient]);
}
