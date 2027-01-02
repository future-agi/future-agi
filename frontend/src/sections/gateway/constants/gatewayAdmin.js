// The gateway admin role check's level and label (useGatewayAdmin), in a
// module with no imports, so a control can show the label without loading
// the organization context.
export const GATEWAY_ADMIN_LEVEL = 8;
export const GATEWAY_ADMIN_ONLY = "Owner or Admin only";
// The same reason as visible text under a config page's title
// (GatewayAdminNotice), with who to ask: the members page is Owner or Admin
// only, so there is no page a Member could be sent to instead.
export const GATEWAY_ADMIN_ASK = "Ask an Owner or Admin of this organization.";
export const GATEWAY_ADMIN_NOTICE = `Only an Owner or Admin can make changes here. ${GATEWAY_ADMIN_ASK}`;
// Why a Viewer's Create key on Gateway keys is disabled: the server refuses a
// gateway key write below the organization Member level.
export const GATEWAY_VIEWER_KEY_REASON =
  "Viewers have read-only access and cannot create gateway keys. Ask an Owner or Admin of this organization for the Member role.";
// The same for the other gateway writes the server takes from a Member and
// refuses a Viewer (useGatewayReadOnly).
export const GATEWAY_VIEWER_ALERTS_REASON =
  "Viewers have read-only access and cannot change email alerts. Ask an Owner or Admin of this organization for the Member role.";
export const GATEWAY_VIEWER_POLICIES_REASON =
  "Viewers have read-only access and cannot change policies. Ask an Owner or Admin of this organization for the Member role.";
export const GATEWAY_VIEWER_TRY_REASON =
  "Viewers have read-only access and cannot run a model here. Ask an Owner or Admin of this organization for the Member role.";
export const GATEWAY_VIEWER_ACCOUNTS_REASON =
  "Viewers have read-only access and cannot connect an account. Ask an Owner or Admin of this organization for the Member role.";
// The line under Gateway settings on its General tab. A Member changes the
// email alerts there, so it names what stays with an Owner or Admin.
export const GATEWAY_GENERAL_NOTICE = `Only an Owner or Admin can run Health check and Reload config. ${GATEWAY_ADMIN_ASK}`;
// The same for Connected accounts, where a Member connects their own.
export const GATEWAY_ACCOUNTS_NOTICE = `Only an Owner or Admin can change balancing and shared accounts. ${GATEWAY_ADMIN_ASK}`;

// The same reason for one locked setting on a card or in a footer: what it
// is (`action`), where an Owner or Admin changes it (`place`), and the same
// ask, by role, never a person.
export function gatewayAdminWhere(action, place) {
  return `Only an Owner or Admin can ${action}, ${place}. ${GATEWAY_ADMIN_ASK}`;
}

// The refusal code the server answers a Member's or a Viewer's gateway
// config write with (403, error.code; agentcc/permissions.py). Its cause and
// next step replace GATEWAY_ADMIN_NOTICE after a refused write.
export const GATEWAY_ADMIN_REFUSAL_CODE = "GATEWAY_ADMIN_ONLY";

// What GatewayAdminNotice copies for a Member to send to an Owner or Admin:
// the page's name (its document title) and its address, ready to paste into
// whatever the team already uses.
export function gatewayAdminRequest(pageTitle, url) {
  const page = pageTitle
    ? `the AI Gateway ${pageTitle} page`
    : "this AI Gateway page";
  return `Could you make a change for me on ${page}? Only an Owner or Admin of our organization can change it there: ${url}`;
}

// The workspace write check's level and label (useWorkspaceWrite): Member and
// above write to a workspace.
export const WORKSPACE_WRITE_LEVEL = 3;
export const WORKSPACE_WRITE_ONLY = "Owner, Admin or Member only";
