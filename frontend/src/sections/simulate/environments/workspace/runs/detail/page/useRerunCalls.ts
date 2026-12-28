import {
  useRerunCallsInRun,
  useRerunEvalsInRun,
} from "src/api/simulate-environments/rerunScenarios";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import type { RunIdentity, StartRun } from "./runPage.types";
import { rerunOptionsOf } from "./runPageRules";

interface RerunCallsInput {
  executionId: string;
  identity: RunIdentity | null;
  live: boolean;
  canRun: boolean;
  runStarting: boolean;
  onStartRun?: StartRun;
}

/**
 * Ticked calls re-run inside this run (their rows are refilled
 * in place), are graded again inside it (evals only, no new
 * calls), or re-run as a new simulation, through the same
 * start as any run: that one opens the new run. It opens on All
 * scenarios with the ticked ones, as a split runs whole.
 *
 * Call it from the page, not the table: the requests outlive the table's tab.
 */
export function useRerunCalls({
  executionId,
  identity,
  live,
  canRun,
  runStarting,
  onStartRun,
}: RerunCallsInput) {
  const rerunInRun = useRerunCallsInRun(executionId);
  const rerunEvalsInRun = useRerunEvalsInRun(executionId);
  const fixRun = identity?.fixRun ?? null;
  const rerunOptions = rerunOptionsOf(identity);

  const disabledReason = () => {
    if (!canRun) return WORKSPACE_COPY.viewer.run;
    if (live) return "Wait for this run to finish before re-running calls";
    if (runStarting) return "Starting the run…";
    if (rerunInRun.isPending) return "Starting the re-run…";
    if (rerunEvalsInRun.isPending) return "Starting the eval re-run…";
    return null;
  };

  return {
    onRerunScenarios:
      onStartRun && !fixRun
        ? (keys: string[], trials: number) =>
            onStartRun(keys, trials, {
              ...rerunOptions,
              initialPicks: {
                ...rerunOptions.initialPicks,
                split: undefined,
              },
            })
        : null,
    onRerunInRun: fixRun ? null : rerunInRun.mutate,
    onRerunEvalsInRun: fixRun ? null : rerunEvalsInRun.mutate,
    rerunDisabledReason: disabledReason(),
  };
}
