import { useNavigate } from "react-router";
import { isSurfaceShown } from "src/launch/launchSwitch";

/**
 * Experiment navigation is admitted independently of the list's write actions.
 * `actions.beforeNavigate()`, when the host passes it, runs first (the list
 * cancels its pending search there).
 */
export function useExperimentListActions(actions) {
  const navigate = useNavigate();
  const go = (href) => {
    actions.beforeNavigate?.();
    navigate(href);
  };
  return {
    ...actions,
    ...(isSurfaceShown("exp.classic") && !actions.openExperiments
      ? {
          openExperiments: (row) =>
            go(`/dashboard/develop/${row.id}?tab=experiments`),
        }
      : {}),
    ...(isSurfaceShown("exp.classic") && !actions.newExperiment
      ? {
          newExperiment: (row) =>
            go(`/dashboard/develop/${row.id}?tab=data&new_experiment=1`),
        }
      : {}),
  };
}
