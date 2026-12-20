import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it, expect } from "vitest";
import { GOALS_LIST } from "src/sections/auth/jwt/constants";

const currentDir = path.dirname(fileURLToPath(import.meta.url));

describe("Settings routes and onboarding goals", () => {
  it("routes settings ai-providers, integrations, and developer directly without GatewayGuard", () => {
    const dashboardRoutesPath = path.resolve(
      currentDir,
      "../../../../routes/sections/dashboard.jsx",
    );
    const source = fs.readFileSync(dashboardRoutesPath, "utf-8");

    expect(source).toMatch(/path:\s*"ai-providers"[\s\S]*?<AIProviders\s*\/>/);
    expect(source).toMatch(
      /path:\s*"integrations"[\s\S]*?<IntegrationsPage\s*\/>/,
    );
    expect(source).toMatch(
      /path:\s*"developer"[\s\S]*?<DeveloperSettingsPage\s*\/>/,
    );

    // Ensure none of the three organization settings routes redirect into /dashboard/gateway/*
    expect(source).not.toMatch(
      /path:\s*"ai-providers"[\s\S]{0,200}Navigate\s+to="\/dashboard\/gateway/,
    );
    expect(source).not.toMatch(
      /path:\s*"integrations"[\s\S]{0,200}Navigate\s+to="\/dashboard\/gateway/,
    );
    expect(source).not.toMatch(
      /path:\s*"developer"[\s\S]{0,200}Navigate\s+to="\/dashboard\/gateway/,
    );
  });

  it("includes AI Gateway and hosted agents/sandboxes goals in onboarding", () => {
    const ids = GOALS_LIST.map((goal) => goal.id);
    expect(ids).toContain("route_ai_gateway");
    expect(ids).toContain("build_deploy_agents");
  });

  it("uses accurate observability CTA copy in Get Started observability step", () => {
    const observeStepPath = path.resolve(
      currentDir,
      "../../../../sections/get-started/setup-steps/InitialSetupOptions/SetupObsabilityInApplication.jsx",
    );
    const source = fs.readFileSync(observeStepPath, "utf-8");
    expect(source).toContain('buttonTitle="Start observing"');
    expect(source).not.toContain('buttonTitle="Start experimenting"');
  });
});
