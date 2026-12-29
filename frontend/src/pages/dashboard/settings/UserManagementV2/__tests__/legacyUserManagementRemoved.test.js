import { existsSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

const SETTINGS_DIR = resolve(process.cwd(), "src/pages/dashboard/settings");

const REMOVED_LEGACY_FILES = [
  "UserManagement.jsx",
  "UsersTable.jsx",
  "UsersNoData.jsx",
  "InvitationsTable.jsx",
  "CreateUserModal.jsx",
  "ConfirmDeleteUsers.jsx",
  "ConfirmDeleteInvitations.jsx",
];

describe("legacy User Management UI removal", () => {
  it.each(REMOVED_LEGACY_FILES)("keeps unused legacy %s removed", (file) => {
    expect(existsSync(resolve(SETTINGS_DIR, file))).toBe(false);
  });

  it("preserves current Members and Invites UI under UserManagementV2", () => {
    expect(
      existsSync(resolve(SETTINGS_DIR, "UserManagementV2/UserManagementV2.jsx")),
    ).toBe(true);
    expect(
      existsSync(
        resolve(SETTINGS_DIR, "UserManagementV2/invite-links/index.js"),
      ),
    ).toBe(true);
  });
});
