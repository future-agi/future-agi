import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";

import { isForPlans, isRefusedByBilling } from "./offerCopy";

/** Roles the route of the plans page lets in (routes/sections/dashboard.jsx). */
const PLAN_ROLES = ["Owner", "Admin", "workspace_admin"];

/**
 * The page of the plans for a person it opens for, else null. Only the cloud
 * has it, and it reads the same two roles as its guard (RoleProtection): the
 * role in the current workspace alone does not open it.
 */
export function usePlanPath() {
  const { user, role } = useSafeAuthContext() || {};
  const { isCloud } = useDeploymentMode();
  const opens = [user?.organization_role, role].some((held) =>
    PLAN_ROLES.includes(held),
  );
  return isCloud && opens ? paths.dashboard.settings.pricing : null;
}

/**
 * Where a refusal of billing is put right: `(error) => { label, path }`, or null
 * for another error and for whoever these pages do not open for. The page of
 * Billing has the same guard as the plans.
 */
export function useBillingWay() {
  const plans = usePlanPath();
  return (error) => {
    if (!plans || !isRefusedByBilling(error)) return null;
    return isForPlans(error)
      ? { label: "See plans", path: plans }
      : { label: "Open Billing", path: paths.dashboard.settings.billing };
  };
}
