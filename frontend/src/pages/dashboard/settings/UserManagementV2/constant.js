// Integer-based role options matching backend Level constants
export const orgRoleOptions = [
  { label: "Owner", value: 15 },
  { label: "Admin", value: 8 },
  { label: "Member", value: 3 },
  { label: "Viewer", value: 1 },
];

export const wsRoleOptions = [
  { label: "Workspace Admin", value: 8 },
  { label: "Workspace Member", value: 3 },
  { label: "Workspace Viewer", value: 1 },
];

// What each built-in role can do, shown in the invite and edit-role dialogs.
// Roles are fixed to the built-in set. Owner and Admin act as Workspace Admin
// in every workspace; for Member, agent access depends on the role in each
// workspace (Future AGI workspace write access uses User.get_workspace_role /
// can_write_to_workspace; Console currently grants Workspace Admin and
// Workspace Member view + run access while restricting create, change and
// delete to Owner and Admin). Viewers are read-only and cannot open Console.
const FULL_AGENT_ACCESS = "Can view, run, create, change and delete agents.";
const MEMBER_AGENT_ACCESS =
  "Agent access is set by their role in each workspace: Workspace Admin and Workspace Member can view and run Console agents (creating, changing and deleting Console agents requires Owner or Admin), while Workspace Viewer cannot run, create, change or delete agents or open Console.";
const VIEWER_AGENT_ACCESS =
  "Read-only access in assigned workspaces; cannot run, create, change or delete agents and cannot open Console.";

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
    agents: MEMBER_AGENT_ACCESS,
  },
  {
    role: "Viewer",
    summary: "Read-only access to shared resources.",
    agents: VIEWER_AGENT_ACCESS,
  },
];

export const FIXED_ROLES_NOTICE =
  "Roles are fixed to the built-in set. Custom and separate run-only role assignment are not yet configurable; in Console today, Workspace Member can view and run agents without create, change or delete rights.";

export const WORKSPACE_ROLES_NOTE =
  "In each workspace, Owner and Admin act as Workspace Admin everywhere and can view, run, create, change and delete agents. For Member, workspace role applies: Workspace Admin and Workspace Member can view and run Console agents (creating, changing and deleting Console agents is restricted to Owner and Admin, while Future AGI workspace write permissions still allow editing workspace assets). Organization Viewers and Workspace Viewers cannot run, create, change or delete agents or open Console.";

// Level constants (mirror backend tfc/constants/levels.py)
// Workspace levels are aliased to the same integers (same scale, different scope)
export const LEVELS = {
  OWNER: 15,
  ADMIN: 8,
  MEMBER: 3,
  VIEWER: 1,
  WORKSPACE_ADMIN: 8,
  WORKSPACE_MEMBER: 3,
  WORKSPACE_VIEWER: 1,
};

// Map integer levels to display strings
export const orgLevelToString = {
  15: "Owner",
  8: "Admin",
  3: "Member",
  1: "Viewer",
};

export const wsLevelToString = {
  8: "Workspace Admin",
  3: "Workspace Member",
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
