import React from "react";
import { screen } from "@testing-library/react";
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import AppLogo from "src/sections/gateway/connectors/components/AppLogo";
import PopularConnectorsStrip, {
  MarketplaceMetricsStrip,
} from "src/sections/gateway/connectors/components/PopularConnectorsStrip";
import { BUILT_IN_CHECKS } from "src/sections/gateway/guardrails/catalog/builtin-checks";
import { AutoRoutingSection } from "src/sections/gateway/logs/RequestRoutingDetails";
import { gatewayRailGroups } from "src/sections/gateway/shell/gateway-rail";

import ByokOverviewStrip from "../ByokOverviewStrip";

const SRC_ROOT = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "../../../..",
);

describe("Gateway providers, connectors, guardrails, and logs DS alignment", () => {
  it("renders ByokOverviewStrip with sentence-case labels, DS status tokens, and neutral quick-connect cards", () => {
    render(
      <ByokOverviewStrip
        rows={[]}
        existingProviders={{}}
        canEdit
        onQuickConnect={vi.fn()}
      />,
    );

    // Empty state only: a flat list of popular providers, no KPI cards.
    expect(screen.queryByText("Connected providers")).toBeNull();
    expect(screen.getByText("Popular providers")).toBeInTheDocument();

    const card = screen.getByTestId("quick-connect-openai");
    expect(window.getComputedStyle(card).boxShadow).toBe("");

    const stripSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/providers/ByokOverviewStrip.jsx"),
      "utf8",
    );
    expect(stripSrc).not.toMatch(/fontSize\s*:\s*(?:11\.5|12\.5|13\.5|20)\b/);
    expect(stripSrc).not.toMatch(/boxShadow:/);
    expect(stripSrc).not.toMatch(/\bisDark\s*\?/);
    expect(stripSrc).not.toMatch(/\balpha\(/);
    expect(stripSrc).not.toMatch(
      /\b(?:gap|px|py)\s*:\s*(?:0\.15|0\.2|0\.4|0\.6|0\.85|1\.15)\b/,
    );
    expect(stripSrc).not.toMatch(/fontSize\s*:/);

    const mgmtSrc = readFileSync(
      resolve(
        SRC_ROOT,
        "sections/gateway/providers/ProviderManagementSection.jsx",
      ),
      "utf8",
    );
    expect(mgmtSrc).not.toMatch(
      /color="primary\.main"\s+fontWeight=\{600\}\s+data-testid="providers-to-accounts-link"/,
    );
  });

  it("removes the dead unused AccountPoolHealthStrip module", () => {
    expect(
      existsSync(
        resolve(
          SRC_ROOT,
          "sections/gateway/providers/AccountPoolHealthStrip.jsx",
        ),
      ),
    ).toBe(false);
  });

  it("renders PopularConnectorsStrip and MarketplaceMetricsStrip with neutral DS tokens and standard spacing", () => {
    render(
      <>
        <MarketplaceMetricsStrip
          totalApps={12}
          uniqueApps={10}
          connectableApps={8}
          connectionMethods={12}
          readyConnectionMethods={8}
          verifiedCount={5}
          totalTools={42}
          connectedCount={2}
        />
        <PopularConnectorsStrip
          apps={[
            { id: "github", name: "GitHub", ee_category: "dev", tool_count: 8 },
            { id: "slack", name: "Slack", ee_category: "chat", tool_count: 5 },
            {
              id: "linear",
              name: "Linear",
              ee_category: "pm",
              tool_count: 4,
            },
          ]}
          readinessByApp={new Map()}
          onOpen={vi.fn()}
        />
      </>,
    );

    expect(screen.getByTestId("connectors-metrics-strip")).toHaveTextContent(
      "2 connected",
    );
    expect(screen.getByTestId("popular-connectors-strip")).toHaveTextContent(
      "Popular enterprise apps",
    );

    const popularSrc = readFileSync(
      resolve(
        SRC_ROOT,
        "sections/gateway/connectors/components/PopularConnectorsStrip.jsx",
      ),
      "utf8",
    );
    expect(popularSrc).not.toMatch(
      /tone\s*:\s*["'](?:primary|info|secondary)["']/,
    );
    expect(popularSrc).not.toMatch(/\balpha\(/);
    expect(popularSrc).not.toMatch(/\b(?:gap|p|px)\s*:\s*(?:0\.625|1\.125)\b/);
    expect(popularSrc).not.toMatch(/color:\s*["']primary\.main["']/);
  });

  it("renders AppLogo fallback initials with neutral tokens rather than decorative category tones", () => {
    const { container } = render(
      <AppLogo
        app={{
          id: "unlisted-vault-app",
          name: "Vault Check",
          ee_category: "security",
        }}
      />,
    );

    expect(screen.getByText("VC")).toBeInTheDocument();
    const logoSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/connectors/components/AppLogo.jsx"),
      "utf8",
    );
    expect(logoSrc).not.toMatch(/CATEGORY_TONES/);
    expect(container.firstChild).toBeTruthy();
  });

  it("enforces sentence-case navigation/tab titles, non-destructive stop styling, DS type scale, and non-clipping metric strip cards", () => {
    const railItems = gatewayRailGroups({ integrations: true }).flatMap(
      (g) => g.items,
    );
    expect(railItems.some((item) => item.title === "Connected accounts")).toBe(
      true,
    );
    expect(railItems.some((item) => item.title === "Connected Accounts")).toBe(
      false,
    );

    const integrationsSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/connectors/IntegrationsSection.jsx"),
      "utf8",
    );
    expect(integrationsSrc).toContain("MCP servers & bundles");
    expect(integrationsSrc).toContain("Try a tool");
    expect(integrationsSrc).toContain("Security & approvals");
    expect(integrationsSrc).toContain("Analytics & tool calls");
    expect(integrationsSrc).not.toMatch(
      /MCP Servers & Bundles|Try a Tool|Security & Approvals|Analytics & Tool Calls/,
    );

    const connectedAccountsSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/providers/ConnectedAccountsPage.jsx"),
      "utf8",
    );
    expect(connectedAccountsSrc).toContain('title="Connected accounts"');
    expect(connectedAccountsSrc).not.toContain('title="Connected Accounts"');
    expect(connectedAccountsSrc).not.toMatch(
      /color="primary\.main"\s+fontWeight=\{600\}\s+data-testid="accounts-to-providers-link"/,
    );

    const tryItSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/models/detail/ModelTryIt.jsx"),
      "utf8",
    );
    expect(tryItSrc).not.toMatch(
      /variant="contained"\s+color="error"\s+onClick=\{stopAll\}\s+data-testid="try-stop-btn"/,
    );

    const attemptsSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/logs/attempts/AttemptsTimeline.jsx"),
      "utf8",
    );
    expect(attemptsSrc).not.toMatch(/fontSize\s*:\s*["']0\.8rem["']/);

    const batchSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/settings/batch/BatchJobsTab.jsx"),
      "utf8",
    );
    expect(batchSrc).not.toMatch(/fontSize\s*:\s*["']0\.7rem["']/);

    const expStripSrc = readFileSync(
      resolve(
        SRC_ROOT,
        "sections/develop-detail/ExperimentTab/ExperimentMetricStrip.jsx",
      ),
      "utf8",
    );
    const expChartPanelSrc = readFileSync(
      resolve(
        SRC_ROOT,
        "sections/develop-detail/ExperimentTab/ExperimentChartPanel.jsx",
      ),
      "utf8",
    );
    expect(expChartPanelSrc).toContain("minHeight: 188");
    expect(expChartPanelSrc).not.toMatch(/\bheight\s*:\s*188\b/);
    expect(expStripSrc).not.toMatch(
      /(?:borderColor|color)\s*:\s*(?:active|value === m\.id)\s*\?\s*["']primary\.main["']/,
    );
  });

  it("documents UTF-8 byte length limits in input-validation and enforces clean tokens across AddCheckDialog & RequestRoutingDetails", () => {
    const inputCheck = BUILT_IN_CHECKS.find(
      (c) => c.name === "input-validation",
    );
    expect(inputCheck?.description).toContain("UTF-8 byte length limits");
    expect(inputCheck?.description).not.toContain("character length limits");

    const addCheckSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/guardrails/rules/AddCheckDialog.jsx"),
      "utf8",
    );
    expect(addCheckSrc).not.toMatch(/fontSize\s*:\s*\d+\.5\b/);
    expect(addCheckSrc).not.toMatch(/boxShadow:/);
    expect(addCheckSrc).not.toMatch(/translateX\(2px\)/);

    render(
      <AutoRoutingSection
        log={{
          model: "gpt-4o-mini",
          metadata: {
            auto_model: "gpt-4o-mini",
            candidates: [{ provider: "openai", model: "gpt-4o-mini" }],
          },
        }}
      />,
    );
    expect(screen.getAllByText("gpt-4o-mini").length).toBeGreaterThan(0);

    const routingSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/logs/RequestRoutingDetails.jsx"),
      "utf8",
    );
    expect(routingSrc).not.toMatch(/fontSize\s*:\s*["']0\.8rem["']/);
  });
});
