# Roles and agent access

Roles are fixed. You assign one of the built-in roles below when you invite a
user or edit their role. There are no custom roles and no run-only role: anyone
who can run agents can also create, change, pause and delete them.

## Organization roles

| Role   | View agents | Run agents | Create, change, pause and delete agents |
| ------ | ----------- | ---------- | --------------------------------------- |
| Owner  | Yes         | Yes        | Yes                                     |
| Admin  | Yes         | Yes        | Yes                                     |
| Member | Yes         | Yes        | Yes                                     |
| Viewer | Yes         | No         | No                                      |

Owner and Admin also manage members and settings, and have access to every
workspace. The Owner also manages billing and can transfer ownership.

## Workspace roles

Workspace Admin, Workspace Member and Workspace Viewer have the same agent
access as Admin, Member and Viewer, within that workspace.

## Where this is shown

The Invite User and Edit role dialogs (Settings > Members) list each role's
agent access and state that roles are fixed. The text lives in
`frontend/src/pages/dashboard/settings/UserManagementV2/constant.js`
(`ROLE_DESCRIPTIONS`, `FIXED_ROLES_NOTICE`, `WORKSPACE_ROLES_NOTE`); update this
page and that file together when the role model changes.
