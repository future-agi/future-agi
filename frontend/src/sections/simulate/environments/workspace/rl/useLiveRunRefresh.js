import { useEffect } from "react";
import { focusManager, useQueryClient } from "@tanstack/react-query";
import { rlTrainingKeys } from "src/api/rl-training/keys";
import { LIVE_POLL_MS } from "./rlPolling";

const isLive = (run) =>
  run?.state === "running" ||
  Boolean(run?.heldOut.some((test) => test.state === "running"));

export default function useLiveRunRefresh(envId, runId, run) {
  const queryClient = useQueryClient();
  const live = isLive(run);
  useEffect(() => {
    if (!live) return undefined;
    const refreshHeaderAndTabs = () => {
      if (!focusManager.isFocused()) return;
      queryClient.invalidateQueries({
        queryKey: rlTrainingKeys.run(envId, runId),
      });
    };
    const timer = setInterval(refreshHeaderAndTabs, LIVE_POLL_MS);
    return () => clearInterval(timer);
  }, [envId, live, queryClient, runId]);
}
