import RerunSelectionBar from "./RerunSelectionBar";
import type useTraceSelection from "./useTraceSelection";

type RerunInRun = (
  callIds: string[],
  options: { onSuccess: () => void },
) => void;

// What the ticked calls can be sent to: a new simulation, a re-run or
// re-grade inside this run, or a question.
export default function TraceSelectionActions({
  selection,
  runTrials,
  trialsInPlan,
  rerunDisabledReason,
  onRerunScenarios,
  onRerunInRun,
  onRerunEvalsInRun,
  onAsk,
  askDisabledReason,
}: {
  selection: ReturnType<typeof useTraceSelection>;
  runTrials: number;
  trialsInPlan: boolean;
  rerunDisabledReason: string | null;
  onRerunScenarios: (scenarioKeys: string[], trials: number) => void;
  onRerunInRun: RerunInRun | null;
  onRerunEvalsInRun: RerunInRun | null;
  onAsk: (() => Promise<void>) | null;
  askDisabledReason: string | null;
}) {
  const clearOnceQueued = (rerun: RerunInRun | null) =>
    rerun
      ? (callIds: string[]) => rerun(callIds, { onSuccess: selection.clear })
      : null;
  return (
    <RerunSelectionBar
      selectedCalls={selection.count}
      scenarioCount={selection.scenarioCount}
      allMatching={selection.allMatching}
      runTrials={runTrials}
      trialsInPlan={trialsInPlan}
      disabledReason={rerunDisabledReason}
      resolveSelection={selection.resolveSelection}
      // A new simulation keeps the selection until the new run opens (the
      // run page starts fresh there), so a refused start leaves the ticks
      // in place to try again. A re-run in this run clears it once queued.
      onRerun={onRerunScenarios}
      onRerunInRun={clearOnceQueued(onRerunInRun)}
      // Re-grading also stays on this run, so it clears the ticks once
      // queued too; a refusal leaves them in place to try again.
      onRerunEvalsInRun={clearOnceQueued(onRerunEvalsInRun)}
      onAsk={onAsk}
      askDisabledReason={askDisabledReason}
      selectionKey={selection.selectionKey}
      onClear={selection.clear}
    />
  );
}
