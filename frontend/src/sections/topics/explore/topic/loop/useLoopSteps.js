import { useLinkedEnvironments } from "src/api/simulate-environments/evidenceReview";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { STEP_IDS, isBuilding, stepOrder, takesCases } from "./loopModel";

// How soon an environment still being built is looked at again.
const BUILDING_MS = 15_000;
const poll = (environments) =>
  (environments ?? []).some(isBuilding) ? BUILDING_MS : false;

/**
 * Whether an environment of the project takes a topic's cases as tests, so
 * a card may offer Simulate fix rather than the whole plan: false while the
 * environments read and when they can't be read.
 */
export function useSimulateReady(projectId, { enabled = true } = {}) {
  const environments = useLinkedEnvironments(projectId, { enabled });
  return environments.isSuccess && (environments.data ?? []).some(takesCases);
}

/**
 * The steps Close the loop shows, in order: Create eval (none where Ask is
 * denied), or Cheaper model on a route; Build tests; Track. The page's Fix
 * plan button counts them too, so the two agree. `environments` are the
 * project's, read again while one is being built.
 */
export function useLoopSteps({ projectId, route = null, askDenied = false }) {
  const canRun = useCanStartRuns();
  const environments = useLinkedEnvironments(projectId, {
    enabled: canRun,
    poll,
  });
  const steps = stepOrder({ route }).filter(
    (id) => id !== STEP_IDS.eval || !askDenied,
  );
  return { steps, environments, canRun };
}
