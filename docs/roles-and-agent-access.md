# Roles and agent access

Roles are fixed to the built-in set below. You assign one of them when you
invite a user or edit their role.

`Operator` (organization role) and `Workspace Operator` (workspace role) are set
aside for people who run agents without creating, changing or deleting them.
**Omega Console, where agents run, isn't open to them yet.** Today a `Workspace
Operator` can look at everything in the workspace, as a `Workspace Viewer` can,
and cannot change anything there or run agents. To let someone run agents,
choose `Member` and `Workspace Member`: for Omega Console an organization
`Operator` stays one in every workspace, whatever the workspace role is. A
refusal that names the role says "Operators can't ..." or "Viewers can't ...";
its code is `viewer_read_only` for both.

## Organization roles

Owner and Admin act as Workspace Admin in every workspace. Owner and Admin also
manage members and settings; the Owner also manages billing and can transfer
ownership.

For Member, Operator and Viewer, agent access depends on their role in each
workspace and is capped by the organization role for delegated Console access:

- **Member**: delegated role in each workspace follows their workspace role
  (`member` for Workspace Admin or Workspace Member; `operator` for Workspace
  Operator; not admitted to Console for Workspace Viewer).
- **Operator**: in any workspace where they hold Workspace Operator or higher,
  the delegated role is capped at `operator`.
- **Viewer**: read-only organization role; not admitted to delegated Console
  agent execution.

## Workspace roles

| Workspace role     | View agents | Run agents     | Create, change and delete agents |
| ------------------ | ----------- | -------------- | -------------------------------- |
| Workspace Admin    | Yes         | Yes            | Yes                              |
| Workspace Member   | Yes         | Yes            | Yes                              |
| Workspace Operator | Yes         | No (see below) | No                               |
| Workspace Viewer   | Yes         | No             | No                               |

The session exchange signs an `operator` key, and Omega Console itself knows
what the role may do. The Omega gateway in front of it takes keys of owners,
admins and members only (`CUSTOMER_ROLES` in
`services/omega-gateway/src/assertion.mjs`), so the Console page tells an
operator that the role can't use it.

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
page and that file together when the role model changes. The Console page's own
words for an operator are `OPERATOR_COPY` in
`frontend/src/sections/omega/console/console-copy.js`.
