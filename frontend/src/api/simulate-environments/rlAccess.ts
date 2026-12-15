import { useQuery } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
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
}

export interface MintedRlTrainerKey {
  api_key?: string;
  secret_key?: string;
  key_name?: string;
  type?: string;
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

export function useRlAccess(
  environmentId: string,
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: ["simulate", "rl-access", environmentId],
    queryFn: () => getRlAccess(environmentId),
    enabled: Boolean(environmentId) && (options?.enabled ?? true),
    retry: false,
    meta: { errorHandled: true },
  });
}
