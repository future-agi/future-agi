import { useCallback, useRef } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { useBatchSubmissionOwner } from "./useBatchSubmissionOwner";
import {
  BATCH_OUTCOME_UNKNOWN_MESSAGE,
  isBatchOutcomeUnknown,
  isBatchSubmitErrorOutcomeUnknown,
  newBatchIdempotencyKey,
} from "./batchSubmitOutcome";
import {
  batchSubmissionScope,
  batchSubmissionsGeneration,
  clearBatchSubmission,
  loadBatchSubmission,
  markBatchSubmissionUnknown,
  saveBatchSubmission,
} from "./batchSubmissionStore";

// The stored submission of the scope (organization, user, gateway) as the
// hook's current one, or null. A stored submission is resumed as having had an
// unknown outcome.
function loadSubmission(gatewayId, scope) {
  const saved = loadBatchSubmission(scope);
  if (!saved) return null;
  markBatchSubmissionUnknown(scope, saved.key);
  return {
    value: saved.key,
    createdAt: saved.createdAt,
    hadUnknownOutcome: true,
    gatewayId,
    scope,
    requests: saved.requests,
    maxConcurrency: saved.maxConcurrency,
  };
}

// One Idempotency-Key per submission: made when it is first sent and sent again
// on every retry. Resending a key is always harmless, so it is dropped only after
// a success, after a definite error when no earlier attempt of the submission
// had an unknown outcome (that attempt may have been accepted), or on
// resetIdempotencyKey (the dialog discarded the submission, or was closed with
// no unknown outcome). The next submission then gets a new key.
//
// The submission (key, creation time, requests, concurrency) is also kept in
// sessionStorage for the organization, user and gateway, from the moment it is
// sent, so a remount (a tab switch, back/forward, a reload) resumes it with the
// same key; where the storage refuses access, the store's in-memory copy
// resumes it on a remount within the page session (not after a reload). A
// stored submission found on mount is treated as having had an unknown
// outcome: it survives only when an attempt may have been accepted. The
// storage is settled from this hook's own mutation callbacks, which run even
// after the component unmounted, and only for the stored submission with the
// same scope and key: the scope the attempt was sent under, carried in the
// mutation's variables, not the one the page has when the answer comes.
//
// The gateway id is the same in every organization, so a record is kept, and
// found, only under the organization and user it was made for: after an
// organization switch or a sign-in as another account in the same tab,
// another organization's or user's submission is never resumed or resent.
// While the organization or the user is not known, nothing is stored or
// loaded; the key is still kept for the mount.
//
// The current submission belongs to the hook's gateway and owner. When either
// changes, the new scope's stored submission (or none) is loaded in its place.
// A submit that names another gateway never replaces the current submission
// and never overwrites that gateway's stored one: it resends that gateway's
// stored key when there is one (an attempt may have been accepted), and
// otherwise starts a new submission for that gateway, kept in the store.
export function useSubmitBatch(gatewayId) {
  const queryClient = useQueryClient();
  const { organizationId, userId } = useBatchSubmissionOwner();
  const scopeFor = (id) => batchSubmissionScope(organizationId, userId, id);
  const scope = scopeFor(gatewayId);
  // { value, createdAt, hadUnknownOutcome, gatewayId, scope, requests,
  // maxConcurrency } for the current submission, or null.
  const keyRef = useRef(undefined);
  // The gateway, scope and store generation keyRef was loaded for.
  const loadedForRef = useRef(undefined);
  if (
    keyRef.current === undefined ||
    loadedForRef.current?.gatewayId !== gatewayId ||
    loadedForRef.current?.scope !== scope ||
    loadedForRef.current?.generation !== batchSubmissionsGeneration()
  ) {
    loadedForRef.current = {
      gatewayId,
      scope,
      generation: batchSubmissionsGeneration(),
    };
    keyRef.current = loadSubmission(gatewayId, scope);
  }

  // Every stored submission was removed since keyRef was loaded (a sign-out,
  // or an organization switch, which keeps the page's scope until its
  // reload): the current submission is dropped and the scope loaded again, so
  // it is neither shown nor resent nor stored again. Called before every read
  // or send of the current submission; it reads refs only.
  const reloadIfCleared = useCallback(() => {
    const loadedFor = loadedForRef.current;
    const generation = batchSubmissionsGeneration();
    if (loadedFor.generation === generation) return;
    loadedForRef.current = { ...loadedFor, generation };
    keyRef.current = loadSubmission(loadedFor.gatewayId, loadedFor.scope);
  }, []);

  // Ends the current submission: only its own stored record (same scope and
  // key) is removed.
  const resetIdempotencyKey = useCallback(() => {
    reloadIfCleared();
    const current = keyRef.current;
    keyRef.current = null;
    if (current) clearBatchSubmission(current.scope, current.value);
  }, [reloadIfCleared]);

  // The current submission as sent ({ createdAt, requests, maxConcurrency,
  // hadUnknownOutcome }), or null: the dialog restores its form from it and
  // reads the key's age.
  const pendingSubmission = useCallback(() => {
    reloadIfCleared();
    const current = keyRef.current;
    if (!current) return null;
    return {
      createdAt: current.createdAt,
      requests: current.requests,
      maxConcurrency: current.maxConcurrency,
      hadUnknownOutcome: current.hadUnknownOutcome,
    };
  }, [reloadIfCleared]);

  // Whether any attempt of the current submission ended with an unknown
  // outcome: its key must then be kept until a success or an explicit reset.
  const hasUnknownOutcome = useCallback(() => {
    reloadIfCleared();
    return Boolean(keyRef.current?.hadUnknownOutcome);
  }, [reloadIfCleared]);

  // Only the current submission's key is touched: a reset followed by a new
  // submission must keep the new key, and another gateway's (or owner's)
  // submission is settled in the store only. A submission removed by
  // clearAllBatchSubmissions is no longer the current one.
  const isCurrent = (key, id, sentScope) => {
    reloadIfCleared();
    return (
      keyRef.current?.value === key &&
      keyRef.current.gatewayId === id &&
      keyRef.current.scope === sentScope
    );
  };
  const markUnknown = (key, id, sentScope) => {
    if (isCurrent(key, id, sentScope)) keyRef.current.hadUnknownOutcome = true;
  };
  const dropKey = (key, id, sentScope) => {
    if (isCurrent(key, id, sentScope)) keyRef.current = null;
  };

  const mutation = useMutation({
    mutationFn: async ({
      gatewayId: id,
      requests,
      maxConcurrency = 5,
      idempotencyKey,
    }) => {
      const { data } = await axios.post(
        endpoints.gateway.batch.submit(id),
        { requests, max_concurrency: maxConcurrency },
        { headers: { "Idempotency-Key": idempotencyKey } },
      );
      return data.result;
    },
    // This hook reports its own failures; the app-wide handler must not add a
    // raw error toast for a submission whose outcome is unknown.
    meta: { errorHandled: true },
    onSuccess: (
      result,
      { idempotencyKey, gatewayId: id, submissionScope: sentScope },
    ) => {
      queryClient.invalidateQueries({ queryKey: ["agentcc-batch-jobs"] });
      if (isBatchOutcomeUnknown(result)) {
        markUnknown(idempotencyKey, id, sentScope);
        markBatchSubmissionUnknown(sentScope, idempotencyKey);
        enqueueSnackbar(BATCH_OUTCOME_UNKNOWN_MESSAGE, { variant: "info" });
        return;
      }
      dropKey(idempotencyKey, id, sentScope);
      clearBatchSubmission(sentScope, idempotencyKey);
      enqueueSnackbar("Batch job submitted", { variant: "success" });
    },
    onError: (
      err,
      { idempotencyKey, gatewayId: id, submissionScope: sentScope },
    ) => {
      if (isBatchSubmitErrorOutcomeUnknown(err)) {
        markUnknown(idempotencyKey, id, sentScope);
        markBatchSubmissionUnknown(sentScope, idempotencyKey);
        enqueueSnackbar(BATCH_OUTCOME_UNKNOWN_MESSAGE, { variant: "info" });
        return;
      }
      // A definite error on a retry after an unknown outcome does not undo
      // that outcome: the first attempt may have been accepted, so the key is
      // kept and the next submit resends it.
      if (
        !(
          isCurrent(idempotencyKey, id, sentScope) &&
          keyRef.current.hadUnknownOutcome
        )
      ) {
        dropKey(idempotencyKey, id, sentScope);
      }
      clearBatchSubmission(sentScope, idempotencyKey, { keepIfUnknown: true });
      enqueueSnackbar(
        getSafeActionErrorMessage(err, "Failed to submit batch"),
        { variant: "error" },
      );
    },
  });

  // Stored before the request goes out: a reload while it is in flight must
  // still find the key. A key is resent only to the gateway, organization and
  // user it was made for; the scope travels with the attempt so that its
  // answer settles that scope's record only.
  // A submit naming a gateway other than the hook's leaves the current
  // submission as it is: it resends that gateway's stored key, without
  // rewriting its record (an attempt under it may have been accepted), or
  // else starts a new submission for that gateway, kept in the store only.
  // A submission removed by clearAllBatchSubmissions is never resent: the
  // current one is reloaded first (and is then empty).
  const withKey = (variables) => {
    reloadIfCleared();
    const id = variables.gatewayId;
    if (id !== loadedForRef.current.gatewayId) {
      const otherScope = scopeFor(id);
      const stored = loadSubmission(id, otherScope);
      if (stored) {
        return {
          ...variables,
          idempotencyKey: stored.value,
          submissionScope: otherScope,
        };
      }
      const fresh = {
        key: newBatchIdempotencyKey(),
        createdAt: Date.now(),
        hadUnknownOutcome: false,
        requests: variables.requests,
        maxConcurrency: variables.maxConcurrency ?? 5,
      };
      saveBatchSubmission(otherScope, fresh);
      return {
        ...variables,
        idempotencyKey: fresh.key,
        submissionScope: otherScope,
      };
    }
    if (!keyRef.current) {
      keyRef.current = {
        value: newBatchIdempotencyKey(),
        createdAt: Date.now(),
        hadUnknownOutcome: false,
        gatewayId: id,
        scope: loadedForRef.current.scope,
      };
    }
    const current = keyRef.current;
    current.requests = variables.requests;
    current.maxConcurrency = variables.maxConcurrency ?? 5;
    saveBatchSubmission(current.scope, {
      key: current.value,
      createdAt: current.createdAt,
      hadUnknownOutcome: current.hadUnknownOutcome,
      requests: current.requests,
      maxConcurrency: current.maxConcurrency,
    });
    return {
      ...variables,
      idempotencyKey: current.value,
      submissionScope: current.scope,
    };
  };

  return {
    ...mutation,
    mutate: (variables, options) =>
      mutation.mutate(withKey(variables), options),
    mutateAsync: (variables, options) =>
      mutation.mutateAsync(withKey(variables), options),
    resetIdempotencyKey,
    hasUnknownOutcome,
    pendingSubmission,
  };
}

export function useBatchStatus(gatewayId, batchId) {
  return useQuery({
    queryKey: ["agentcc-batch-status", gatewayId, batchId],
    queryFn: async () => {
      const { data } = await axios.get(endpoints.gateway.batch.get(gatewayId), {
        params: { batch_id: batchId },
      });
      return data.result;
    },
    enabled: Boolean(gatewayId) && Boolean(batchId),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      if (status === "completed" || status === "cancelled") return false;
      return 3000;
    },
    staleTime: 2000,
  });
}

export function useCancelBatch() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async ({ gatewayId, batchId }) => {
      const { data } = await axios.post(
        endpoints.gateway.batch.cancel(gatewayId),
        { batch_id: batchId },
      );
      return data.result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["agentcc-batch-status"] });
      enqueueSnackbar("Batch job cancelled", { variant: "info" });
    },
    onError: (err) => {
      enqueueSnackbar(
        err?.response?.data?.message || "Failed to cancel batch",
        { variant: "error" },
      );
    },
  });
}
