import { enqueueSnackbar } from "notistack";
import { useRunNewEvals } from "src/api/simulate-environments/runEvals";
import { refusalText } from "../../evals/refusalText";

// A failed or unanswered request may still have started grading.
export const RUN_FALLBACK = "Grading may not have started. Try again.";

/**
 * Grade chosen evals again on one finished run, without rerunning its calls.
 *
 * Every place that re-runs an eval on a run page goes through here, so the
 * request, its messages and its refusals live in one place.
 *
 * `envId` is the environment the run belongs to; the re-grade route is under it.
 *
 * `regrade(configs, { onSuccess })` calls `onSuccess()` once the server has
 * queued the grading. A refusal, including a job that couldn't be queued,
 * shows the server's sentence and calls nothing, so a confirm dialog stays
 * open for a retry.
 */
export function useRegradeEvals({ envId, executionId }) {
  const runEvals = useRunNewEvals();

  /**
   * @param {Array<{ id: string }>} configs
   * @param {{ onSuccess?: () => void, enableToolEvaluation?: boolean }} [options]
   */
  const regrade = (configs, { onSuccess, enableToolEvaluation } = {}) => {
    const evalConfigIds = (configs || []).map((c) => c.id);
    runEvals.mutate(
      {
        id: envId,
        executionId,
        evalConfigIds,
        ...(enableToolEvaluation !== undefined && { enableToolEvaluation }),
      },
      {
        onSuccess: () => {
          const k = evalConfigIds.length;
          const message =
            k === 0 && enableToolEvaluation
              ? "Turned on tool-call checks and started re-grading. This run updates when grading finishes."
              : k > 0 && enableToolEvaluation
                ? `Grading ${k} evaluation${k === 1 ? "" : "s"} and tool-call checks. This run updates when grading finishes.`
                : `Grading ${k} evaluation${k === 1 ? "" : "s"}. This run updates when grading finishes.`;
          enqueueSnackbar(message, { variant: "success" });
          onSuccess?.();
        },
        onError: (e) => {
          enqueueSnackbar(refusalText(e, RUN_FALLBACK), { variant: "error" });
        },
      },
    );
  };

  return { regrade, isPending: runEvals.isPending };
}
