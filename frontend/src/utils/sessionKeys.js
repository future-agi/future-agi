export const SS_KEY_USER_ID = "currentUserId";

export const SS_KEY_ORG_ID = "organizationId";
export const SS_KEY_ORG_NAME = "organizationName";
export const SS_KEY_ORG_DISPLAY_NAME = "organizationDisplayName";
export const SS_KEY_ORG_ROLE = "organizationRole";
export const SS_KEY_ORG_LEVEL = "orgLevel";

export const SS_KEY_WORKSPACE_ID = "workspaceId";
export const SS_KEY_WORKSPACE_NAME = "workspaceName";
export const SS_KEY_WORKSPACE_DISPLAY_NAME = "workspaceDisplayName";
export const SS_KEY_WORKSPACE_ROLE = "workspaceRole";
export const SS_KEY_WS_LEVEL = "wsLevel";
// Which org the stored workspace belongs to, so a workspace from a previous org
// is never reused after a switch.
export const SS_KEY_WORKSPACE_ORG_ID = "workspaceOrgId";

// An emailed invite kept by its link's page until a normal sign-in accepts it
// (src/auth/pending-invite-accept.js). Cleared on logout and on any other
// sign-in, which cannot accept it.
export const SS_KEY_PENDING_INVITE_ACCEPT = "pendingInviteAccept";
