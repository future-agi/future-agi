import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";

/** Whether the person may open Settings > Billing: owners and admins. */
export function useCanManageBilling() {
  const { user } = useSafeAuthContext();
  return (
    ["Owner", "Admin"].includes(user?.organization_role) ||
    user?.default_workspace_role === "workspace_admin"
  );
}
