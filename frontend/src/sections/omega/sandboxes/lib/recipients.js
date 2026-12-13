export const WORKSPACE_ADMIN = "your workspace admin";
export const DEPLOYMENT_ADMIN = "your deployment admin";
export const DEPLOYMENT_ADMIN_ROLE =
  "the person who runs Future AGI for your organization";
export const DEPLOYMENT_ADMIN_WHO = `${DEPLOYMENT_ADMIN_ROLE}, often your IT or platform team`;
export const WORKSPACE_FALLBACK = "this workspace";

export function workspaceAdminWho(workspaceName) {
  return `an Owner or Admin of ${workspaceName || WORKSPACE_FALLBACK}`;
}

export const COPY_ACTIONS = {
  workspaceRequest: {
    label: `Copy request for ${WORKSPACE_ADMIN}`,
    toast: `Request copied. Paste it to ${WORKSPACE_ADMIN}.`,
  },
  deploymentRequest: {
    label: `Copy request for ${DEPLOYMENT_ADMIN}`,
    toast: `Request copied. Paste it to ${DEPLOYMENT_ADMIN}.`,
  },
  deploymentDetails: {
    label: `Copy details for ${DEPLOYMENT_ADMIN}`,
    toast: `Details copied. Paste them to ${DEPLOYMENT_ADMIN}.`,
  },
};

// Recovery details include a request, so the confirmation is the same as for
// the deployment request. Keep the legacy details toast for unmigrated callers.
export const RECOVERY_COPY_ACTIONS = {
  ...COPY_ACTIONS,
  deploymentDetails: {
    label: COPY_ACTIONS.deploymentDetails.label,
    toast: COPY_ACTIONS.deploymentRequest.toast,
  },
};
