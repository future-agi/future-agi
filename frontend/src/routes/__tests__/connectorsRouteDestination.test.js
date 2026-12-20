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

  it("redirects legacy settings connector paths to Gateway Connectors behind the former RoleProtection gate", () => {
    const dashboardPath = path.resolve(
      CURRENT_DIR,
      "../sections/dashboard.jsx",
    );
    const source = fs.readFileSync(dashboardPath, "utf8");
    const falconIdx = source.indexOf('path: "falcon-ai-connectors"');
    const connectorsIdx = source.indexOf('path: "connectors"', falconIdx);
    expect(falconIdx).toBeGreaterThan(-1);
    expect(connectorsIdx).toBeGreaterThan(falconIdx);

    const endIdx = source.indexOf("];", connectorsIdx);
    expect(endIdx).toBeGreaterThan(connectorsIdx);

    const falconRouteSnippet = source.slice(falconIdx, connectorsIdx);
    const connectorsRouteSnippet = source.slice(connectorsIdx, endIdx);

    expect(source).toContain("function LegacyConnectorsRedirect()");
    expect(source).toContain("pathname: paths.dashboard.gateway.connectors");

    for (const routeSnippet of [falconRouteSnippet, connectorsRouteSnippet]) {
      expect(routeSnippet).toContain("<RoleProtection");
      expect(routeSnippet).toContain("<LegacyConnectorsRedirect />");
      expect(routeSnippet).not.toContain("FalconAIConnectorsPage");
      for (const role of [
        '"Owner"',
        '"Admin"',
        '"Member"',
        '"workspace_admin"',
        '"workspace_member"',
      ]) {
        expect(routeSnippet).toContain(role);
      }
      expect(routeSnippet).not.toContain('"Viewer"');
      expect(routeSnippet).not.toContain('"workspace_viewer"');
    }
  });
});
