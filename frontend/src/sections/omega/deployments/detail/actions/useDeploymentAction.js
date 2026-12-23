import { useCallback, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";

import {
  deploymentKeys,
  newIdempotencyKey,
  useDeploymentMutation,
} from "../../api/queries";

/**
 * One deployment verb (pause, start, resume, restart, redeploy). start() is a new
 * click with a new Idempotency-Key; retry() re-sends the same key and input.
 * Nothing is optimistic and nothing is retried automatically.
 */
export function useDeploymentAction(deployment, kind, { onSuccess } = {}) {
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";
  const key = useRef(null);
  const lastInput = useRef(undefined);
  const id = deployment.id;

  const refresh = useCallback(
    () =>
      queryClient.refetchQueries({ queryKey: deploymentKeys.one(scope, id) }),
    [queryClient, scope, id],
  );

  const mutation = useDeploymentMutation(
    (api, input) => api[kind](id, input, { idempotencyKey: key.current }),
    {
      retry: false,
      onSuccess: async (data) => {
        await refresh();
        await onSuccess?.(data);
      },
    },
  );

  const start = (input = {}) => {
    key.current = newIdempotencyKey(kind);
    lastInput.current = input;
    mutation.mutate(input);
  };

  const retry = () => {
    if (!key.current) return;
    mutation.mutate(lastInput.current);
  };

  return {
    start,
    retry,
    refresh,
    isPending: mutation.isPending,
    error: mutation.error,
    reset: mutation.reset,
  };
}

export default useDeploymentAction;
