import { useQuery } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";

const BUSY_POLL_MS = 15_000;
const IDLE_POLL_MS = 60_000;

const NONE = [];

/**
 * The workspace's runs, fixes and builder jobs that are active, that wait for
 * an answer, or that ended lately, newest first. Asked only where the
 * deployment says it can. Each item:
 * `{ id, kind: "run"|"fix"|"build",
 *    state: "running"|"waiting"|"finished"|"failed", name,
 *    environment_id, environment_name, run_test_id, started_at, finished_at,
 *    done, total, pass_rate }`. "failed" is work that broke before its end, not
 * a run with failed scenarios. `done`, `total` and `pass_rate` are for runs;
 * `total` null shows when the work started instead.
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
      state.data?.items?.some((one) => one.state === "running")
        ? BUSY_POLL_MS
        : IDLE_POLL_MS,
    meta: { errorHandled: true },
  });
  return {
    allowed,
    ready: allowed && query.isSuccess,
    items: allowed ? query.data?.items ?? NONE : NONE,
  };
}
