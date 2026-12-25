import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

// Said wherever a Viewer would start or change a run: the server refuses
// them every Instant eval start and control and every Insights run, draft,
// preview, question and edit, and lets them read every result.
export const VIEWER_CANT_RUN = "Viewers can read results but can't start runs.";

// Said on disabled "Track as a topic" menu items for workspace Viewers.
export const VIEWER_CANT_ADD_TOPICS = "Viewers can't add topics.";

// Said on the disabled Create alert / New Alert actions: alerts are created
// only by roles holding OBSERVABILITY.ADD_TASKS_ALERTS, which a Viewer lacks.
export const VIEWER_CANT_CREATE_ALERTS =
  "Viewers can't create alerts. Ask a workspace admin for Member access.";

/**
 * Whether this person's workspace role lets them start Instant eval runs and
 * Insights reports, decided as Tasks decides who may add an eval task. A
 * role not known yet holds nothing back: the server has the last word.
 */
export function useCanStartRuns() {
  const { role } = useSafeAuthContext();
  if (!role) return true;
  return Boolean(
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role],
  );
}

/** Whether this person's workspace role lets them create alerts. */
export const useCanCreateAlerts = useCanStartRuns;
