import AddEvalsDrawer from "../../../evals/AddEvalsDrawer";
import AddEvaluationDrawer from "../../../evals/AddEvaluationDrawer";
import AllEvaluationsDrawer from "../AllEvaluationsDrawer";
import RunEvalDialogs from "../RunEvalDialogs";
import type { useRunEvalActions } from "../useRunEvalActions";
import type { RunPageEnv } from "./runPage.types";

interface RunEvalDrawersProps {
  env: RunPageEnv;
  envState?: { evals?: Array<string | { id?: string }> };
  backed: boolean;
  testId: string;
  executionId: string;
  executionStatus: string | null;
  evalRun: ReturnType<typeof useRunEvalActions>;
  allEvalsOpen: boolean;
  // Bumped on each open so the drawer's list starts unticked.
  allEvalsKey: number;
  onCloseAllEvals: () => void;
  addingEvals: boolean;
  onAddingEvalsChange: (adding: boolean) => void;
}

/** The run's evals, the dialogs behind them, and the picker that adds one. */
export default function RunEvalDrawers({
  env,
  envState,
  backed,
  testId,
  executionId,
  executionStatus,
  evalRun,
  allEvalsOpen,
  allEvalsKey,
  onCloseAllEvals,
  addingEvals,
  onAddingEvalsChange,
}: RunEvalDrawersProps) {
  return (
    <>
      {backed && (
        <AllEvaluationsDrawer
          open={allEvalsOpen}
          listKey={allEvalsKey}
          onClose={onCloseAllEvals}
          env={env}
          runTestId={testId}
          executionId={executionId}
          canRun={executionStatus === "completed"}
          grading={executionStatus === "evaluating"}
          rerunPending={evalRun.isPending}
          editOpen={evalRun.editOpen}
          onRerun={evalRun.requestRerun}
          onEdit={evalRun.requestEdit}
          onAddEvaluations={() => onAddingEvalsChange(true)}
        />
      )}
      {backed && <RunEvalDialogs env={env} {...evalRun.dialogProps} />}

      {/* The same picker the Evaluations tab opens. Adding from here binds
          the eval to the environment exactly as the tab's add does and then
          grades this run's finished calls by name; the drawer shows the
          counts the run endpoint returns. Only a backed environment has a
          backend to call — a client/template env (reachable here via the
          `?mockRuns=1` QA switch) gets the same store-only picker the
          Evaluations tab falls back to. */}
      {backed ? (
        <AddEvaluationDrawer
          open={addingEvals}
          env={env}
          executionId={executionId}
          onClose={() => onAddingEvalsChange(false)}
        />
      ) : (
        <AddEvalsDrawer
          open={addingEvals}
          onClose={() => onAddingEvalsChange(false)}
          env={env}
          envState={envState}
          existingIds={
            new Set(
              (envState?.evals || []).map((e) =>
                typeof e === "string" ? e : e?.id,
              ),
            )
          }
          onAdd={() => onAddingEvalsChange(false)}
        />
      )}
    </>
  );
}
