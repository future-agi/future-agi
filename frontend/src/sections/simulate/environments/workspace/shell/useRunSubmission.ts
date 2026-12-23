import { useEffect, useRef, useSyncExternalStore } from "react";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import { refreshAfterRunStart } from "src/api/simulate-environments/runs";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { getRunByIdempotencyKey } from "src/api/simulate-environments/harnessEnvironments";
import { environmentVersionsKey } from "src/api/simulate-environments/versions";
import { refreshReadiness } from "src/api/simulate-environments/readiness";
import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import type { HarnessRunSubmitResponseApi } from "src/generated/api-contracts/api.schemas";

import {
  inlineRunError,
  isRunNotCreatedError,
  isRunSubmitUnconfirmed,
} from "../run/runErrors";
import { RUN_SUBMIT_OUTCOME } from "../run/liveRunPlan.constants";
import {
  captureUnconfirmedSubmissionScope,
  isSameUnconfirmedSubmissionScope,
  subscribeUnconfirmedSubmissionStore,
} from "../run/unconfirmedSubmissionStore";
import resolveScenarioSelection from "../scenarios/resolveScenarioSelection";
import {
  clearSubmissionInFlight,
  clearUnconfirmedSubmission,
  isSubmissionInFlight,
  markSubmissionInFlight,
  readUnconfirmedSubmission,
  runHarnessEnvironment,
  writeUnconfirmedSubmission,
} from "./runSubmissionApi";
import type {
  RunRequest,
  SubmissionScope,
  UnconfirmedSubmission,
} from "./runSubmissionApi";

interface DispatchedRun extends RunRequest {
  targetEnvId: string;
  targetScope: SubmissionScope;
  unscorableKeys: Set<string>;
  liveViewAtDispatch: boolean;
}

interface SubmittedRun {
  run: HarnessRunSubmitResponseApi;
  idempotencyKey: string | null;
  unconfirmedRecord: UnconfirmedSubmission | null;
}

interface FindRunRequest {
  idempotencyKey: string;
  targetEnvId: string;
  targetScope: SubmissionScope;
}

interface FoundRun {
  found: { run_test_id: string; test_execution_id: string };
  cleared: boolean;
}

interface RunRequestError {
  statusCode?: number;
  error?: string;
}

interface RunSubmissionOptions {
  submissionEnvId: string;
  unscorable: Set<string>;
  liveViewEnabled: boolean;
  onOpenRun: () => void;
  onCreditError: (error: unknown) => void;
}

/**
 * Sends a run and looks up one the server didn't confirm. An answer that lands
 * after the page moved to another environment or unmounted updates the shared
 * caches and the submission store, but never navigates.
 */
export default function useRunSubmission({
  submissionEnvId,
  unscorable,
  liveViewEnabled,
  onOpenRun,
  onCreditError,
}: RunSubmissionOptions) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const pendingSubmission = useRef<{
    envId: string;
    selection: string;
    key: string;
  } | null>(null);
  const currentSubmissionScope = captureUnconfirmedSubmissionScope();
  const isMountedRef = useRef(true);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);
  const currentSubmissionTargetRef = useRef({
    envId: submissionEnvId,
    scope: currentSubmissionScope,
  });
  currentSubmissionTargetRef.current = {
    envId: submissionEnvId,
    scope: currentSubmissionScope,
  };
  const isCurrentSubmissionTarget = (
    targetEnvId: string,
    targetScope: SubmissionScope,
  ) =>
    isMountedRef.current &&
    currentSubmissionTargetRef.current.envId === targetEnvId &&
    isSameUnconfirmedSubmissionScope(
      currentSubmissionTargetRef.current.scope,
      targetScope,
    );
  const unconfirmedSubmission = useSyncExternalStore(
    subscribeUnconfirmedSubmissionStore,
    () => readUnconfirmedSubmission(submissionEnvId, currentSubmissionScope),
  );
  const submissionInFlight = useSyncExternalStore(
    subscribeUnconfirmedSubmissionStore,
    () => isSubmissionInFlight(submissionEnvId, currentSubmissionScope),
  );
  const submitUnconfirmed = liveViewEnabled && Boolean(unconfirmedSubmission);

  const runMutation = useMutation<SubmittedRun, RunRequestError, DispatchedRun>(
    {
      meta: { errorHandled: true },
      mutationFn: async ({
        ids,
        trials,
        picks,
        seed,
        split,
        exclude,
        maxCredits,
        rerun,
        targetEnvId: dispatchEnvId,
        targetScope,
        unscorableKeys: dispatchUnscorable,
        liveViewAtDispatch,
      }) => {
        const dispatchToken = Symbol("run-submission");
        markSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
        try {
          // Run-all names no scenarios (or only the left-out ones), so a suite past 1,000 can start; a composition
          // with unscorable cases names the rest instead. Run-all of a split sends no
          // keys: the server runs the split's.
          const leftOut = new Set(exclude || []);
          const scenarioIds: string[] | undefined =
            ids === undefined && !split && !rerun && dispatchUnscorable.size
              ? (
                  await resolveScenarioSelection(dispatchEnvId, {
                    search: undefined,
                    mode: "all",
                    pick: runnableScenarioKey,
                  })
                ).filter(
                  (key) =>
                    key && !dispatchUnscorable.has(key) && !leftOut.has(key),
                )
              : ids;
          const excludeIds =
            scenarioIds === undefined && !split && leftOut.size
              ? [...leftOut]
              : undefined;
          const selection = JSON.stringify([
            dispatchEnvId,
            scenarioIds ?? null,
            trials || 1,
            picks?.agent ?? null,
            picks?.environment ?? null,
            picks?.suite ?? null,
            seed ?? null,
            split ?? null,
            excludeIds ?? null,
            maxCredits ?? null,
            rerun ?? null,
          ]);
          if (pendingSubmission.current?.selection !== selection) {
            pendingSubmission.current = {
              envId: dispatchEnvId,
              selection,
              key: harnessIdempotencyKey(),
            };
          }
          const idempotencyKey = pendingSubmission.current.key;
          const run = await runHarnessEnvironment(
            dispatchEnvId,
            scenarioIds,
            trials || 1,
            idempotencyKey,
            picks,
            seed,
            split,
            excludeIds,
            maxCredits,
            rerun,
          );
          if (liveViewAtDispatch && isRunSubmitUnconfirmed(run)) {
            const resolvedKey = run.idempotency_key || idempotencyKey || null;
            const record = {
              code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
              idempotencyKey: resolvedKey,
            };
            writeUnconfirmedSubmission(dispatchEnvId, record, targetScope);
            clearSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
            return {
              run,
              idempotencyKey: resolvedKey,
              unconfirmedRecord: record,
            };
          }
          clearUnconfirmedSubmission(dispatchEnvId, targetScope, {
            expectedKey: idempotencyKey,
          });
          clearSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
          return { run, idempotencyKey, unconfirmedRecord: null };
        } catch (err) {
          clearSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
          throw err;
        }
      },
      onSuccess: (
        { run, idempotencyKey, unconfirmedRecord },
        { targetEnvId: dispatchEnvId, targetScope },
      ) => {
        const stillCurrent = isCurrentSubmissionTarget(
          dispatchEnvId,
          targetScope,
        );
        if (unconfirmedRecord) {
          if (stillCurrent) {
            findSubmittedRunMutation.reset();
          }
          return;
        }
        if (pendingSubmission.current?.key === idempotencyKey) {
          pendingSubmission.current = null;
        }
        refreshAfterRunStart(queryClient, dispatchEnvId, run.run_test_id);
        if (stillCurrent) {
          onOpenRun();
          navigate(
            paths.dashboard.simulate.environments.execution(
              dispatchEnvId,
              run.run_test_id,
              run.test_execution_id,
            ),
            run.job_id ? { state: { harnessJobId: run.job_id } } : undefined,
          );
        }
      },
      onError: (
        error,
        { picks, targetEnvId: dispatchEnvId, targetScope, liveViewAtDispatch },
      ) => {
        const statusCode = error?.statusCode ?? 0;
        if (
          statusCode >= 400 &&
          statusCode < 500 &&
          pendingSubmission.current?.envId === dispatchEnvId
        ) {
          pendingSubmission.current = null;
        }
        // The defaults moved since the dialog read them; show the current ones.
        if (error?.error === "idempotency_key_reused") {
          queryClient.invalidateQueries({
            queryKey: environmentVersionsKey(dispatchEnvId),
          });
        }
        // A check of the pair just started or failed: refresh Ready to run.
        if (
          error?.error === "pair_validating" ||
          error?.error === "pair_failed"
        ) {
          refreshReadiness(queryClient, dispatchEnvId);
        }
        if (!isCurrentSubmissionTarget(dispatchEnvId, targetScope)) {
          return;
        }
        // Inline refusal in the run plan dialog — no duplicate toast.
        if (
          picks !== undefined &&
          (inlineRunError(error) ||
            (liveViewAtDispatch && isRunNotCreatedError(error)))
        ) {
          return;
        }
        onCreditError(error);
        enqueueSnackbar(errorMessage(error), { variant: "error" });
      },
    },
  );
  const findSubmittedRunMutation = useMutation<
    FoundRun,
    RunRequestError,
    FindRunRequest
  >({
    meta: { errorHandled: true },
    mutationFn: async ({ idempotencyKey, targetEnvId, targetScope }) => {
      const found = await getRunByIdempotencyKey(targetEnvId, idempotencyKey);
      const cleared = clearUnconfirmedSubmission(targetEnvId, targetScope, {
        expectedKey: idempotencyKey,
      });
      return { found, cleared };
    },
    onSuccess: (
      { found, cleared },
      { idempotencyKey, targetEnvId, targetScope },
    ) => {
      if (pendingSubmission.current?.key === idempotencyKey) {
        pendingSubmission.current = null;
      }
      refreshAfterRunStart(queryClient, targetEnvId, found.run_test_id);
      if (cleared && isCurrentSubmissionTarget(targetEnvId, targetScope)) {
        onOpenRun();
        navigate(
          paths.dashboard.simulate.environments.execution(
            targetEnvId,
            found.run_test_id,
            found.test_execution_id,
          ),
        );
      }
    },
  });
  const dispatchRun = (params: RunRequest) =>
    runMutation.mutate({
      ...params,
      targetEnvId: submissionEnvId,
      targetScope: captureUnconfirmedSubmissionScope(),
      unscorableKeys: new Set(unscorable),
      liveViewAtDispatch: liveViewEnabled,
    });
  const dispatchFindSubmittedRun = (idempotencyKey: string) =>
    findSubmittedRunMutation.mutate({
      idempotencyKey,
      targetEnvId: submissionEnvId,
      targetScope: captureUnconfirmedSubmissionScope(),
    });
  const runMatchesCurrent =
    runMutation.variables !== undefined &&
    isCurrentSubmissionTarget(
      runMutation.variables.targetEnvId,
      runMutation.variables.targetScope,
    );
  const findMatchesCurrent =
    findSubmittedRunMutation.variables !== undefined &&
    isCurrentSubmissionTarget(
      findSubmittedRunMutation.variables.targetEnvId,
      findSubmittedRunMutation.variables.targetScope,
    );

  return {
    unconfirmedSubmission,
    submitUnconfirmed,
    dispatchRun,
    dispatchFindSubmittedRun,
    resetSubmission: () => {
      runMutation.reset();
      findSubmittedRunMutation.reset();
    },
    // Any run this page sent, even for an environment it has since left.
    runPending: runMutation.isPending,
    runPendingForCurrent:
      (runMutation.isPending && runMatchesCurrent) ||
      (liveViewEnabled && submissionInFlight),
    runErrorForCurrent: runMatchesCurrent ? runMutation.error : null,
    findPendingForCurrent:
      findSubmittedRunMutation.isPending && findMatchesCurrent,
    findErrorForCurrent: findMatchesCurrent
      ? findSubmittedRunMutation.error
      : null,
  };
}

export type RunSubmission = ReturnType<typeof useRunSubmission>;
