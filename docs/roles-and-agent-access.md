# Roles and agent access

Roles are fixed to the built-in set below. You assign one of them when you
invite a user or edit their role. There is no run-only role: anyone who can run
agents in a workspace can also create, change and delete them there.

## Organization roles

Owner and Admin act as Workspace Admin in every workspace. Owner and Admin also
manage members and settings; the Owner also manages billing and can transfer
ownership.

For Member and Viewer, the organization role does not decide agent access. What
they can do with agents depends on their role in each workspace (see below). For
example, an organization Viewer who is a Workspace Member can run agents in that
workspace, and an organization Member who is a Workspace Viewer cannot.

## Workspace roles

| Workspace role   | View agents | Run agents | Create, change and delete agents |
| ---------------- | ----------- | ---------- | -------------------------------- |
| Workspace Admin  | Yes         | Yes        | Yes                              |
| Workspace Member | Yes         | Yes        | Yes                              |
| Workspace Viewer | Yes         | No         | No                               |

The backend applies this through `User.get_workspace_role` and
`User.can_write_to_workspace` (`futureagi/accounts/models/user.py`) and
`RolePermissions.WRITE_ACCESS_ROLES` (`futureagi/tfc/constants/roles.py`).

## Where this is shown

The Invite User and Edit role dialogs (Settings > Members) list each role's
agent access and state that roles are fixed. The text lives in
`frontend/src/pages/dashboard/settings/UserManagementV2/constant.js`
(`ROLE_DESCRIPTIONS`, `FIXED_ROLES_NOTICE`, `WORKSPACE_ROLES_NOTE`); update this
page and that file together when the role model changes.
