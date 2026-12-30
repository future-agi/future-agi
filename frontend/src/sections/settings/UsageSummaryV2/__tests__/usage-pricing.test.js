import { describe, it, expect } from "vitest";
import {
  buildGroupSpendSeries,
  buildProductGroups,
  buildSpendSeries,
  groupKeyForDimension,
  buildWorkspaceAttribution,
  formatCycleRange,
  projectedSpend,
} from "../usage-pricing";

describe("usage-pricing helpers", () => {
  it("formats same-month and cross-month cycle ranges cleanly", () => {
    expect(formatCycleRange("2026-12-01", "2026-12-31")).toBe("Dec 1–31");
    expect(formatCycleRange("2026-11-15", "2026-12-14")).toBe(
      "Nov 15 – Dec 14",
    );
  });

  it("names both years when a cycle crosses a year", () => {
    expect(formatCycleRange("2026-12-15", "2027-01-14")).toBe(
      "Dec 15, 2026 – Jan 14, 2027",
    );
    expect(formatCycleRange("2026-05-01", "2099-05-31")).toBe(
      "May 1, 2026 – May 31, 2099",
    );
  });

  it("puts a meter in its statement family, and an unknown one apart", () => {
    const expected = {
      ai_credits: "ai_memory",
      gateway_requests: "network_operations",
      model_passthrough_usd: "vendor_passthrough",
      sandbox_vcpu_hours: "compute",
      sandbox_gpu_h100_hours: "gpu_compute",
      sandbox_egress_gb: "network_operations",
      tracing_events: "observability",
      eval_judge_runs: "evaluation_protection",
      text_sim_tokens: "simulation_training",
      storage: "storage_retention",
      memory_extraction_tokens: "ai_memory",
      something_new: "unrecognized",
    };
    Object.entries(expected).forEach(([key, group]) => {
      expect(groupKeyForDimension(key)).toBe(group);
    });
  });

  it("builds groups with shares, without idle meters and prepaid usage", () => {
    const groups = buildProductGroups([
      { key: "sandbox_vcpu_hours", estimated_cost: 6 },
      { key: "deployment_vcpu_hours", estimated_cost: 2 },
      { key: "observe_ingest_gb", estimated_cost: 2 },
      { key: "storage", estimated_cost: 0, current_usage: 0 },
      { key: "managed_spend", estimated_cost: 90, current_usage: 90 },
      { key: "something_new", estimated_cost: 10 },
    ]);
    expect(groups.map((g) => g.key)).toEqual([
      "compute",
      "observability",
      "unrecognized",
    ]);
    expect(groups[0].cost).toBe(8);
    expect(groups[0].share).toBeCloseTo(40, 4);
    expect(groups[0].dimensions).toHaveLength(2);
  });

  it("stacks daily spend by family on shared dates, without prepaid usage", () => {
    const dims = [
      { key: "sandbox_vcpu_hours", estimated_cost: 4 },
      { key: "deployment_vcpu_hours", estimated_cost: 2 },
      { key: "observe_ingest_gb", estimated_cost: 6 },
      { key: "managed_spend", estimated_cost: 50 },
    ];
    const { dates, series } = buildGroupSpendSeries(dims, {
      sandbox_vcpu_hours: [
        { date: "2026-12-01", usage: 1 },
        { date: "2026-12-02", usage: 3 },
      ],
      deployment_vcpu_hours: [{ date: "2026-12-02", usage: 10 }],
      observe_ingest_gb: [{ date: "2026-12-03", usage: 2 }],
      managed_spend: [{ date: "2026-12-04", usage: 50 }],
    });
    expect(dates).toEqual(["2026-12-01", "2026-12-02", "2026-12-03"]);
    expect(series.map((s) => s.key)).toEqual(["compute", "observability"]);
    expect(series[0].data).toEqual([1, 5, 0]);
    expect(series[1].data).toEqual([0, 0, 6]);
  });

  it("projects month-end spend from billable usage", () => {
    const dims = [
      {
        current_usage: 14.6,
        free_allowance: 1,
        projected_usage: 28.2,
        estimated_cost: 13.6,
      },
    ];
    expect(projectedSpend(dims, 1)).toBeCloseTo(27.2, 2);
  });

  it("builds daily and cumulative USD spend series", () => {
    const dims = [{ key: "sandbox_compute", estimated_cost: 12 }];
    const series = buildSpendSeries(dims, {
      sandbox_compute: [
        { date: "2026-12-01", usage: 10 },
        { date: "2026-12-02", usage: 30 },
      ],
    });
    expect(series).toHaveLength(2);
    expect(series[0].daily).toBeCloseTo(3, 4);
    expect(series[1].cumulative).toBeCloseTo(12, 4);
  });

  it("attributes spend proportionally across workspaces", () => {
    const dims = [{ key: "observe_ingestion", estimated_cost: 100 }];
    const rows = buildWorkspaceAttribution(dims, {
      observe_ingestion: [
        { workspace_id: "w1", workspace_name: "Production Fleet", usage: 58 },
        { workspace_id: "w2", workspace_name: "Eval & Staging", usage: 27 },
        {
          workspace_id: "w3",
          workspace_name: "Voice Agents Sandbox",
          usage: 15,
        },
      ],
    });
    expect(rows.map((r) => Math.round(r.share))).toEqual([58, 27, 15]);
    expect(rows[0].spend).toBeCloseTo(58, 2);
  });

  it("keeps a cost that no workspace explains as the last row", () => {
    const rows = buildWorkspaceAttribution(
      [
        { key: "observe_ingest_gb", estimated_cost: 10 },
        { key: "memory_storage_gb_month", estimated_cost: 25 },
        { key: "eval_judge_runs", estimated_cost: 5 },
      ],
      {
        observe_ingest_gb: [
          { workspace_id: "w1", workspace_name: "Production", usage: 4 },
        ],
        eval_judge_runs: [
          { workspace_id: "w1", workspace_name: "Production", usage: 0 },
        ],
      },
    );
    expect(rows.map((r) => [r.name, r.spend, r.share])).toEqual([
      ["Production", 10, 25],
      ["Not linked to a workspace", 30, 75],
    ]);
  });

  it.each([
    ["null", null],
    ["missing", undefined],
    ["empty", ""],
  ])("does not name a workspace when its id is %s", (_label, workspaceId) => {
    const rows = buildWorkspaceAttribution(
      [
        { key: "observe_ingest_gb", estimated_cost: 40 },
        { key: "memory_storage_gb_month", estimated_cost: 80 },
      ],
      {
        observe_ingest_gb: [
          { workspace_id: "w1", workspace_name: "Default", usage: 3 },
          { workspace_id: workspaceId, workspace_name: "Default", usage: 1 },
        ],
      },
    );
    expect(rows).toEqual([
      { id: "w1", name: "Default", spend: 30, share: 25 },
      {
        id: "unattributed",
        name: "Not linked to a workspace",
        spend: 90,
        share: 75,
      },
    ]);
  });
});
