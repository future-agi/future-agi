// Integer-based role options matching backend Level constants
export const orgRoleOptions = [
  { label: "Owner", value: 15 },
  { label: "Admin", value: 8 },
  { label: "Member", value: 3 },
  { label: "Operator", value: 2 },
  { label: "Viewer", value: 1 },
];

export const wsRoleOptions = [
  { label: "Workspace Admin", value: 8 },
  { label: "Workspace Member", value: 3 },
  { label: "Workspace Operator", value: 2 },
  { label: "Workspace Viewer", value: 1 },
];

// What each built-in role can do, shown in the invite and edit-role dialogs.
// Roles are fixed to the built-in set. Owner and Admin act as Workspace Admin
// in every workspace; for Member, Operator and Viewer, agent access is decided
// by the role in each workspace and capped by the organization role (backend:
// accounts/omega_session.py delegation_role, User.get_workspace_role /
// can_write_to_workspace, tfc/constants/roles.py WRITE_ACCESS_ROLES).
const FULL_AGENT_ACCESS = "Can view, run, create, change and delete agents.";
// The Omega gateway lets no operator through (services/omega-gateway/src/
// assertion.mjs, CUSTOMER_ROLES), and Future AGI itself counts the role as
// read-only (WRITE_ACCESS_ROLES). When the Console opens to operators, these
// words, FIXED_ROLES_NOTICE, WORKSPACE_ROLES_NOTE and
// docs/roles-and-agent-access.md change with it.
const OPERATOR_AGENT_ACCESS =
  "Can view agents in assigned workspaces; cannot run, create, change or delete them. Omega Console isn't open to Operators yet.";
const WORKSPACE_DECIDES_AGENT_ACCESS =
  "Agent access is set by their role in each workspace.";

export const ROLE_DESCRIPTIONS = [
  {
    role: "Owner",
    summary:
      "Full control. Can manage billing, members, and transfer ownership.",
    agents: `Acts as Workspace Admin in every workspace. ${FULL_AGENT_ACCESS}`,
  },
  {
    role: "Admin",
    summary: "Full control on manage settings, members, and permissions.",
    agents: `Acts as Workspace Admin in every workspace. ${FULL_AGENT_ACCESS}`,
  },
  {
    role: "Member",
    summary:
      "Collaborate within the space, accessing tools and tasks shared with them.",
    agents: WORKSPACE_DECIDES_AGENT_ACCESS,
  },
  {
    role: "Operator",
    summary:
      "Read-only access to shared resources. Set aside for people who run agents without changing them.",
    agents: OPERATOR_AGENT_ACCESS,
  },
  {
    role: "Viewer",
    summary: "Read-only access to shared resources.",
    agents: WORKSPACE_DECIDES_AGENT_ACCESS,
  },
];

export const FIXED_ROLES_NOTICE =
  "Roles are fixed to the built-in set. To let someone run agents, choose Member and Workspace Member: Omega Console isn't open to Operator or Workspace Operator yet.";

export const WORKSPACE_ROLES_NOTE =
  "In each workspace, Workspace Admin and Workspace Member can view, run, create, change and delete agents; Workspace Operator and Workspace Viewer can view agents but cannot run, create, change or delete them. Owner and Admin act as Workspace Admin everywhere; for Member, Operator and Viewer, the role in each workspace applies (capped by the organization role).";

// Level constants (mirror backend tfc/constants/levels.py)
// Workspace levels are aliased to the same integers (same scale, different scope)
export const LEVELS = {
  OWNER: 15,
  ADMIN: 8,
  MEMBER: 3,
  OPERATOR: 2,
  VIEWER: 1,
  WORKSPACE_ADMIN: 8,
  WORKSPACE_MEMBER: 3,
  WORKSPACE_OPERATOR: 2,
  WORKSPACE_VIEWER: 1,
};

// Map integer levels to display strings
export const orgLevelToString = {
  15: "Owner",
  8: "Admin",
  3: "Member",
  2: "Operator",
  1: "Viewer",
};

export const wsLevelToString = {
  8: "Workspace Admin",
  3: "Workspace Member",
  2: "Workspace Operator",
  1: "Workspace Viewer",
};

// Status chip styles
export const cellStyles = {
  Pending: {
    backgroundColor: "status.info.bg",
    color: "status.info.fg",
  },
  Expired: {
    backgroundColor: "status.danger.bg",
    color: "status.danger.fg",
  },
  Active: {
    backgroundColor: "status.success.bg",
    color: "status.success.fg",
  },
  Deactivated: {
    backgroundColor: "action.selected",
    color: "text.disabled",
  },
};

// Org role chip styles
export const orgRoleCellStyles = {
  Owner: {
    backgroundColor: "status.discovery.bg",
    color: "status.discovery.fg",
  },
  Admin: {
    backgroundColor: "status.info.bg",
    color: "status.info.fg",
  },
  Member: {
    backgroundColor: "action.selected",
    color: "text.secondary",
  },
  Operator: {
    backgroundColor: "status.warning.bg",
    color: "status.warning.fg",
  },
  Viewer: {
    backgroundColor: "action.selected",
    color: "text.disabled",
  },
};

// Workspace role chip styles
export const wsRoleCellStyles = {
  "Workspace Admin": {
    backgroundColor: "status.info.bg",
    color: "status.info.fg",
  },
  "Workspace Member": {
    backgroundColor: "action.selected",
    color: "text.secondary",
  },
  "Workspace Operator": {
    backgroundColor: "status.warning.bg",
    color: "status.warning.fg",
  },
  "Workspace Viewer": {
    backgroundColor: "action.selected",
    color: "text.disabled",
  },
};

// Action menus keyed by status
const pendingExpiredMenus = [
  {
    title: "Resend the invite",
    image: "/assets/icons/resend-invite.svg",
    color: "text.primary",
    action: "resend-invite",
  },
  {
    title: "Cancel invite",
    image: "/assets/icons/deactivate.svg",
    color: "status.danger.fg",
    action: "cancel-invite",
  },
];

export const actionMenusByStatus = {
  Active: [
    {
      title: "Edit user info",
      image: "/assets/icons/ic_edit_pencil.svg",
      color: "text.primary",
      action: "edit-role",
    },
    {
      title: "Remove from organization",
      image: "/assets/icons/deactivate.svg",
      color: "status.danger.fg",
      action: "remove-member",
    },
  ],
  Pending: pendingExpiredMenus,
  Expired: pendingExpiredMenus,
  Deactivated: [
    {
      title: "Reactivate member",
      image: "/assets/icons/resend-invite.svg",
      color: "text.primary",
      action: "reactivate-member",
    },
  ],
};

// Workspace-scoped action menus
export const wsActionMenusByStatus = {
  Active: [
    {
      title: "Edit user info",
      image: "/assets/icons/ic_edit_pencil.svg",
      color: "text.primary",
      action: "edit-ws-role",
    },
    {
      title: "Remove from workspace",
      image: "/assets/icons/deactivate.svg",
      color: "status.danger.fg",
      action: "remove-ws-member",
    },
  ],
  Pending: pendingExpiredMenus,
  Expired: pendingExpiredMenus,
};
