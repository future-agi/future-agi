import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  mintRlTrainerKey,
  rlTrainerKeyName,
} from "src/api/simulate-environments/rlAccess";
import { rlTrainingKeys } from "./keys";

/**
 * Each call adds a key; older ones stay enabled. rl-access sends the key there is
 * (trainer_key), so it is read again after a create.
 *
 * @param {string} envId
 * @param {Omit<
 *   import("@tanstack/react-query").UseMutationOptions<
 *     { apiKey?: string, secretKey?: string },
 *     Error,
 *     { scope?: "workspace" | "environment" }
 *   >,
 *   "mutationFn" | "meta"
 * >} [options]
 */
export const useCreateTrainerKey = (envId, options = {}) => {
  const queryClient = useQueryClient();
  return useMutation({
    ...options,
    meta: { errorHandled: true },
    mutationFn: async (
      /** @type {{ scope?: "workspace" | "environment" }} */ { scope },
    ) => {
      const key = await mintRlTrainerKey({
        keyName: rlTrainerKeyName(envId, scope),
        environmentId: envId,
        scope,
      });
      return { apiKey: key.api_key, secretKey: key.secret_key };
    },
    onSuccess: (...args) => {
      if (envId) {
        queryClient.invalidateQueries({
          queryKey: rlTrainingKeys.access(envId),
        });
      }
      options.onSuccess?.(...args);
    },
  });
};
