import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

const dashboardRoutesSource = fs.readFileSync(
  path.resolve(process.cwd(), "src/routes/sections/dashboard.jsx"),
  "utf8"
);

describe("dashboard non-billing route aliases", () => {
  it("redirects legacy settings/keys to /dashboard/keys", () => {
    expect(dashboardRoutesSource).toMatch(
      /path:\s*"keys",\s*element:\s*<Navigate to="\/dashboard\/keys" replace \/>/
    );
  });

  it("redirects legacy settings/sandboxes to /dashboard/settings/profile-settings", () => {
    expect(dashboardRoutesSource).toMatch(
      /path:\s*"sandboxes",\s*element:\s*<Navigate to="\/dashboard\/settings\/profile-settings" replace \/>/
    );
  });

  it("redirects /dashboard/knowledge-base to /dashboard/knowledge", () => {
    expect(dashboardRoutesSource).toMatch(
      /path:\s*"knowledge-base",\s*element:\s*<Navigate to="\/dashboard\/knowledge" replace \/>/
    );
  });

  it("redirects /dashboard/evaluate to /dashboard/evaluations", () => {
    expect(dashboardRoutesSource).toMatch(
      /path:\s*"evaluate",\s*element:\s*<Navigate to="\/dashboard\/evaluations" replace \/>/
    );
  });
});
