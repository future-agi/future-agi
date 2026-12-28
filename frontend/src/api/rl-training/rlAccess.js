import { useQuery } from "@tanstack/react-query";
import {
  getReadyRlAccess,
  getRlAccess,
} from "src/api/simulate-environments/rlAccess";
import { rlTrainingKeys } from "./keys";

/**
 * What one environment shows for RL training: its active lock, the trainer key that
 * reaches it and the attempts on it.
 *
 * @typedef {{ id: string, label?: string | null, lockedAt: string | null,
 *   stale: boolean, changedAt: string | null,
 *   trainTasks: number, testTasks: number,
 *   servedToTrainers: boolean, envName: string | null, modelEnvName?: string | null,
 *   baseUrl: string, rewardVersion?: string | null }} RlLock
 * @typedef {{ kind?: string, runId: string | null, episodeId: string | null,
 *   sessionId: string | null, task: string | null, split?: string,
 *   release: object | null, rewardVersion: string | null, status?: string | null,
 *   ended: string | null, reward: number | null, scored: boolean,
 *   grading: object | null,
 *   cancelReason: string | null, openedAt: string | null,
 *   finishedAt: string | null, endedAt: string | null }} RlSession
 * @typedef {{ maskedApiKey: string, scope: "environment" | "workspace",
 *   createdAt: string | null }} RlTrainerKey
 * @typedef {{ environmentId?: string, locked: boolean, lock: RlLock | null,
 *   rlAvailable: boolean | null, unavailableReason: string | null,
 *   unavailableCode: string | null,
 *   trainerKey: RlTrainerKey | null, sessions: RlSession[] }} RlAccess
 */

/** @param {import("src/generated/api-contracts/api.schemas").RlAccessLockApi | null | undefined} lock */
const lockFromApi = (lock) =>
  lock && {
    id: lock.id,
    label: lock.label,
    lockedAt: lock.locked_at ?? null,
    // lock_drift: the environment has a newer environment or scenario version than the
    // lock froze, since changedAt (null when that date isn't after the lock).
    stale: Boolean(lock.stale),
    changedAt: lock.changed_at ?? null,
    trainTasks: lock.train_tasks ?? 0,
    testTasks: lock.test_tasks ?? 0,
    servedToTrainers: Boolean(lock.served_to_trainers),
    envName: lock.env_name ?? null,
    modelEnvName: lock.model_env_name,
    baseUrl: lock.base_url,
    rewardVersion: lock.reward_version,
  };

/** @param {import("src/generated/api-contracts/api.schemas").RlAccessSessionApi} row */
const sessionFromApi = (row) => ({
  kind: row.kind,
  runId: row.run_id ?? null,
  episodeId: row.episode_id ?? null,
  sessionId: row.session_id ?? null,
  task: row.task ?? null,
  split: row.split,
  release: row.release ?? null,
  rewardVersion: row.reward_version ?? null,
  status: row.status,
  ended: row.ended ?? null,
  reward: row.reward ?? null,
  scored: Boolean(row.scored),
  grading: row.grading ?? null,
  cancelReason: row.cancel_reason ?? null,
  openedAt: row.opened_at ?? null,
  finishedAt: row.finished_at ?? null,
  endedAt: row.ended_at ?? null,
});

// rl_sessions.trainer_key_of: the key a trainer can use here, masked in api_key; null offers to make one.
/** @param {import("src/generated/api-contracts/api.schemas").RlAccessTrainerKeyApi | null | undefined} key */
const trainerKeyFromApi = (key) =>
  key
    ? {
        maskedApiKey: key.api_key,
        scope: key.scope,
        createdAt: key.created_at ?? null,
      }
    : null;

/**
 * @param {Partial<import("src/api/simulate-environments/rlAccess").RlAccessResponse>} [data]
 * @returns {RlAccess}
 */
export const accessFromApi = (data = {}) => ({
  environmentId: data.environment_id,
  locked: Boolean(data.locked),
  lock: lockFromApi(data.lock) ?? null,
  // Whether this environment can train, and why not; null from a backend that doesn't say.
  rlAvailable: data.rl_available ?? null,
  unavailableReason: data.reason ?? null,
  unavailableCode: data.unavailable_reason ?? null,
  trainerKey: trainerKeyFromApi(data.trainer_key),
  sessions: (data.sessions ?? []).map(sessionFromApi),
});

/** @returns {RlAccess} */
export const readyAccessFromApi = (data = {}) => ({
  suiteReleaseId: data.suite_release_id,
  ready: Boolean(data.ready),
  environmentId: "",
  locked: true,
  lock: {
    id: data.suite_release_id ?? null,
    label: data.env_name ?? data.release?.suite?.name ?? "",
    lockedAt: null,
    stale: false,
    changedAt: null,
    trainTasks: data.train_tasks ?? 0,
    testTasks: data.test_tasks ?? 0,
    servedToTrainers: true,
    envName: data.env_name ?? null,
    modelEnvName: data.env_name ?? null,
    baseUrl: data.base_url,
    rewardVersion: data.reward_version ?? "",
  },
  rlAvailable: (data.train_tasks ?? 0) > 0,
  unavailableReason: null,
  unavailableCode: null,
  trainerKey: null,
  sessions: (data.sessions ?? []).map(sessionFromApi),
});

// One reader for the route, shared with the Run from code drawer.
export { getReadyRlAccess, getRlAccess };

/**
 * @param {string | undefined} envId
 * @param {{
 *   enabled?: boolean,
 *   refetchInterval?: import("@tanstack/react-query").UseQueryOptions<import("src/api/simulate-environments/rlAccess").RlAccessResponse>["refetchInterval"],
 * }} [options]
 */
export const useRlAccess = (
  envId,
  { enabled = true, refetchInterval = false } = {},
) =>
  useQuery({
    queryKey: rlTrainingKeys.access(envId),
    queryFn: ({ signal }) => getRlAccess(envId, { signal }),
    select: accessFromApi,
    enabled: Boolean(envId) && enabled,
    refetchInterval,
    meta: { errorHandled: true },
  });

export const useReadyRlAccess = (suiteReleaseId, { enabled = true } = {}) =>
  useQuery({
    queryKey: rlTrainingKeys.readyAccess(suiteReleaseId),
    queryFn: () => getReadyRlAccess(suiteReleaseId),
    select: readyAccessFromApi,
    enabled: Boolean(suiteReleaseId) && enabled,
    retry: false,
    meta: { errorHandled: true },
  });
