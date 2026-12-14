import { Link as RouterLink } from "react-router-dom";
import { Link } from "@mui/material";
import { paths } from "src/routes/paths";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { MAX_PARALLELISM } from "../parallelism.constants";

export default function ParallelismLimitError() {
  const { isCloud } = useDeploymentMode();
  const { user } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const orgRole = user?.organization_role;
  const wsRole = currentWorkspaceRole || user?.default_workspace_role;
  const canManageBilling =
    isCloud &&
    (orgRole === "Owner" ||
      orgRole === "Admin" ||
      wsRole === "workspace_admin");
  return (
    <>
      You can run up to {MAX_PARALLELISM} parallel worlds
      {isCloud ? " on your current plan. " : ". "}
      {canManageBilling && (
        <Link
          component={RouterLink}
          to={paths.dashboard.settings.billing}
          target="_blank"
          rel="noopener noreferrer"
          color="inherit"
          underline="always"
        >
          Upgrade your plan
        </Link>
      )}
      {canManageBilling && " to run more."}
    </>
  );
}
