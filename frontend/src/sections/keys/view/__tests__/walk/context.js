export const useAuthContext = () => ({
  user: { id: "fixture-person", organization_role: "Member" },
});
export const useSafeAuthContext = useAuthContext;
export const useOrganization = () => ({
  currentOrganizationId: "fixture-org",
  orgLevel: 3,
  isReady: true,
});
export const useWorkspace = () => ({
  currentWorkspaceId: "fixture-workspace",
  currentWorkspaceName: "My workspace",
  currentWorkspaceRole: "workspace_member",
  isReady: true,
});
