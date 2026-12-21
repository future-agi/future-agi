export const SS_KEY_USER_ID = "currentUserId";
// Set when the backend advertises support for the 3rd WebSocket subprotocol
// entry (uid.<id>) on GET /accounts/user-info/.
export const SS_KEY_WS_UID_SUPPORTED = "wsAuthUidSupported";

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

// Pending second-factor challenge ({ challengeToken, methods }); see
// src/utils/twoFactorChallenge.js.
export const SS_KEY_TWO_FA_CHALLENGE = "2fa_challenge";
