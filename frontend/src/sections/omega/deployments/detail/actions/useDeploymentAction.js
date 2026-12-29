import { useCallback, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";

import {
  deploymentKeys,
  newIdempotencyKey,
  useDeploymentMutation,
} from "../../api/queries";

/** Reads again whatever the page shows of a deployment: the detail, the list or both. */
export function useRefreshDeployments() {
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";
  return useCallback(
    () =>
      queryClient.invalidateQueries({ queryKey: deploymentKeys.all(scope) }),
    [queryClient, scope],
  );
}

/**
 * One deployment verb (pause, start, resume, restart, redeploy). start() is a new
 * click with a new Idempotency-Key; retry() re-sends the same key and input. A
 * double click is one request.
 * Nothing is optimistic and nothing is retried automatically.
 */
export function useDeploymentAction(deployment, kind, { onSuccess } = {}) {
  const refresh = useRefreshDeployments();
  const key = useRef(null);
  const lastInput = useRef(undefined);
  const sending = useRef(false);
  const id = deployment.id;

  const mutation = useDeploymentMutation(
    (api, input) => api[kind](id, input, { idempotencyKey: key.current }),
    {
      retry: false,
      // useDeploymentMutation has read the page's data again by then.
      onSuccess,
      onSettled: () => {
        sending.current = false;
      },
    },
  );

  const send = () => {
    sending.current = true;
    mutation.mutate(lastInput.current);
  };

  const start = (input = {}) => {
    if (sending.current) return;
    key.current = newIdempotencyKey(kind);
    lastInput.current = input;
    send();
  };

  const retry = () => {
    if (!key.current || sending.current) return;
    send();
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
