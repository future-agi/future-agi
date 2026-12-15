# Roles and agent access

Roles are fixed to the built-in set below. You assign one of them when you
invite a user or edit their role. Configurable custom or separate run-only role
assignment is not yet available. Today in Console, `Owner` and `Admin` hold
full agent management rights, while `Workspace Member` is view-and-run only
(without create, change or delete rights).

## Organization roles

- **Owner** and **Admin** act as `Workspace Admin` in every workspace and can
  view, run, create, change and delete agents. Owner also manages billing and
  can transfer ownership; Admin manages settings, members and permissions.
- **Member** depends on the role assigned in each workspace (see below). A
  Member with a `Workspace Admin` or `Workspace Member` role can view and run
  Console agents today (cannot create, change or delete Console agents); a
  Member with `Workspace Viewer` cannot open Console or run, create, change or
  delete agents.
- **Viewer** has read-only access to assigned workspace resources, cannot run,
  create, change or delete agents, and cannot open Console (even if listed on a
  workspace).

## Workspace roles

| Organization role | Workspace role   | View agents | Run Console agents | Create, change and delete Console agents | Future AGI workspace write (`can_write_to_workspace`) |
| ----------------- | ---------------- | ----------- | ------------------ | ---------------------------------------- | ----------------------------------------------------- |
| Owner / Admin     | Any              | Yes         | Yes                | Yes                                      | Yes                                                   |
| Member            | Workspace Admin  | Yes         | Yes                | No (Owner/Admin only)                    | Yes                                                   |
| Member            | Workspace Member | Yes         | Yes                | No (Owner/Admin only)                    | Yes                                                   |
| Member            | Workspace Viewer | Read-only   | No                 | No                                       | No                                                    |
| Viewer            | Any              | Read-only   | No                 | No                                       | No                                                    |

The Future AGI backend enforces workspace read/write through
`User.get_workspace_role` and `User.can_write_to_workspace`
(`futureagi/accounts/models/user.py`) and `RolePermissions.WRITE_ACCESS_ROLES`
(`futureagi/tfc/constants/roles.py`).

## Where this is shown

The **Invite new users** and **Edit user** dialogs under **Settings > Users**
show these same summaries so admins know what each role allows before they
assign it (`frontend/src/pages/dashboard/settings/UserManagementV2/constant.js`).
