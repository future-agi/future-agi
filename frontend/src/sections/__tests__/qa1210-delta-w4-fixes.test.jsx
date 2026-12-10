import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import { hasEnabledCredits, hasPlatformWallet } from "../settings/BillingV2/useCentralBilling";
import { HOSTED_SANDBOX_DIMENSIONS } from "../settings/PricingV3/hostedSandboxPricing";
import { SandboxSdkSnippets } from "../omega/sandboxes/components/SandboxSdkModal";

describe("qa-1210 delta wave-4 frontend P0/P1 fixes", () => {
  it("shows platform credit wallet on Cloud when org has signup/card credits even before managed-models opt-in", () => {
    const cloudSummaryWithCredits = {
      enabled: false,
      billing_available: true,
      granted_usd: "20.00",
      available_usd: "20.00",
    };
    // Gateway-side managed-models flag stays false
    expect(hasEnabledCredits(cloudSummaryWithCredits)).toBe(false);
    // Cloud Billing wallet stays visible so user sees $20 balance, Add credits & Credit activity
    expect(hasPlatformWallet(cloudSummaryWithCredits, true)).toBe(true);
    // Self-hosted with managed models disabled stays hidden
    expect(hasPlatformWallet(cloudSummaryWithCredits, false)).toBe(false);
  });

  it("removes retired monthly free CPU/RAM claims from hostedSandboxPricing rate rows", () => {
    const cpuRow = HOSTED_SANDBOX_DIMENSIONS.find((r) => r.key === "cpu");
    const ramRow = HOSTED_SANDBOX_DIMENSIONS.find((r) => r.key === "ram");
    expect(cpuRow.allowanceDisplay).not.toMatch(/10 vCPU-h \/ mo free/i);
    expect(ramRow.allowanceDisplay).not.toMatch(/20 GiB-h \/ mo free/i);
  });

  it("uses omega_client and memory_mb (not broken from omega / memory_gb) in SandboxSdkSnippets", () => {
    render(<SandboxSdkSnippets />);
    expect(screen.getByText(/from omega_client import Sandbox/)).toBeTruthy();
    expect(screen.getByText(/memory_mb=4096/)).toBeTruthy();
    expect(screen.queryByText(/memory_gb=/)).toBeNull();
    expect(screen.queryByText(/from omega import Sandbox/)).toBeNull();
  });
});
