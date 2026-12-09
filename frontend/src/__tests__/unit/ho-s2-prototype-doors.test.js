// 77ab29eed4 serves Leaderboards in real builds. Audit uses its launch
// capability, while preserving workspace-admin protection on its route.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

const read = (file) =>
  readFileSync(resolve(process.cwd(), "src", file), "utf8");
const nav = read("layouts/dashboard/config-navigation.jsx");
const routes = read("routes/sections/dashboard.jsx");
const STATIC_GATE =
  /const PROTOTYPE_BUILD =\s*import\.meta\.env\.VITE_ENVIRONMENT === "local" &&\s*import\.meta\.env\.VITE_PROTOTYPE_MODE === "true";/;

describe("prototype-only doors", () => {
  it("the nav and the routes hold the one static prototype expression", () => {
    expect(nav).toMatch(STATIC_GATE);
    expect(routes).toMatch(STATIC_GATE);
  });

  it("the Leaderboards nav entry is available in real builds", () => {
    expect(nav).toMatch(
      /\{\s*title: "Leaderboards",\s*path: `\$\{paths.dashboard.develop\}\/leaderboards`,/,
    );
    expect(nav).not.toMatch(
      /\.\.\.\(PROTOTYPE_BUILD\s*\?\s*\[\s*\{\s*title: "Leaderboards",/,
    );
    expect(nav.match(/title: "Leaderboards"/g)).toHaveLength(1);
  });

  it("the Audit log entry follows its launch capability in real builds", () => {
    expect(nav).toMatch(
      /\.\.\.\(isSurfaceShown\("dataset\.audit"\)\s*\?\s*\[\s*\{\s*title: "Audit log",/,
    );
    expect(nav.match(/title: "Audit log"/g)).toHaveLength(1);
  });

  it("loads Leaderboards in real builds and keeps audit protected", () => {
    expect(routes).toMatch(
      /const Leaderboards = lazyWithRetry\(\s*\(\) => import\("src\/pages\/dashboard\/Develop\/Leaderboards"\),?\s*\);/,
    );
    expect(routes).toMatch(
      /const WorkspaceAuditLog = lazyWithRetry\(\s*\(\) =>\s*import\(\s*"src\/pages\/dashboard\/settings\/WorkspaceSettings\/WorkspaceAuditLog"\s*,?\s*\),?\s*\);/,
    );
    expect(routes).toMatch(
      /\.\.\.\(Leaderboards\s*\?\s*\[\s*\{ path: "leaderboards", element: <Leaderboards \/> \}/,
    );
    expect(routes).toMatch(
      /\.\.\.\(WorkspaceAuditLog\s*\?\s*\[\s*\{\s*path: "audit-log",\s*element: \(\s*<WorkspaceRoleProtection\s*allowedRoles=\{\["workspace_admin"\]\}\s*>\s*<WorkspaceAuditLog \/>/,
    );
    expect(
      routes.match(/import\("src\/pages\/dashboard\/Develop\/Leaderboards"\)/g),
    ).toHaveLength(1);
  });
});
