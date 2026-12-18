import React from "react";
import { describe, it, expect } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import HostedSandboxesPricingSection from "../HostedSandboxesPricingSection";
import hostedSandboxPricingSource from "../hostedSandboxPricing.js?raw";
import * as hostedSandboxPricing from "../hostedSandboxPricing";
import {
  COMPETITOR_PRICING_BENCHMARKS,
  DEPLOYMENT_AND_STATE_RATES,
  HOSTED_SANDBOX_COPY,
  HOSTED_SANDBOX_DIMENSIONS,
  HOSTED_SANDBOX_PLANS,
  HOSTED_SANDBOX_PLAN_LIST,
  HOSTED_SANDBOX_RATES,
  SANDBOX_GPU_TIERS,
  UNIFIED_PLANS,
  SECURITY_PACK_ADDON,
  calculateFullStackEstimate,
  calculateHostedSandboxCost,
  estimateMonthlySpend,
  estimateSandboxSizeHourlyUsd,
  getEgressFreeGbForPlan,
} from "../hostedSandboxPricing";

describe("Unified Master Pricing V2 constants", () => {
  it("never names an Omega 2.x version (Omega is 1.x)", () => {
    expect(hostedSandboxPricingSource).not.toMatch(/Omega\s*2(\.\d+)?/i);
    expect(JSON.stringify(hostedSandboxPricing)).not.toMatch(/Omega\s*2/i);
    expect(COMPETITOR_PRICING_BENCHMARKS.omega.name).toBe("Omega (Future AGI)");
    expect(HOSTED_SANDBOX_COPY.sectionDescription).toContain(
      "across Future AGI & Omega surfaces",
    );
  });

  it("defines the 4-plan $0/seat ladder, active-only compute rates, 9 GPU tiers, Gateway/MCP & Living Memory rates", () => {
    expect(HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour).toBe(0.048);
    expect(HOSTED_SANDBOX_RATES.cpuUsdPerVcpuSecond).toBe(0.00001333);
    expect(HOSTED_SANDBOX_RATES.ramUsdPerGibHour).toBe(0.015);
    expect(HOSTED_SANDBOX_RATES.ramUsdPerGibSecond).toBe(0.00000417);
    expect(HOSTED_SANDBOX_RATES.egressUsdPerGb).toBe(0.12);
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
    expect(HOSTED_SANDBOX_RATES.storageUsdPerGbMonth).toBe(0.13);
    expect(HOSTED_SANDBOX_RATES.storageFreeGb).toBe(5);
    expect(HOSTED_SANDBOX_RATES.snapshotUsdPerGbMonth).toBe(0.05);
    expect(HOSTED_SANDBOX_RATES.snapshotFreeGb).toBe(5);
    expect(HOSTED_SANDBOX_RATES.idlePausedUsdPerHour).toBe(0);
    expect(HOSTED_SANDBOX_RATES.referenceContainerHourUsd).toBe(0.156);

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
      maxConcurrentSandboxes: 10000,
      traceRetentionDays: 365,
    });
    expect(SECURITY_PACK_ADDON.monthlyFeeUsd).toBe(250);

    expect(HOSTED_SANDBOX_DIMENSIONS).toHaveLength(4);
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
    expect(COMPETITOR_PRICING_BENCHMARKS.vercel.referenceContainerHourUsd).toBe(
      0.3408,
    );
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
      cpuUsd: 0.096,
      ramUsd: 0.06,
      egressUsd: 0,
      storageUsd: 0.65,
      totalUsd: 0.806,
    });

    expect(
      calculateHostedSandboxCost({
        egressGb: 3.5,
      }).egressUsd,
    ).toBe(0.3);
  });

  it("applies per-plan free egress allowances (1 / 10 / 100 GB for Developer / Team / Business)", () => {
    expect(getEgressFreeGbForPlan("developer")).toBe(1);
    expect(getEgressFreeGbForPlan("team")).toBe(10);
    expect(getEgressFreeGbForPlan("business")).toBe(100);
    expect(UNIFIED_PLANS.developer.egressFreeGbPerMonth).toBe(1);
    expect(UNIFIED_PLANS.team.egressFreeGbPerMonth).toBe(10);
    expect(UNIFIED_PLANS.business.egressFreeGbPerMonth).toBe(100);

    // 10 GB egress: Developer pays (10 - 1) * $0.12 = $1.08; Team & Business pay $0
    expect(
      calculateHostedSandboxCost({ egressGb: 10, plan: "developer" }).egressUsd,
    ).toBe(1.08);
    expect(
      calculateHostedSandboxCost({ egressGb: 10, plan: "team" }).egressUsd,
    ).toBe(0);
    expect(
      calculateHostedSandboxCost({ egressGb: 10, plan: "business" }).egressUsd,
    ).toBe(0);

    // 100 GB egress: Team pays (100 - 10) * $0.12 = $10.80; Business pays $0
    expect(
      calculateHostedSandboxCost({ egressGb: 100, plan: "team" }).egressUsd,
    ).toBe(10.8);
    expect(
      calculateHostedSandboxCost({ egressGb: 100, plan: "business" }).egressUsd,
    ).toBe(0);

    // 120 GB egress on Business pays (120 - 100) * $0.12 = $2.40
    expect(
      calculateHostedSandboxCost({ egressGb: 120, plan: "business" }).egressUsd,
    ).toBe(2.4);

    // Full-stack estimate forwards plan to egress allowance
    expect(
      calculateFullStackEstimate({ egressGb: 50, plan: "developer" }).sandboxUsd,
    ).toBe(5.88);
    expect(
      calculateFullStackEstimate({ egressGb: 50, plan: "team" }).sandboxUsd,
    ).toBe(4.8);
    expect(
      calculateFullStackEstimate({ egressGb: 50, plan: "business" }).sandboxUsd,
    ).toBe(0);
  });

  it("estimates hourly compute for standard container shapes", () => {
    expect(estimateSandboxSizeHourlyUsd(2, 4096)).toBe(0.156);
    expect(estimateSandboxSizeHourlyUsd(0.5, 1024)).toBe(0.039);
  });

  it("computes full-stack sandbox + GPU + deployment + managed state estimates and idle auto-pause = $0", () => {
    const prod = calculateFullStackEstimate({
      sandboxVcpuHours: 200,
      sandboxGibHours: 400,
      gpuTierId: "h100",
      gpuHours: 10,
      deploymentVcpuHours: 100,
      deploymentGibHours: 200,
      managedMemoryGb: 3,
      managedPostgresCuHours: 80,
      managedKvCommandsK: 1000,
      teamSeats: 5,
    });

    expect(prod.sandboxUsd).toBe(15.6);
    expect(prod.gpuUsd).toBe(34.9);
    expect(prod.deploymentComputeUsd).toBe(7.8);
    expect(prod.stateLayerUsd).toBe(3.93);
    expect(prod.totalUsd).toBe(62.23);
    expect(prod.comparison.langsmithSeatCostUsd).toBe(195);
    expect(prod.comparison.vercelSeatCostUsd).toBe(100);
    expect(prod.comparison.savingsVsVercelPct).toBeGreaterThan(35);
    expect(prod.comparison.savingsVsModalPct).toBeGreaterThan(15);

    const paused = calculateFullStackEstimate({
      sandboxVcpuHours: 200,
      sandboxGibHours: 400,
      gpuTierId: "h100",
      gpuHours: 10,
      deploymentVcpuHours: 100,
      deploymentGibHours: 200,
      paused: true,
    });
    expect(paused.sandboxUsd).toBe(0);
    expect(paused.gpuUsd).toBe(0);
    expect(paused.deploymentComputeUsd).toBe(0);
    expect(paused.totalUsd).toBe(0);
  });
});

describe("estimateMonthlySpend pure math", () => {
  it("recommends Developer at $0 usage and Team when usage is covered by the $29 minimum", () => {
    const idle = estimateMonthlySpend();
    expect(idle.totalUsd).toBe(0);
    expect(idle.recommendedPlanKey).toBe("developer");
    expect(idle.billedUsd).toBe(0);

    // 100 vCPU-h => 100 * 0.048 ($4.80) + 200 GiB-h * 0.015 ($3.00) = $7.80
    // + 4 GB raw logs ($2.00) + 120K BYO MCP (20K billable * $0.24 = $4.80)
    // + 2M memory ingest ($3.00) = $17.60 <= $29 Team min
    const light = estimateMonthlySpend({
      vcpuHours: 100,
      logMode: "raw",
      logGb: 4,
      mcpMode: "byo",
      mcpCallsK: 120,
      memoryIngestMTokens: 2,
    });
    expect(light.lines.computeUsd).toBe(7.8);
    expect(light.lines.logsUsd).toBe(2);
    expect(light.lines.mcpUsd).toBe(4.8);
    expect(light.lines.memoryUsd).toBe(3);
    expect(light.totalUsd).toBe(17.6);
    expect(light.recommendedPlanKey).toBe("team");
    expect(light.coveredByMinimum).toBe(true);
    expect(light.billedUsd).toBe(29);
    expect(light.headroomUsd).toBe(11.4);
  });

  it("switches to Business at $150 ($135 annual) and Enterprise at $2,500/mo", () => {
    // 1000 vCPU-h ($78) + 20h H100 ($69.80) + 10 GB indexed logs ($10) = $157.80
    const biz = estimateMonthlySpend({
      vcpuHours: 1000,
      gpuTierId: "h100",
      gpuHours: 20,
      logMode: "indexed",
      logGb: 10,
      mcpMode: "managed",
      mcpCallsK: 100, // fully covered by 100K free allowance
    });
    expect(biz.lines.mcpUsd).toBe(0);
    expect(biz.totalUsd).toBe(157.8);
    expect(biz.recommendedPlanKey).toBe("business");
    expect(biz.billedUsd).toBe(157.8);
    expect(biz.overMinimumUsd).toBe(7.8);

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
    expect(within(sandboxPanel).getByText("$0.048 / vCPU-hour")).toBeInTheDocument();
    expect(within(sandboxPanel).getByText("$0.015 / GiB-hour")).toBeInTheDocument();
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
    expect(
      screen.getByText(/Active sandbox compute \+ model credits/i),
    ).toBeInTheDocument();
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
      within(observePanel).getByText("$0.25 / $0.20 per min"),
    ).toBeInTheDocument();
    expect(within(observePanel).getByText("Provider list")).toBeInTheDocument();
    expect(observePanel.textContent).not.toMatch(/\+20%|10% of list|10% BYOK/i);
    expect(within(observePanel).getByText("$0 / run")).toBeInTheDocument();
    expect(
      within(observePanel).getByText(
        "Team 30→90d · Business 90d→1yr at $0.20",
      ),
    ).toBeInTheDocument();
  });
});
