import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { paths } from "../paths";

const CURRENT_DIR = path.dirname(fileURLToPath(import.meta.url));

describe("Connectors navigation destination", () => {
  it("exposes paths.dashboard.gateway.connectors pointing to Gateway Connectors", () => {
    expect(paths.dashboard.gateway.connectors).toBe(
      "/dashboard/gateway/connectors",
    );
  });

  it("routes Agent Evaluator Manage connectors action to Gateway Connectors", () => {
    const modelSelectorPath = path.resolve(
      CURRENT_DIR,
      "../../sections/evals/components/ModelSelector.jsx",
    );
    const source = fs.readFileSync(modelSelectorPath, "utf8");
    const manageIdx = source.indexOf("Manage connectors");
    expect(manageIdx).toBeGreaterThan(-1);
    const snippet = source.slice(Math.max(0, manageIdx - 550), manageIdx + 80);
    expect(snippet).toContain("paths.dashboard.gateway.connectors");
    expect(snippet).not.toContain("falconAIConnectors");
  });

  it("redirects legacy settings connectors routes to /dashboard/gateway/connectors", () => {
    const dashboardPath = path.resolve(
      CURRENT_DIR,
      "../sections/dashboard.jsx",
    );
    const source = fs.readFileSync(dashboardPath, "utf8");
    const idx = source.indexOf('path: "falcon-ai-connectors"');
    expect(idx).toBeGreaterThan(-1);
    const snippet = source.slice(idx, idx + 320);
    expect(snippet).toContain('to="/dashboard/gateway/connectors"');
    expect(snippet).toContain('path: "connectors"');
    expect(snippet).not.toContain("FalconAIConnectorsPage");
  });
});
