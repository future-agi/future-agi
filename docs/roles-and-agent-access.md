# Roles and agent access

Roles are fixed to the built-in set below. You assign one of them when you
invite a user or edit their role. Use `Operator` (organization role) or
`Workspace Operator` (workspace role) when someone should be able to view and
run agents without creating, changing or deleting them.

## Organization roles

Owner and Admin act as Workspace Admin in every workspace. Owner and Admin also
manage members and settings; the Owner also manages billing and can transfer
ownership.

For Member, Operator and Viewer, agent access depends on their role in each
workspace and is capped by the organization role for delegated Console access:

- **Member**: delegated role in each workspace follows their workspace role
  (`member` for Workspace Admin or Workspace Member; `operator` for Workspace
  Operator; not admitted to Console for Workspace Viewer).
- **Operator**: run-only organization role; in any workspace where they hold
  Workspace Operator or higher, delegated Console access is capped at
  `operator` (view and run agents without creating, changing or deleting them).
- **Viewer**: read-only organization role; not admitted to delegated Console
  agent execution.

## Workspace roles

| Workspace role     | View agents | Run agents | Create, change and delete agents |
| ------------------ | ----------- | ---------- | -------------------------------- |
| Workspace Admin    | Yes         | Yes        | Yes                              |
| Workspace Member   | Yes         | Yes        | Yes                              |
| Workspace Operator | Yes         | Yes        | No                               |
| Workspace Viewer   | Yes         | No         | No                               |

The backend applies this through `delegation_role`
(`futureagi/accounts/omega_session.py`), `Level`
(`futureagi/tfc/constants/levels.py`), `User.get_workspace_role` and
`User.can_write_to_workspace` (`futureagi/accounts/models/user.py`), and
`RolePermissions.WRITE_ACCESS_ROLES` (`futureagi/tfc/constants/roles.py`).

## Where this is shown

The Invite User and Edit role dialogs (Settings > Members) list each role's
agent access and state that roles are fixed. The text lives in
`frontend/src/pages/dashboard/settings/UserManagementV2/constant.js`
(`ROLE_DESCRIPTIONS`, `FIXED_ROLES_NOTICE`, `WORKSPACE_ROLES_NOTE`); update this
page and that file together when the role model changes.
