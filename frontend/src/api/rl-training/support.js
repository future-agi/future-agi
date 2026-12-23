import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { rlTrainingKeys } from "./keys";
import { lockRefFromApi, rlTrainingUrl } from "./trainingRuns";

/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiHostedAgentSupportApi>} [way] */
const wayFromApi = (way = {}) => ({
  supported: Boolean(way.supported),
  reasonCode: way.reason_code ?? null,
  reason: way.reason ?? null,
});

// support/ (rl_ui.support). The outside agent's unserved list is known only after a
// first training sandbox; until then unservedKnown is false.
/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiSupportApi>} [data] */
export const supportFromApi = (data = {}) => {
  /** @type {Partial<import("src/generated/api-contracts/api.schemas").RlUiUnservedScenariosApi>} */
  const unserved = data.outside_agent?.unserved_scenarios ?? {};
  return {
    outsideAgent: wayFromApi(data.outside_agent),
    hostedAgent: wayFromApi(data.hosted_agent),
    // Off sends the reason the guide's held-out step shows; absent is unknown, not on.
    heldOut: {
      available: data.held_out?.available ?? null,
      reasonCode: data.held_out?.reason_code ?? null,
      reason: data.held_out?.reason ?? null,
    },
    unservedKnown: Boolean(unserved.known),
    unservedScenarios: (unserved.items ?? []).map((item) => ({
      scenario: item.scenario,
      reason: item.reason ?? null,
    })),
  };
};

/**
 * @template Body, Selected
 * @param {import("@tanstack/react-query").QueryKey} queryKey
 * @param {string | null | undefined} path
 * @param {(body: Body) => Selected} select
 * @param {string | null | undefined} envId
 * @param {boolean} enabled
 */
const useEnvRead = (queryKey, path, select, envId, enabled) =>
  useQuery({
    queryKey,
    queryFn: async ({ signal }) => (await axios.get(path, { signal })).data,
    select,
    enabled: Boolean(envId) && enabled,
    meta: { errorHandled: true },
  });

/**
 * @param {string | null | undefined} envId
 * @param {{ enabled?: boolean }} [options]
 */
export const useRlSupport = (envId, { enabled = true } = {}) =>
  useEnvRead(
    rlTrainingKeys.support(envId),
    envId && rlTrainingUrl("support", envId),
    supportFromApi,
    envId,
    enabled,
  );

// locks/ (rl_ui_runs.list_locks): every lock the environment has had, newest first. Only
// the unlocked ones are earlier locks; each one's runs are runs/?lock=<id>.
/**
 * @param {string | null | undefined} envId
 * @param {{ enabled?: boolean }} [options]
 */
export const useEarlierLocks = (envId, { enabled = true } = {}) =>
  useEnvRead(
    rlTrainingKeys.locks(envId),
    envId && endpoints.rlTraining.locks(envId),
    (
      /** @type {import("src/generated/api-contracts/api.schemas").RlUiLockListApi | undefined} */ data,
    ) =>
      (data?.results ?? [])
        .map(lockRefFromApi)
        .filter((lock) => lock.unlockedAt),
    envId,
    enabled,
  );
