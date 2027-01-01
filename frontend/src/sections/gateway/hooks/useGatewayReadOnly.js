import { useOrganization } from "src/contexts/OrganizationContext";
import { WORKSPACE_WRITE_LEVEL } from "../constants/gatewayAdmin";

// True once the organization role is known to be below Member: the server
// refuses such a person every gateway write (IsOrganizationMemberOrAbove,
// agentcc/permissions.py). For the writes it takes from a Member; those that
// need an Owner or Admin read useGatewayAdmin. A role that is not loaded is
// not read-only here.
export function useGatewayReadOnly() {
  const { orgLevel } = useOrganization();
  return (
    orgLevel != null &&
    orgLevel !== "" &&
    Number(orgLevel) < WORKSPACE_WRITE_LEVEL
  );
}
