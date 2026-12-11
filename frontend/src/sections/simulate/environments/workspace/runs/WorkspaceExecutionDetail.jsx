import { useOutletContext, useParams } from "react-router-dom";
import RunDetail from "./detail/RunDetail";
import useRunPreparation from "./useRunPreparation";

// The run/execution detail. On the execution route the workspace early-returns
// its Outlet, so this renders as its own full page (no workspace tab rail). The
// environment (and its client-side state) are resolved once by
// EnvironmentWorkspace and handed down through the Outlet context, so this
// route element only reads the run identity from the URL and renders the
// designer-style RunDetail — no second environment resolution.
//
// The nested `call-details` / `performance` / `analytics` child routes are now
// unused: RunDetail owns its own internal tabs. They are left registered for
// backwards-compatible deep links (they render nothing without an Outlet here)
// and can be removed in a follow-up.
export default function WorkspaceExecutionDetail() {
  // `envState`, `backed` and `onStartRun` ride the same Outlet context `env`
  // does (see EnvironmentWorkspace's executionMatch branch) — RunDetail needs
  // `backed` to decide which "Add evals" drawer a non-backed env gets, and
  // `onStartRun` to launch a re-run from the run view.
  const {
    env,
    envState,
    backed,
    onStartRun,
    trialsInPlan,
    runStarting,
    creditBanner,
    preparationJob,
  } = useOutletContext() || {};
  const { testId, executionId } = useParams();
  const preparation = useRunPreparation(preparationJob);

  if (!env) return null;

  return (
    // Keyed by the run, so opening another one (a re-run opens the new run)
    // starts the page fresh instead of carrying this run's filters and tab.
    <RunDetail
      key={executionId || preparation?.jobId}
      env={env}
      envState={envState}
      backed={backed}
      testId={testId}
      executionId={executionId}
      onStartRun={onStartRun}
      trialsInPlan={Boolean(trialsInPlan)}
      runStarting={!!runStarting}
      creditBanner={creditBanner}
      preparation={preparation}
    />
  );
}
