import { useCanStartRuns } from "src/sections/projects/runPermission";
import { STEP_IDS, stepOrder } from "./loopModel";

/**
 * The steps Close the loop shows, in order, and what decides them: Create
 * eval (none where Ask is denied; on a project that counts runs only as the
 * Ask hand-off), or Cheaper model on a route; Build dataset; Simulate fix;
 * Watch after release. Simulate fix is one of the design's four steps
 * whether or not an environment can replay the cases yet: its drawer says
 * when none can, and its hand-off shows what to set up. The page's Fix plan
 * button counts them too, so the two agree.
 */
export function useLoopSteps({
  route = null,
  unit = "sessions",
  askDenied = false,
  canAsk = false,
}) {
  const canRun = useCanStartRuns();
  // A live eval keeps to sessions; on a project that counts runs, step 1
  // asks the topic's question in Ask instead.
  const evalSaves = unit === "sessions";
  const evalShown = !askDenied && !route && (evalSaves || canAsk);
  const steps = stepOrder({ route }).filter(
    (id) => id !== STEP_IDS.eval || evalShown,
  );
  return { steps, evalSaves, evalShown, canRun };
}
