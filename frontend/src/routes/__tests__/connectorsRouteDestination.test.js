import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { paths } from "../paths";

const CURRENT_DIR = path.dirname(fileURLToPath(import.meta.url));

describe("Connectors navigation destination", () => {
  it("exposes paths.dashboard.settings.falconAIConnectors pointing to Settings Connectors", () => {
    expect(paths.dashboard.settings.falconAIConnectors).toBe(
      "/dashboard/settings/connectors",
    );
  });

  it("exposes paths.dashboard.gateway.connectors pointing to Gateway Connectors", () => {
    expect(paths.dashboard.gateway.connectors).toBe(
      "/dashboard/gateway/connectors",
    );
  });

  it("routes Agent Evaluator and Falcon Manage connectors actions to Gateway Connectors", () => {
    const modelSelectorPath = path.resolve(
      CURRENT_DIR,
      "../../sections/evals/components/ModelSelector.jsx",
    );
    const modelSource = fs.readFileSync(modelSelectorPath, "utf8");
    const manageIdx = modelSource.indexOf("Manage connectors");
    expect(manageIdx).toBeGreaterThan(-1);
    const modelSnippet = modelSource.slice(
      Math.max(0, manageIdx - 550),
      manageIdx + 80,
    );
    expect(modelSnippet).toContain("paths.dashboard.gateway.connectors");

    const chatInputPath = path.resolve(
      CURRENT_DIR,
      "../../sections/falcon-ai/components/ChatInput.jsx",
    );
    const chatSource = fs.readFileSync(chatInputPath, "utf8");
    const chatIdx = chatSource.indexOf("Manage connectors");
    expect(chatIdx).toBeGreaterThan(-1);
    const chatSnippet = chatSource.slice(
      Math.max(0, chatIdx - 550),
      chatIdx + 80,
    );
    expect(chatSnippet).toContain("paths.dashboard.gateway.connectors");
  });

  it("mounts FalconAIConnectorsPage at /dashboard/settings/connectors and redirects legacy falcon-ai-connectors", () => {
    const dashboardPath = path.resolve(
      CURRENT_DIR,
      "../sections/dashboard.jsx",
    );
    const source = fs.readFileSync(dashboardPath, "utf8");
    const idx = source.indexOf('path: "falcon-ai-connectors"');
    expect(idx).toBeGreaterThan(-1);
    const snippet = source.slice(idx, idx + 450);
    expect(snippet).toContain('to="/dashboard/settings/connectors"');
    expect(snippet).toContain('path: "connectors"');
    expect(snippet).toContain("FalconAIConnectorsPage");
  });
});
