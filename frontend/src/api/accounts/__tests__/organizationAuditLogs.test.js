import { describe, expect, it, vi } from "vitest";

import { formatOrgAuditDetails } from "../organizationAuditLogs";

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

// Entries as GET /accounts/organization/audit-logs/ sends them
// (futureagi/accounts/views/audit_log_views.py, pinned by
// accounts/tests/test_organization_audit_log_names.py). `changes` is what each
// writer stores: accounts/views/rbac_views.py, services/member_role_service.py,
// models/organization_invite.py and signals/membership_signals.py.
const SUPPORT = "7d1c5b1e-0f0a-4a53-9a51-3d5a3a9f0001";
const SALES = "7d1c5b1e-0f0a-4a53-9a51-3d5a3a9f0002";
const GONE = "7d1c5b1e-0f0a-4a53-9a51-3d5a3a9f0003";

const entry = (action, changes, extra = {}) => ({
  id: "evt",
  actor_id: "u-1",
  actor_email: "admin@example.com",
  action,
  scope: "organization",
  target_id: "u-2",
  target_email: null,
  workspace_names: {},
  changes,
  metadata: {},
  created_at: "2026-12-12T08:00:00Z",
  ...extra,
});

const lines = (row) =>
  formatOrgAuditDetails(row).map(({ label, value }) => `${label}: ${value}`);

describe("Details of an organization audit entry", () => {
  it("names the workspaces an invite gives and the role in each", () => {
    expect(
      lines(
        entry(
          "member.invited",
          {
            email: "invitee@example.com",
            level: 3,
            workspace_access: [
              { workspace_id: SUPPORT, level: 8 },
              { workspace_id: SALES }, // `level` is optional.
              { workspace_id: GONE, level: 1 },
            ],
          },
          { workspace_names: { [SUPPORT]: "Support EU", [SALES]: "Sales" } },
        ),
      ),
    ).toEqual([
      "Email: invitee@example.com",
      "Access level: Member",
      `Workspace access: Support EU (Admin), Sales, ${GONE} (Viewer)`,
    ]);
  });

  it("names an organization or a workspace role change by its roles, and the person", () => {
    expect(
      lines(
        entry(
          "member.role_updated",
          {
            org_level: { old: 3, new: 8 },
            ws_level: { old: null, new: 2 },
          },
          { target_email: "changed@example.com" },
        ),
      ),
    ).toEqual([
      "Member email: changed@example.com",
      "Organization role: Member → Admin",
      "Workspace role: None → Operator",
    ]);
    expect(
      lines(
        entry(
          "workspace_member.role_updated",
          { workspace_id: SUPPORT, ws_level: { old: 15, new: 1 } },
          { workspace_names: { [SUPPORT]: "Support EU" } },
        ),
      ),
    ).toEqual(["Workspace: Support EU", "Workspace role: Owner → Viewer"]);
  });

  it("names the workspaces a member was removed from", () => {
    expect(
      lines(
        entry(
          "workspace_member.removed",
          { workspace_ids: [SUPPORT, GONE] },
          { workspace_names: { [SUPPORT]: "Support EU" } },
        ),
      ),
    ).toEqual([`Workspaces: Support EU, ${GONE}`]);
  });

  it("names the person of a resent invite, stored with it or read by the server", () => {
    expect(
      lines(
        entry(
          "invite.resent",
          { email: "resent@example.com" },
          { target_email: "resent@example.com" },
        ),
      ),
    ).toEqual(["Email: resent@example.com"]);
    // As v1.68.0 stored it: no changes at all.
    expect(
      lines(entry("invite.resent", {}, { target_email: "resent@example.com" })),
    ).toEqual(["Member email: resent@example.com"]);
    // Its invite no longer exists, so nothing names it.
    expect(lines(entry("invite.resent", {}))).toEqual([]);
  });

  it("keeps a level it does not know, numbers that are not roles, and entries of an older server", () => {
    const row = entry("member.reactivated", {
      role: "Admin",
      level: 10,
      count: 3,
    });
    delete row.workspace_names;
    delete row.target_email;
    expect(lines(row)).toEqual(["Role: Admin", "Access level: 10", "Count: 3"]);
    expect(
      lines(entry("workspace_member.added", { workspace_id: SUPPORT })),
    ).toEqual([`Workspace ID: ${SUPPORT}`]);
  });

  it("never prints an object as [object Object]", () => {
    const [line] = lines(entry("api_key.created", { limits: [{ rpm: 5 }] }));
    expect(line).toBe('Limits: {"rpm":5}');
  });
});
