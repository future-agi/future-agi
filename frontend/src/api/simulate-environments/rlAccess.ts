import { apiPath, uncontractedApiPath } from "src/api/contracts/api-surface";
import axiosInstance, { endpoints } from "src/utils/axios";

export interface RlAccessLock {
  label?: string | null;
  train_tasks: number;
  test_tasks: number;
  servable_train_tasks: number;
  unserved_count: number;
  served_to_trainers: boolean;
  env_name: string | null;
  model_env_name: string | null;
  base_url: string;
  reward_version?: string | null;
}

export interface RlAccessResponse {
  environment_id: string;
  locked: boolean;
  lock: RlAccessLock | null;
  sessions: unknown[];
  // Sent by newer backends; missing or null means available.
  rl_available?: boolean | null;
  reason?: string | null;
}

export interface MintedRlTrainerKey {
  api_key?: string;
  secret_key?: string;
  key_name?: string;
  type?: string;
}

export interface ReadyRlAccessResponse {
  suite_release_id: string;
  ready: boolean;
  release?: {
    environment?: { name: string; digest: string };
    suite?: { name: string; digest: string };
  };
  train_tasks: number;
  test_tasks: number;
  env_name: string;
  base_url: string;
  reward_version?: string | null;
  sessions: unknown[];
}

export async function getRlAccess(
  environmentId: string,
): Promise<RlAccessResponse> {
  const { data } = await axiosInstance.get<RlAccessResponse>(
    apiPath("/simulate/api/rl-access/{environment_id}/", {
      environment_id: environmentId,
    }),
  );
  return data;
}

export async function getReadyRlAccess(
  suiteReleaseId: string,
): Promise<ReadyRlAccessResponse> {
  const { data } = await axiosInstance.get<ReadyRlAccessResponse>(
    uncontractedApiPath("/simulate/api/rl-access/ready/{suite_release_id}/", {
      suite_release_id: suiteReleaseId,
    }),
  );
  return data;
}

// An environment key trains only this environment; a workspace key trains any.
export type RlTrainerKeyScope = "environment" | "workspace";

// Key names are unique per organization, so each mint gets its own suffix:
// a second mint for the same environment (a lost secret, a teammate) must not
// collide with the first.
export function rlTrainerKeyName(
  envId: string,
  scope: RlTrainerKeyScope = "environment",
): string {
  const stamp = Date.now().toString(36);
  const random = Math.random().toString(36).slice(2, 6);
  const target = scope === "workspace" ? "workspace" : envId.slice(0, 8);
  return `rl-trainer-${target}-${stamp}${random}`;
}

export async function mintRlTrainerKey(params: {
  keyName: string;
  environmentId: string;
  scope?: RlTrainerKeyScope;
}): Promise<MintedRlTrainerKey> {
  const { data } = await axiosInstance.post(endpoints.keys.generateSecretKey, {
    key_name: params.keyName,
    type: "rl_trainer",
    // The contract takes a UUID or nothing, so a workspace key leaves it out.
    ...(params.scope !== "workspace" && {
      simulation_environment_id: params.environmentId,
    }),
  });
  const result = (data && (data.result ?? data)) || {};
  return {
    api_key: result.api_key ?? result.apiKey ?? result.key,
    secret_key: result.secret_key ?? result.secretKey,
    key_name: result.key_name ?? params.keyName,
    type: result.type ?? "rl_trainer",
  };
}
