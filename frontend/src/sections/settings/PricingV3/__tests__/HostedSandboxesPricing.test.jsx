import React from "react";
import { describe, it, expect } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import HostedSandboxesPricingSection from "../HostedSandboxesPricingSection";
import hostedSandboxPricingSource from "../hostedSandboxPricing.js?raw";
import * as hostedSandboxPricing from "../hostedSandboxPricing";
import {
  DEPLOYMENT_AND_STATE_RATES,
  HOSTED_SANDBOX_COPY,
  HOSTED_SANDBOX_DIMENSIONS,
  HOSTED_SANDBOX_PLANS,
  HOSTED_SANDBOX_PLAN_LIST,
  HOSTED_SANDBOX_RATES,
  SANDBOX_GPU_TIERS,
  UNIFIED_PLANS,
  SECURITY_PACK_ADDON,
  calculateHostedSandboxCost,
  estimateMonthlySpend,
  estimateSandboxSizeHourlyUsd,
  getEgressFreeGbForPlan,
} from "../hostedSandboxPricing";

describe("Unified Master Pricing V2 constants", () => {
  it("never names an Omega 2.x version (Omega is 1.x)", () => {
    expect(hostedSandboxPricingSource).not.toMatch(/Omega\s*2(\.\d+)?/i);
    expect(JSON.stringify(hostedSandboxPricing)).not.toMatch(/Omega\s*2/i);
    expect(HOSTED_SANDBOX_COPY.sectionDescription).toContain(
      "across Future AGI & Omega surfaces",
    );
  });

  it("defines the 4-plan ladder, active-only compute rates, 9 GPU tiers, Gateway/MCP & Living Memory rates", () => {
    expect(HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour).toBe(0.0014);
    expect(HOSTED_SANDBOX_RATES.cpuUsdPerVcpuSecond).toBe(0.00000039);
    expect(HOSTED_SANDBOX_RATES.ramUsdPerGibHour).toBe(0.0011);
    expect(HOSTED_SANDBOX_RATES.ramUsdPerGibSecond).toBe(0.00000031);
    expect(HOSTED_SANDBOX_RATES.egressUsdPerGb).toBe(0.09);
    expect(HOSTED_SANDBOX_RATES.egressFreeGbDev).toBe(1);
    expect(HOSTED_SANDBOX_RATES.egressFreeGbTeam).toBe(10);
    expect(HOSTED_SANDBOX_RATES.egressFreeGbBusiness).toBe(100);
    expect(HOSTED_SANDBOX_RATES.egressFreeGbPerMonth).toEqual({
      developer: 1,
      team: 10,
      business: 100,
    });
    expect(Object.isFrozen(HOSTED_SANDBOX_RATES.egressFreeGbPerMonth)).toBe(
      true,
    );
    expect(HOSTED_SANDBOX_RATES.storageUsdPerGbMonth).toBe(0.1);
    expect(HOSTED_SANDBOX_RATES.storageFreeGb).toBe(5);
    expect(HOSTED_SANDBOX_RATES.snapshotUsdPerGbMonth).toBe(0.03);
    expect(HOSTED_SANDBOX_RATES.snapshotFreeGb).toBe(5);
    expect(HOSTED_SANDBOX_RATES.idlePausedUsdPerHour).toBe(0);
    expect(HOSTED_SANDBOX_RATES.referenceContainerHourUsd).toBe(0.0072);

    expect(HOSTED_SANDBOX_PLAN_LIST.map((p) => p.key)).toEqual([
      "developer",
      "team",
      "business",
      "enterprise",
    ]);

    expect(UNIFIED_PLANS.developer).toMatchObject({
      monthlyMinUsd: 0,
      maxSessionHours: 1,
      maxConcurrentSandboxes: 20,
      maxConcurrentGpus: 1,
      traceRetentionDays: 14,
    });
    expect(UNIFIED_PLANS.team).toMatchObject({
      monthlyMinUsd: 29,
      annualMonthlyEquivUsd: 26,
      annualTotalUsd: 312,
      maxSessionHours: 8,
      maxConcurrentSandboxes: 100,
      burstConcurrentSandboxes: 250,
      maxConcurrentGpus: 8,
      traceRetentionDays: 30,
    });
    expect(UNIFIED_PLANS.business).toMatchObject({
      monthlyMinUsd: 150,
      annualMonthlyEquivUsd: 135,
      annualTotalUsd: 1620,
      maxSessionHours: 24,
      maxConcurrentSandboxes: 1000,
      burstConcurrentSandboxes: 2500,
      maxConcurrentGpus: 32,
      traceRetentionDays: 90,
    });
    expect(UNIFIED_PLANS.enterprise).toMatchObject({
      annualTotalUsd: 30000,
      priceLabel: "Custom",
      annualPriceLabel: "Custom",
      maxConcurrentSandboxes: 10000,
      traceRetentionDays: 365,
    });
    expect(UNIFIED_PLANS.enterprise.billingNote).not.toMatch(
      /30,?000|30K\/yr/i,
    );
    expect(SECURITY_PACK_ADDON.monthlyFeeUsd).toBe(250);

    expect(HOSTED_SANDBOX_DIMENSIONS).toHaveLength(6);
    expect(SANDBOX_GPU_TIERS).toHaveLength(9);
    expect(
      SANDBOX_GPU_TIERS.map((g) => [
        g.id,
        g.usdPerGpuHour,
        g.modalReferenceUsdPerGpuHour,
      ]),
    ).toEqual([
      ["t4", 0.5, 0.54],
      ["l4", 0.69, 0.74],
      ["a10g", 0.92, 0.99],
      ["l40s", 1.79, 1.99],
      ["a100_40gb", 1.99, 2.19],
      ["a100_80gb", 2.49, 2.69],
      ["h100", 3.49, 4.29],
      ["h200", 4.29, 4.99],
      ["b200", 6.49, 7.49],
    ]);
    expect(DEPLOYMENT_AND_STATE_RATES.managedMemoryUsdPerGbMonth).toBe(0.15);
    expect(DEPLOYMENT_AND_STATE_RATES.managedMemoryRecallUsd).toBe(0);
    expect(DEPLOYMENT_AND_STATE_RATES.mcpByoUsdPer1kCalls).toBe(0.24);
    expect(DEPLOYMENT_AND_STATE_RATES.mcpManagedOauthUsdPer1kCalls).toBe(1.5);
    expect(DEPLOYMENT_AND_STATE_RATES.gatewayByokMarkupPct).toBe(0);
    expect(DEPLOYMENT_AND_STATE_RATES.gatewayRequestFeeUsd).toBe(0);
    expect(Object.isFrozen(HOSTED_SANDBOX_RATES)).toBe(true);
    expect(Object.isFrozen(HOSTED_SANDBOX_PLANS)).toBe(true);
    expect(Object.isFrozen(HOSTED_SANDBOX_COPY)).toBe(true);
    for (const text of Object.values(HOSTED_SANDBOX_COPY)) {
      if (/0(?:\.0)?%.*markup|markup.*0(?:\.0)?%/i.test(text)) {
        expect(text).toMatch(/AI Gateway/i);
        expect(text).not.toMatch(
          /\b(every surface|all (?:\d+ )?.*surfaces|simulate|environment|epoch|RL)\b/i,
        );
      }
    }
  });

  it("applies monthly free allowances for egress and persistent storage", () => {
    expect(
      calculateHostedSandboxCost({
        vcpuHours: 0,
        gibHours: 0,
        egressGb: 1,
        storageGbMonths: 5,
      }).totalUsd,
    ).toBe(0);

    expect(
      calculateHostedSandboxCost({
        vcpuHours: 2,
        gibHours: 4,
        egressGb: 1,
        storageGbMonths: 10,
      }),
    ).toEqual({
      cpuUsd: 0,
      ramUsd: 0,
      egressUsd: 0,
      storageUsd: 0.5,
      totalUsd: 0.5,
    });

    expect(
      calculateHostedSandboxCost({
        egressGb: 3.5,
      }).egressUsd,
    ).toBe(0.225);
  });

  it("shares CPU and RAM in Standard, Performance, then deployment order", () => {
    const computeUsage = {
      deployment_vcpu_hours: 2,
      deployment_ram_gib_hours: 4,
      sandbox_perf_vcpu_hours: 6,
      sandbox_perf_ram_gib_hours: 12,
      sandbox_vcpu_hours: 6,
      sandbox_ram_gib_hours: 12,
    };
    // Performance pays for 2 CPU + 4 GiB hours, deployments pay in full.
    expect(calculateHostedSandboxCost({ computeUsage })).toMatchObject({
      cpuUsd: 0.069,
      ramUsd: 0.04,
      totalUsd: 0.109,
    });
    const monthly = estimateMonthlySpend({ computeUsage });
    expect(monthly.gibHours).toBe(28);
    expect(monthly.lines.computeUsd).toBe(0.11);
    expect(monthly.totalUsd).toBe(0.11);
  });

  it("carries unused RAM to deployments even when CPU is exhausted", () => {
    expect(
      calculateHostedSandboxCost({
        computeUsage: {
          sandbox_vcpu_hours: 10,
          sandbox_perf_ram_gib_hours: 18,
          deployment_vcpu_hours: 1,
          deployment_ram_gib_hours: 3,
        },
      }),
    ).toMatchObject({ cpuUsd: 0.03, ramUsd: 0.008 });
  });

  it("applies per-plan free egress allowances (1 / 10 / 100 GB for Developer / Team / Business)", () => {
    expect(getEgressFreeGbForPlan("developer")).toBe(1);
    expect(getEgressFreeGbForPlan("team")).toBe(10);
    expect(getEgressFreeGbForPlan("business")).toBe(100);
    expect(UNIFIED_PLANS.developer.egressFreeGbPerMonth).toBe(1);
    expect(UNIFIED_PLANS.team.egressFreeGbPerMonth).toBe(10);
    expect(UNIFIED_PLANS.business.egressFreeGbPerMonth).toBe(100);

    // 10 GB egress: Developer pays (10 - 1) * $0.09 = $0.81; Team & Business pay $0
    expect(
      calculateHostedSandboxCost({ egressGb: 10, plan: "developer" }).egressUsd,
    ).toBe(0.81);
    expect(
      calculateHostedSandboxCost({ egressGb: 10, plan: "team" }).egressUsd,
    ).toBe(0);
    expect(
      calculateHostedSandboxCost({ egressGb: 10, plan: "business" }).egressUsd,
    ).toBe(0);

    // 100 GB egress: Team pays (100 - 10) * $0.09 = $8.10; Business pays $0
    expect(
      calculateHostedSandboxCost({ egressGb: 100, plan: "team" }).egressUsd,
    ).toBe(8.1);
    expect(
      calculateHostedSandboxCost({ egressGb: 100, plan: "business" }).egressUsd,
    ).toBe(0);

    // 120 GB egress on Business pays (120 - 100) * $0.09 = $1.80
    expect(
      calculateHostedSandboxCost({ egressGb: 120, plan: "business" }).egressUsd,
    ).toBe(1.8);
  });

  it("estimates hourly compute at both tiers, defaulting to Standard", () => {
    expect(estimateSandboxSizeHourlyUsd(2, 4096)).toBe(0.0072);
    expect(estimateSandboxSizeHourlyUsd(0.5, 1024)).toBe(0.0018);
    expect(estimateSandboxSizeHourlyUsd(4, 8192)).toBe(0.0144);
    expect(estimateSandboxSizeHourlyUsd(2, 4096, "performance")).toBe(0.017);
    expect(estimateSandboxSizeHourlyUsd(4, 8192, "performance")).toBe(0.034);
    expect(
      calculateHostedSandboxCost({
        computeTier: "performance",
        vcpuHours: 12,
        gibHours: 24,
      }).totalUsd,
    ).toBe(0.017);
  });
});

describe("estimateMonthlySpend pure math", () => {
  it("recommends Developer at $0 usage and Team when usage is covered by the $29 minimum", () => {
    const idle = estimateMonthlySpend();
    expect(idle.totalUsd).toBe(0);
    expect(idle.recommendedPlanKey).toBe("developer");
    expect(idle.billedUsd).toBe(0);

    // After allowances: 90 vCPU-h + 180 GiB-h = $0.324, rounded to $0.32
    // + 4 GB raw logs ($2.00) + 120K BYO MCP (20K billable * $0.24 = $4.80)
    // + 2M memory ingest ($3.00) = $10.12 <= $29 Team min
    const light = estimateMonthlySpend({
      vcpuHours: 100,
      logMode: "raw",
      logGb: 4,
      mcpMode: "byo",
      mcpCallsK: 120,
      memoryIngestMTokens: 2,
    });
    expect(light.lines.computeUsd).toBe(0.32);
    expect(light.lines.logsUsd).toBe(2);
    expect(light.lines.mcpUsd).toBe(4.8);
    expect(light.lines.memoryUsd).toBe(3);
    expect(light.totalUsd).toBe(10.12);
    expect(light.recommendedPlanKey).toBe("team");
    expect(light.coveredByMinimum).toBe(true);
    expect(light.billedUsd).toBe(29);
    expect(light.headroomUsd).toBe(18.88);
  });

  it("switches to Business at $150 ($135 annual) and Enterprise at $2,500/mo", () => {
    // 24,990 billable vCPU-h ($89.96) + 20h H100 ($69.80) + 10 GB indexed logs ($10) = $169.76
    const biz = estimateMonthlySpend({
      vcpuHours: 25000,
      gpuTierId: "h100",
      gpuHours: 20,
      logMode: "indexed",
      logGb: 10,
      mcpMode: "managed",
      mcpCallsK: 100, // fully covered by 100K free allowance
    });
    expect(biz.lines.mcpUsd).toBe(0);
    expect(biz.totalUsd).toBe(169.76);
    expect(biz.recommendedPlanKey).toBe("business");
    expect(biz.billedUsd).toBe(169.76);
    expect(biz.overMinimumUsd).toBe(19.76);

    // $140 sits below monthly Business ($150) but above annual Business ($135)
    const annualBiz = estimateMonthlySpend({
      gpuTierId: "t4",
      gpuHours: 280, // $140
      annual: true,
    });
    expect(annualBiz.recommendedPlanKey).toBe("business");
    expect(annualBiz.planMinimumUsd).toBe(135);

    const ent = estimateMonthlySpend({
      gpuTierId: "b200",
      gpuHours: 400, // $2,596
    });
    expect(ent.recommendedPlanKey).toBe("enterprise");
    expect(ent.billedUsd).toBe(2596);
  });

  it("handles ZDR off logs, Managed OAuth MCP rate, and clamps negative or NaN inputs", () => {
    const res = estimateMonthlySpend({
      vcpuHours: -50,
      gpuTierId: "l4",
      gpuHours: Number.NaN,
      logMode: "off",
      logGb: 500,
      mcpMode: "managed",
      mcpCallsK: 200, // 100K billable * $1.50 = $150
      memoryIngestMTokens: -3,
    });
    expect(res.lines.computeUsd).toBe(0);
    expect(res.lines.gpuUsd).toBe(0);
    expect(res.lines.logsUsd).toBe(0);
    expect(res.lines.mcpUsd).toBe(150);
    expect(res.lines.memoryUsd).toBe(0);
    expect(res.totalUsd).toBe(150);
    expect(res.recommendedPlanKey).toBe("business");
  });
});

describe("HostedSandboxesPricingSection tabbed rate card", () => {
  it("switches across all 4 rate card tabs with canonical V2 rates and zero legacy strings", () => {
    render(<HostedSandboxesPricingSection />);

    expect(screen.getByTestId("hosted-sandboxes-pricing")).toBeInTheDocument();
    expect(screen.getByTestId("rate-card-tabs")).toBeInTheDocument();

    // Tab 1: Sandboxes & GPUs (default)
    const sandboxPanel = screen.getByTestId("rate-tab-panel-sandboxes");
    for (const rate of [
      "$0.0014 / vCPU-hour",
      "$0.0011 / GiB-hour",
      "$0.0045 / vCPU-hour",
      "$0.0020 / GiB-hour",
      "$0.00000039 / vCPU-s",
      "$0.00000031 / GiB-s",
      "$0.00000125 / vCPU-s",
      "$0.00000056 / GiB-s",
    ]) {
      expect(within(sandboxPanel).getByText(rate)).toBeInTheDocument();
    }
    expect(sandboxPanel).toHaveTextContent(
      "Standard: $0.0014 / vCPU-hr + $0.0011 / GiB-hr = $0.0072 / hr",
    );
    expect(sandboxPanel).toHaveTextContent(
      "Performance: $0.0045 / vCPU-hr + $0.0020 / GiB-hr = $0.0170 / hr",
    );
    expect(sandboxPanel).toHaveTextContent(
      "Deployments: $0.03/vCPU-hr + $0.008/GiB-hr",
    );
    expect(within(sandboxPanel).getByText("$0.50 / hr")).toBeInTheDocument();
    expect(within(sandboxPanel).getByText("$3.49 / hr")).toBeInTheDocument();
    expect(within(sandboxPanel).getByText("$6.49 / hr")).toBeInTheDocument();
    expect(within(sandboxPanel).getByText("20 concurrent")).toBeInTheDocument();
    expect(
      within(sandboxPanel).getByText("100 (burst 250) concurrent"),
    ).toBeInTheDocument();
    expect(
      within(sandboxPanel).getByText("1,000 (burst 2,500) concurrent"),
    ).toBeInTheDocument();
    expect(
      within(sandboxPanel).getByText("10,000+ concurrent"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\$99\/mo/i)).toBeNull();
    expect(screen.queryByText(/\$100 one-time/i)).toBeNull();
    const rateCardHeader = screen.getByText(
      /Simulate is billed as active sandbox time plus model credits\./i,
    );
    expect(rateCardHeader).toBeInTheDocument();
    // The header covers every tab, so it must not read as pricing Simulate
    // at provider cost or carry any markup figure.
    expect(rateCardHeader.textContent).not.toMatch(
      /at cost|pass.through|markup|list (price|rate)|%|\d×/i,
    );
    expect(screen.queryByText(/pass through at cost/i)).toBeNull();

    // Tab 2: AI Gateway & MCP
    fireEvent.click(screen.getByTestId("rate-tab-gateway"));
    const gatewayPanel = screen.getByTestId("rate-tab-panel-gateway");
    expect(within(gatewayPanel).getByText("0.0%")).toBeInTheDocument();
    expect(within(gatewayPanel).getByText("$0.50 / GB")).toBeInTheDocument();
    expect(within(gatewayPanel).getByText("$1.00 / GB")).toBeInTheDocument();
    expect(within(gatewayPanel).getByText("$0.24 / 1K")).toBeInTheDocument();
    expect(within(gatewayPanel).getByText("$1.50 / 1K")).toBeInTheDocument();
    expect(within(gatewayPanel).getByText("$0.60 / 1K")).toBeInTheDocument();
    expect(
      within(gatewayPanel).getByText("Extended retention $0.20 / GB-mo"),
    ).toBeInTheDocument();

    // Tab 3: Agent memory
    fireEvent.click(screen.getByTestId("rate-tab-memory"));
    const memoryPanel = screen.getByTestId("rate-tab-panel-memory");
    expect(within(memoryPanel).getAllByText("$0.00").length).toBeGreaterThan(0);
    expect(within(memoryPanel).getByText("$0.15 / GB-mo")).toBeInTheDocument();
    expect(within(memoryPanel).getByText("$1.50 / 1M")).toBeInTheDocument();
    expect(within(memoryPanel).getByText("$3.00 / 1M")).toBeInTheDocument();
    expect(within(memoryPanel).getByText("$0.50 / 1M")).toBeInTheDocument();
    expect(within(memoryPanel).getByText("Mem0")).toBeInTheDocument();
    expect(within(memoryPanel).getByText("Zep")).toBeInTheDocument();
    expect(within(memoryPanel).getByText("Supermemory")).toBeInTheDocument();

    // Tab 4: Observe, Evals, Voice & Console
    fireEvent.click(screen.getByTestId("rate-tab-observe"));
    const observePanel = screen.getByTestId("rate-tab-panel-observe");
    expect(
      within(observePanel).getByText("$1.00 → $0.50 / GB"),
    ).toBeInTheDocument();
    expect(within(observePanel).getByText("$0.50 / 1K")).toBeInTheDocument();
    expect(within(observePanel).getByText("$1.00 / 1K")).toBeInTheDocument();
    expect(
      within(observePanel).getByText("Sandbox + model credits"),
    ).toBeInTheDocument();
    expect(within(observePanel).getByText("Provider list")).toBeInTheDocument();
    expect(observePanel.textContent).not.toMatch(/\+20%|10% of list|10% BYOK/i);
    expect(within(observePanel).getByText("$0 / run")).toBeInTheDocument();
    expect(
      within(observePanel).getByText("Team 30→90d · Business 90d→1yr at $0.20"),
    ).toBeInTheDocument();
  });
});
