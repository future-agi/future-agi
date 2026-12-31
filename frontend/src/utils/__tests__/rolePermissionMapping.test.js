// The web app's role tables against the server's own role lists
// (futureagi/tfc/constants/roles.py), read from their source so the two
// cannot drift without this test failing.
import { readFileSync } from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

import {
  PERMISSIONS,
  READ_ONLY_ROLES,
  ROLES,
  RolePermission,
  RoutesName,
  showRoleSpecific,
} from "../rolePermissionMapping";

const source = readFileSync(
  path.resolve(process.cwd(), "../futureagi/tfc/constants/roles.py"),
  "utf8",
);

// Each OrganizationRoles member and the text it stores and sends.
const roleText = Object.fromEntries(
  [...source.matchAll(/^ {4}(\w+) = "(\w+)", "/gm)].map(([, name, text]) => [
    name,
    text,
  ]),
);

// The texts of one RolePermissions list; commented-out rows are not in it.
function serverRoles(list) {
  const rows = new RegExp(`${list} = \\[([\\s\\S]*?)\\n {4}\\]`).exec(source);
  if (!rows) throw new Error(`${list} not found`);
  return [...rows[1].matchAll(/^ {8}OrganizationRoles\.(\w+),$/gm)].map(
    ([, name]) => roleText[name],
  );
}

const sorted = (roles) => [...roles].sort();
const tables = [
  ...Object.values(RolePermission).flatMap((area) => Object.values(area)),
  ...Object.values(showRoleSpecific),
];

describe("web app roles against the server's", () => {
  it("knows every role the server can send", () => {
    expect(sorted(Object.values(ROLES))).toEqual(
      sorted(Object.values(roleText)),
    );
  });

  it("holds as read-only the roles the server lets read but not write", () => {
    const writers = serverRoles("WRITE_ACCESS_ROLES");
    const readers = serverRoles("READ_ACCESS_ROLES");
    expect(writers).not.toHaveLength(0);
    expect(sorted(READ_ONLY_ROLES)).toEqual(
      sorted(readers.filter((role) => !writers.includes(role))),
    );
  });

  it("answers every permission for an Operator as for a Viewer", () => {
    expect(tables.length).toBeGreaterThan(0);
    for (const grants of tables) {
      expect(grants).toHaveProperty(ROLES.OPERATOR, grants[ROLES.VIEWER]);
      expect(grants).toHaveProperty(
        ROLES.WORKSPACE_OPERATOR,
        grants[ROLES.WORKSPACE_VIEWER],
      );
    }
  });

  it("lets an Operator read, and write or run nothing outside Omega Console", () => {
    for (const role of [ROLES.OPERATOR, ROLES.WORKSPACE_OPERATOR]) {
      expect(RolePermission.DATASETS[PERMISSIONS.READ][role]).toBe(true);
      expect(RolePermission.DATASETS[PERMISSIONS.UPDATE][role]).toBe(false);
      expect(
        RolePermission.SIMULATION_AGENT[PERMISSIONS.RUN_SIMULATION_TEST][role],
      ).toBe(false);
      expect(showRoleSpecific[RoutesName.profile][role]).toBe(true);
      expect(showRoleSpecific[RoutesName.members][role]).toBe(false);
    }
  });
});
