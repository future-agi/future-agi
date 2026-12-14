import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { rlTrainingKeys } from "./keys";

// A workspace key leaves simulation_environment_id out: the contract takes a UUID or nothing.
export const trainerKeyBody = (envId, { keyName, scope }) => ({
  key_name: keyName,
  type: "rl_trainer",
  ...(scope === "environment" && { simulation_environment_id: envId }),
});

export const createdKeyFromApi = (result = {}) => ({
  keyId: result.key_id,
  keyName: result.key_name,
  apiKey: result.api_key,
  maskedApiKey: result.masked_api_key,
  secretKey: result.secret_key,
  maskedSecretKey: result.masked_secret_key,
  expiresAt: result.expires_at ?? null,
});

// Each call adds a key; older ones stay enabled. mutate({ keyName, scope: "workspace" | "environment" }).
// rl-access sends the key there is (trainer_key), so it is read again after a create.
export const useCreateTrainerKey = (envId, options = {}) => {
  const queryClient = useQueryClient();
  return useMutation({
    ...options,
    meta: { errorHandled: true },
    mutationFn: async (args) =>
      createdKeyFromApi(
        (
          await axios.post(
            endpoints.keys.generateSecretKey,
            trainerKeyBody(envId, args),
          )
        ).data?.result,
      ),
    onSuccess: (...args) => {
      queryClient.invalidateQueries({ queryKey: rlTrainingKeys.access(envId) });
      options.onSuccess?.(...args);
    },
  });
};
