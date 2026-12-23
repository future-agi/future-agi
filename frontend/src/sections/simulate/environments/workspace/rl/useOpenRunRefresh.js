import { useEffect } from "react";
import { focusManager, useQueryClient } from "@tanstack/react-query";
import { rlTrainingKeys } from "src/api/rl-training/keys";
import { openRunPollMs } from "./rlPolling";

export default function useOpenRunRefresh(envId, runId, run) {
  const queryClient = useQueryClient();
  const pollMs = openRunPollMs(run);
  useEffect(() => {
    if (!pollMs) return undefined;
    const refreshHeaderAndTabs = () => {
      if (!focusManager.isFocused()) return;
      queryClient.invalidateQueries(
        { queryKey: rlTrainingKeys.run(envId, runId) },
        { cancelRefetch: false },
      );
    };
    const timer = setInterval(refreshHeaderAndTabs, pollMs);
    return () => clearInterval(timer);
  }, [envId, pollMs, queryClient, runId]);
}
