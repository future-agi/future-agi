import { useLinkedEnvironments } from "src/api/simulate-environments/evidenceReview";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { STEP_IDS, stepOrder, takesCases } from "./loopModel";

/**
 * Whether an environment of the project can replay a topic's cases, so
 * Simulate fix has something to run: false while the environments read,
 * true when they cannot be read (as Close the loop treats them).
 */
export function useSimulateReady(projectId, { enabled = true } = {}) {
  const environments = useLinkedEnvironments(projectId, { enabled });
  return (
    environments.isError ||
    (environments.isSuccess && (environments.data ?? []).some(takesCases))
  );
}

/**
 * The steps Close the loop shows, in order, and what decides them: Create
 * eval (none where Ask is denied; on a project that counts runs only as the
 * Ask hand-off), or Cheaper model on a route; Build dataset; Simulate fix
 * where an environment can replay the cases (the design hides the step
 * without an agent to run against, INTEGRATION-PLAN "steps are hidden when
 * their prerequisites are missing"); Watch after release. The page's Fix
 * plan button counts them too, so the two agree.
 */
export function useLoopSteps({
  projectId,
  route = null,
  unit = "sessions",
  askDenied = false,
  canAsk = false,
}) {
  const canRun = useCanStartRuns();
  // Simulate fix needs an environment that can replay the cases; until the
  // project's environments are read (or if they can't be), it waits.
  const environments = useLinkedEnvironments(projectId, { enabled: canRun });
  const simulate =
    environments.isError ||
    (environments.isSuccess && (environments.data ?? []).some(takesCases));
  // A live eval keeps to sessions; on a project that counts runs, step 1
  // asks the topic's question in Ask instead.
  const evalSaves = unit === "sessions";
  const evalShown = !askDenied && !route && (evalSaves || canAsk);
  const steps = stepOrder({ route, simulate }).filter(
    (id) => id !== STEP_IDS.eval || evalShown,
  );
  return { steps, environments, simulate, evalSaves, evalShown, canRun };
}
