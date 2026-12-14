import { useQuery } from "@tanstack/react-query";
import axiosInstance from "src/utils/axios";

export interface RlAccessLock {
  label?: string;
  train_tasks: number;
  test_tasks: number;
  servable_train_tasks: number;
  unserved_count: number;
  served_to_trainers: boolean;
  env_name: string | null;
  model_env_name: string | null;
  base_url: string;
  reward_version?: string;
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
    `/simulate/api/rl-access/${encodeURIComponent(environmentId)}/`,
  );
  return data;
}

export async function mintRlTrainerKey(params: {
  keyName: string;
  environmentId: string;
}): Promise<MintedRlTrainerKey> {
  const { data } = await axiosInstance.post(
    "/accounts/key/generate_secret_key/",
    {
      key_name: params.keyName,
      type: "rl_trainer",
      simulation_environment_id: params.environmentId,
    },
  );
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
  });
}
