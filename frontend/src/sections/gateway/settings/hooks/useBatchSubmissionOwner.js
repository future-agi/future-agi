import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

// The organization and the signed-in user a Batch Jobs submission belongs to:
// the organization is the page's current one (the one the API client sends as
// X-Organization-Id), the user the one signed in on this tab. Either is null
// while it is not known. Neither hook throws outside its provider.
export function useBatchSubmissionOwner() {
  const { currentOrganizationId } = useOrganization();
  const { user } = useSafeAuthContext();
  return {
    organizationId: currentOrganizationId ?? null,
    userId: user?.id ?? null,
  };
}
