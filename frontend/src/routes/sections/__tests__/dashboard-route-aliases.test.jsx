import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

const dashboardRoutesSource = fs.readFileSync(
  path.resolve(process.cwd(), "src/routes/sections/dashboard.jsx"),
  "utf8",
);

describe("dashboard route aliases", () => {
  it.each([
    ["keys", "keys"],
    ["evaluate", "evaluations"],
    ["evaluate/*", "evaluations"],
    ["knowledge-base", "knowledge"],
    ["knowledge-base/*", "knowledge"],
  ])("redirects the %s address to /dashboard/%s", (from, to) => {
    expect(dashboardRoutesSource.replace(/\s+/g, " ")).toContain(
      `path: "${from}", element: <Navigate to="/dashboard/${to}" replace />`,
    );
  });
});
