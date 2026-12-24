import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

export const VIEWER_LEADERBOARD_REASON =
  "Viewers can't create, edit or delete leaderboards. Ask a workspace admin for Member access.";

/**
 * Whether this person may create, edit and delete leaderboards: the server
 * takes those from everyone who can write to the workspace (BoardView.writable
 * in futureagi/model_hub/views/leaderboards.py). A role not known yet holds
 * nothing back.
 */
export default function useCanEditLeaderboards() {
  const { role } = useAuthContext();
  return role
    ? Boolean(RolePermission.DATASETS[PERMISSIONS.UPDATE][role])
    : true;
}
