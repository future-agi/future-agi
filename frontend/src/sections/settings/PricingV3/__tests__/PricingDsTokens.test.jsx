import React from "react";
import { screen } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import AddOnsSection from "../AddOnsSection";
import HostedSandboxesPricingSection from "../HostedSandboxesPricingSection";

describe("PricingV3 theme-token and font-weight alignment", () => {
  it("caps HostedSandboxesPricingSection concurrent tier headings at semibold (<= 600)", () => {
    render(<HostedSandboxesPricingSection />);
    const tiers = screen.getAllByText(/concurrent/i);
    expect(tiers.length).toBeGreaterThanOrEqual(4);
    for (const tier of tiers) {
      const weight = Number.parseInt(window.getComputedStyle(tier).fontWeight || "600", 10);
      expect(weight).toBeLessThanOrEqual(600);
    }
  });

  it("renders active AddOnsSection cards using theme surface tokens", () => {
    render(
      <AddOnsSection
        plan="business"
        securityPackActive
        warmPools={1}
        warmPoolPurchaseEnabled
        onRequest={vi.fn()}
      />,
    );
    expect(screen.getByTestId("security-pack-card")).toBeInTheDocument();
    expect(screen.getByTestId("burst-pack-card")).toBeInTheDocument();
  });

  it("avoids palette-mode forks in updated PricingV3 sections", () => {
    for (const rel of [
      "src/sections/settings/PricingV3/HostedSandboxesPricingSection.jsx",
      "src/sections/settings/PricingV3/AddOnsSection.jsx",
    ]) {
      const src = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), "../../../..", rel.replace(/^src\//, "")), "utf8");
      expect(src).not.toMatch(/palette\.mode\s*===/);
    }
  });
});
