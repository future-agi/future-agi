import { useQuery } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";

const BUSY_POLL_MS = 15_000;
const IDLE_POLL_MS = 60_000;

/**
 * The workspace's active runs, fixes and builder jobs, newest first, plus the
 * builder jobs that wait for an answer. Asked only where the deployment says it
 * can count them. Each item:
 * `{ id, kind: "run"|"fix"|"build", state: "running"|"waiting", name,
 *    environment_id, environment_name, run_test_id, started_at }`.
 */
export function useActiveWork() {
  const { allowed } = useFeatureAllowed(CAPABILITY.SIMULATE_ACTIVE_WORK);
  const query = useQuery({
    queryKey: ["simulate-active-work"],
    queryFn: async ({ signal }) =>
      (
        await axios.get(uncontractedApiPath("/simulate/api/active-work/"), {
          signal,
        })
      ).data,
    enabled: allowed,
    refetchInterval: ({ state }) =>
      state.data?.items?.length ? BUSY_POLL_MS : IDLE_POLL_MS,
    meta: { errorHandled: true },
  });
  return allowed ? query.data?.items ?? [] : [];
}
