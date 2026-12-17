import React from "react";
import { screen } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import AppLogo from "src/sections/gateway/connectors/components/AppLogo";
import { BUILT_IN_CHECKS } from "src/sections/gateway/guardrails/catalog/builtin-checks";
import { AutoRoutingSection } from "src/sections/gateway/logs/RequestRoutingDetails";

import AccountPoolHealthStrip from "../AccountPoolHealthStrip";
import ByokOverviewStrip from "../ByokOverviewStrip";

const SRC_ROOT = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "../../../..",
);

describe("Gateway providers, connectors, guardrails, and logs DS alignment", () => {
  it("renders ByokOverviewStrip with sentence-case labels and neutral quick-connect cards", () => {
    render(
      <ByokOverviewStrip
        rows={[]}
        existingProviders={{}}
        canEdit
        onQuickConnect={vi.fn()}
      />,
    );

    expect(screen.getByText("Connected providers")).toBeInTheDocument();
    expect(screen.getByText("Available models")).toBeInTheDocument();

    const card = screen.getByTestId("quick-connect-openai");
    expect(window.getComputedStyle(card).boxShadow).toBe("");

    const stripSrc = readFileSync(
      resolve(SRC_ROOT, "sections/gateway/providers/ByokOverviewStrip.jsx"),
      "utf8",
    );
    expect(stripSrc).not.toMatch(/fontSize\s*:\s*(?:11\.5|12\.5|13\.5|20)\b/);
    expect(stripSrc).not.toMatch(/boxShadow:/);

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

  it("caps AccountPoolHealthStrip KPI metrics at semibold (<= 600)", () => {
    render(
      <AccountPoolHealthStrip
        health={{
          active_accounts: 2,
          cooling_accounts: 0,
          total_accounts: 2,
          headroom_pct: 90,
          total_failovers: 0,
          cache_hit_rate_pct: 75,
        }}
        models={[]}
      />,
    );

    for (const id of [
      "pool-health-total",
      "pool-health-headroom",
      "pool-health-cache-hit",
    ]) {
      const weight = Number.parseInt(
        window.getComputedStyle(screen.getByTestId(id)).fontWeight || "600",
        10,
      );
      expect(weight).toBeLessThanOrEqual(600);
    }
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
    expect(routingSrc).not.toMatch(/fontSize\s*:\s*["\x27]0\.8rem["\x27]/);
  });
});
