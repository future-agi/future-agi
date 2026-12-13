import { useCallback, useMemo, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";
import { newIdempotencyKey } from "src/sections/omega/deployments/api/idempotency";

import { useAgentsAttachApi } from "./AgentsAttachApiContext";
import { findAttachment, withAgent } from "./attachModel";

/**
 * Every key starts with the selected workspace, so another tenant's agents
 * never show from the cache after a switch.
 */
export const agentsAttachKeys = {
  all: ["omega-agents-attach"],
  list: (scope) => ["omega-agents-attach", scope, "list"],
};

function useScope() {
  const { currentWorkspaceId } = useWorkspace();
  return currentWorkspaceId ?? "none";
}

/** The hosted agents list (GET /omega/api/workspace/agents). */
export function useAttachAgents({ enabled = true } = {}) {
  const api = useAgentsAttachApi();
  const scope = useScope();
  return useQuery({
    queryKey: agentsAttachKeys.list(scope),
    queryFn: ({ signal }) => api.list({ signal }),
    enabled,
    staleTime: 15_000,
    retry: false,
  });
}

/** Which agent and environment hold this project, read from the list. */
export function useProjectAttachment(projectId, { enabled = true } = {}) {
  const query = useAttachAgents({ enabled: enabled && Boolean(projectId) });
  return {
    ...query,
    attachment: findAttachment(query.data, projectId),
  };
}

// Whether a finished clear already emptied this move's source: the same
// project leaving the same agent environment. The target does not matter, so
// choosing another agent or environment after a failed add never clears the
// source twice (it may hold something new by then).
function sameMoveSource(cleared, input) {
  if (!cleared || !input?.from) return false;
  return (
    cleared.projectId === input.projectId &&
    cleared.agentId === input.from.agentId &&
    cleared.env === input.from.env
  );
}

/**
 * Writes. Nothing is optimistic: the cache takes each server answer as it
 * arrives, then the list is read again.
 *
 * Each user click starts a fresh Idempotency-Key (reusing the deployments
 * key helper); retry() re-sends that exact key and input.
 */
export function useAgentsAttachWrites() {
  const api = useAgentsAttachApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  const key = useMemo(() => agentsAttachKeys.list(scope), [scope]);

  const take = useCallback(
    (answer) => {
      queryClient.setQueryData(key, (agents) => withAgent(agents, answer));
    },
    [queryClient, key],
  );
  const refresh = useCallback(
    () => queryClient.invalidateQueries({ queryKey: key }),
    [queryClient, key],
  );

  const createAttempt = useRef(null);
  const createMutation = useMutation({
    mutationFn: ({ input, idempotencyKey }) =>
      api.create(input, { idempotencyKey }),
    retry: false,
    onSuccess: take,
  });
  const {
    mutate: mutateCreate,
    mutateAsync: mutateCreateAsync,
    reset: resetCreateMutation,
  } = createMutation;
  const beginCreate = useCallback((input, options) => {
    const attempt = {
      input,
      options,
      idempotencyKey: newIdempotencyKey("agent-create"),
    };
    createAttempt.current = attempt;
    return attempt;
  }, []);
  const startCreate = useCallback(
    (input, options) => {
      const attempt = beginCreate(input, options);
      mutateCreate(
        { input: attempt.input, idempotencyKey: attempt.idempotencyKey },
        options,
      );
    },
    [beginCreate, mutateCreate],
  );
  const startCreateAsync = useCallback(
    (input, options) => {
      const attempt = beginCreate(input, options);
      return mutateCreateAsync(
        { input: attempt.input, idempotencyKey: attempt.idempotencyKey },
        options,
      );
    },
    [beginCreate, mutateCreateAsync],
  );
  const retryCreate = useCallback(() => {
    const attempt = createAttempt.current;
    if (!attempt) return;
    mutateCreate(
      { input: attempt.input, idempotencyKey: attempt.idempotencyKey },
      attempt.options,
    );
  }, [mutateCreate]);
  const resetCreate = useCallback(() => {
    createAttempt.current = null;
    resetCreateMutation();
  }, [resetCreateMutation]);

  // A move clears the old environment first: the server refuses to add a
  // project that another agent's environment still holds. Each PUT carries
  // its own Idempotency-Key; retrying the move re-sends the unfinished step
  // with the same key, and a fresh Save for the same target after clear
  // succeeded skips clear so it never wipes the old slot again.
  const saveAttempt = useRef(null);
  // Survives reset(): the dialog resets the mutation whenever the user picks
  // another agent or environment, but a source cleared by this move stays
  // cleared until a save succeeds.
  const clearedSource = useRef(null);
  const saveMutation = useMutation({
    mutationFn: async (attempt) => {
      const { projectId, agentId, env, from } = attempt.input;
      const needsClear =
        Boolean(from) && !(from.agentId === agentId && from.env === env);
      if (needsClear && !attempt.cleared) {
        let cleared;
        try {
          cleared = await api.clear(from.agentId, from.env, {
            idempotencyKey: attempt.clearKey,
          });
        } catch (error) {
          // Mark which step failed, so the dialog never explains a refused
          // clear with the target environment's deployment.
          if (error && typeof error === "object") error.attachStep = "clear";
          throw error;
        }
        take(cleared);
        attempt.cleared = true;
        clearedSource.current = {
          projectId,
          agentId: from.agentId,
          env: from.env,
        };
      }
      return api.attach(agentId, env, projectId, {
        idempotencyKey: attempt.attachKey,
      });
    },
    retry: false,
    onSuccess: (answer) => {
      saveAttempt.current = null;
      clearedSource.current = null;
      take(answer);
    },
    onSettled: refresh,
  });
  const {
    mutate: mutateSave,
    mutateAsync: mutateSaveAsync,
    reset: resetSaveMutation,
  } = saveMutation;
  const beginSave = useCallback((input, options) => {
    const { agentId, env, from } = input;
    const needsClear =
      Boolean(from) && !(from.agentId === agentId && from.env === env);
    const alreadyCleared = sameMoveSource(clearedSource.current, input);
    const attempt = {
      input,
      options,
      clearKey:
        needsClear && !alreadyCleared
          ? newIdempotencyKey("agent-clear")
          : null,
      attachKey: newIdempotencyKey("agent-attach"),
      cleared: alreadyCleared,
    };
    saveAttempt.current = attempt;
    return attempt;
  }, []);
  const startSave = useCallback(
    (input, options) => {
      const attempt = beginSave(input, options);
      mutateSave(attempt, options);
    },
    [beginSave, mutateSave],
  );
  const startSaveAsync = useCallback(
    (input, options) => {
      const attempt = beginSave(input, options);
      return mutateSaveAsync(attempt, options);
    },
    [beginSave, mutateSaveAsync],
  );
  const retrySave = useCallback(() => {
    const attempt = saveAttempt.current;
    if (!attempt) return;
    mutateSave(attempt, attempt.options);
  }, [mutateSave]);
  const resetSave = useCallback(() => {
    saveAttempt.current = null;
    resetSaveMutation();
  }, [resetSaveMutation]);

  const removeAttempt = useRef(null);
  const removeMutation = useMutation({
    mutationFn: ({ agentId, env, idempotencyKey }) =>
      api.clear(agentId, env, { idempotencyKey }),
    retry: false,
    onSuccess: take,
    onSettled: refresh,
  });
  const {
    mutate: mutateRemove,
    mutateAsync: mutateRemoveAsync,
    reset: resetRemoveMutation,
  } = removeMutation;
  const beginRemove = useCallback((input, options) => {
    const attempt = {
      input,
      options,
      idempotencyKey: newIdempotencyKey("agent-clear"),
    };
    removeAttempt.current = attempt;
    return attempt;
  }, []);
  const startRemove = useCallback(
    (input, options) => {
      const attempt = beginRemove(input, options);
      mutateRemove(
        { ...attempt.input, idempotencyKey: attempt.idempotencyKey },
        options,
      );
    },
    [beginRemove, mutateRemove],
  );
  const startRemoveAsync = useCallback(
    (input, options) => {
      const attempt = beginRemove(input, options);
      return mutateRemoveAsync(
        { ...attempt.input, idempotencyKey: attempt.idempotencyKey },
        options,
      );
    },
    [beginRemove, mutateRemoveAsync],
  );
  const retryRemove = useCallback(() => {
    const attempt = removeAttempt.current;
    if (!attempt) return;
    mutateRemove(
      { ...attempt.input, idempotencyKey: attempt.idempotencyKey },
      attempt.options,
    );
  }, [mutateRemove]);
  const resetRemove = useCallback(() => {
    removeAttempt.current = null;
    resetRemoveMutation();
  }, [resetRemoveMutation]);

  const create = useMemo(
    () => ({
      ...createMutation,
      start: startCreate,
      mutate: startCreate,
      mutateAsync: startCreateAsync,
      retry: retryCreate,
      reset: resetCreate,
    }),
    [createMutation, startCreate, startCreateAsync, retryCreate, resetCreate],
  );
  const save = useMemo(
    () => ({
      ...saveMutation,
      start: startSave,
      mutate: startSave,
      mutateAsync: startSaveAsync,
      retry: retrySave,
      reset: resetSave,
    }),
    [saveMutation, startSave, startSaveAsync, retrySave, resetSave],
  );
  const remove = useMemo(
    () => ({
      ...removeMutation,
      start: startRemove,
      mutate: startRemove,
      mutateAsync: startRemoveAsync,
      retry: retryRemove,
      reset: resetRemove,
    }),
    [removeMutation, startRemove, startRemoveAsync, retryRemove, resetRemove],
  );

  return { create, save, remove, refresh };
}
