import { describe, expect, it } from "vitest";
import { buildUsageRateTable, usageRateLine } from "../usageRates";

const flat = (display_name, display_unit, price, more = {}) => ({
  display_name,
  display_unit,
  free_allowance: 0,
  tiers: [{ up_to: null, price_per_unit: price }],
  ...more,
});
const PRICING = {
  model_passthrough_usd: flat(
    "AI Gateway Model Pass-Through (0% Markup)",
    "usd",
    1,
  ),
  paid_tool_upstream_usd: flat(
    "AI Gateway Paid Tool Pass-Through (0% Markup)",
    "usd",
    1,
  ),
  ai_feature_usd: flat("AI Features", "usd", 1),
  rl_environment_model_usd: flat("RL environment model credits", "usd", 9.87),
  setup_helper_runs: flat("Setup Helper Runs", "run", 0, {
    free_allowance: 50,
  }),
  retention_extended_gb_month: flat("Extended Retention", "gb_month", 0.2),
  gateway_logs_gb: flat("Gateway Log Storage", "gb", 0.5, {
    free_allowance: 1,
    free_pool: "observe_and_gateway_logs_gb",
  }),
  postgres_cu_hours: flat("Postgres Compute", "cu_hour", 0.096, {
    free_allowance: 50,
  }),
  deployment_edge_requests: flat(
    "Deployment Edge Requests",
    "request",
    0.0000004,
  ),
  observe_ingest_gb: {
    display_name: "Observe Ingest",
    display_unit: "gb",
    free_allowance: 1,
    free_pool: "observe_and_gateway_logs_gb",
    free_period: "month",
    tiers: [
      { up_to: 1024, price_per_unit: 1 },
      { up_to: 10240, price_per_unit: 0.75 },
      { up_to: null, price_per_unit: 0.5 },
    ],
  },
};
const table = (plan = "team", pricing = PRICING) => {
  const { meters, included } = buildUsageRateTable(pricing, { plan });
  return {
    included,
    rows: Object.fromEntries(
      meters.map((m) => [
        m.key,
        m.rows.map((r) => [r.range, r.isFree ? "Free" : r.price]),
      ]),
    ),
  };
};

describe("the table of usage prices", () => {
  it("has no $1 rate for a meter in dollars, and no flat-rate wording or raw unit", () => {
    const { rows } = table();
    const atCost = [["Pass-through", "Billed at upstream cost (0% markup)"]];
    expect(rows.model_passthrough_usd).toEqual(atCost);
    expect(rows.paid_tool_upstream_usd).toEqual(atCost);
    expect(rows.ai_feature_usd).toEqual([
      ["All usage", "Billed in dollars, as used"],
    ]);
    expect(JSON.stringify(Object.values(rows))).not.toMatch(
      /non-tiered|per usd|[a-z]_(hour|month)/i,
    );
  });

  it("has no row for usage that is billed in credits only", () => {
    for (const plan of ["developer", "team"]) {
      const text = JSON.stringify(buildUsageRateTable(PRICING, { plan }));
      expect(text).not.toMatch(/rl_environment|RL environment|9\.87/i);
    }
    expect(
      usageRateLine(
        "rl_environment_model_usd",
        PRICING.rl_environment_model_usd,
      ),
    ).toBeNull();
  });

  it("omits setup helper runs from every customer-facing pricing surface", () => {
    const { rows, included } = table();
    expect(rows).not.toHaveProperty("setup_helper_runs");
    expect(included).not.toContain("Setup Helper Runs");
    expect(
      usageRateLine("setup_helper_runs", PRICING.setup_helper_runs),
    ).toBeNull();
  });

  it("omits internal and unpaid dimensions", () => {
    const pricing = {
      internal_meter: flat("Internal Meter", "run", 1, { is_internal: true }),
      unpaid_meter: flat("Unpaid Meter", "run", 1, { is_paid: false }),
    };
    expect(buildUsageRateTable(pricing).meters).toEqual([]);
    expect(buildUsageRateTable(pricing).included).toEqual([]);
    expect(usageRateLine("internal_meter", pricing.internal_meter)).toBeNull();
    expect(usageRateLine("unpaid_meter", pricing.unpaid_meter)).toBeNull();
  });

  it("starts with the free allowance, and whom it is shared with", () => {
    const { rows } = table();
    expect(rows.postgres_cu_hours).toEqual([
      ["First 50 CU-hours", "Free"],
      ["Above the free allowance", "$0.096 per CU-hour"],
    ]);
    expect(rows.observe_ingest_gb).toEqual([
      [
        "First 1 GB each month, shared by trace ingest and gateway logs",
        "Free",
      ],
      ["0 – 1,024 GB", "$1.00 per GB"],
      ["1,024 – 10,240 GB", "$0.75 per GB"],
      ["Above 10,240 GB", "$0.50 per GB"],
    ]);
    expect(rows.deployment_edge_requests).toEqual([
      ["All usage", "$0.40 per 1M requests"],
    ]);
  });

  it("says of a Developer allowance that it is given once", () => {
    const { rows } = table("developer", {
      postgres_cu_hours: { ...PRICING.postgres_cu_hours, free_period: "once" },
    });
    expect(rows.postgres_cu_hours[0]).toEqual([
      "First 50 CU-hours, once",
      "Free",
    ]);
  });

  it.each([
    [
      "sends a price of 0",
      flat("Extended Retention", "gb_month", 0),
      "Upgrade to Team or Business",
    ],
    [
      "sends it as not available",
      {
        display_name: "Extended Retention",
        display_unit: "gb_month",
        available: false,
        tiers: [],
        plan_rates: { developer: null, team: 0.2 },
      },
      "Upgrade to Team or Business: $0.20 per GB-month",
    ],
  ])(
    "never calls longer retention free on Developer: the server %s",
    (_name, dim, price) => {
      const pricing = { retention_extended_gb_month: dim };
      expect(
        table("developer", pricing).rows.retention_extended_gb_month,
      ).toEqual([["Not included on Developer", price]]);
      expect(
        usageRateLine("retention_extended_gb_month", dim, {
          plan: "developer",
        }),
      ).toMatchObject({ rate: price, allowance: "Not included on Developer" });
    },
  );

  it("prices longer retention on Team", () => {
    expect(table().rows.retention_extended_gb_month).toEqual([
      ["All usage", "$0.20 per GB-month"],
    ]);
  });

  it.each([
    [
      "from the server",
      {
        mode_rates: [
          { mode: "off", usd_per_gb: 0 },
          { mode: "raw_050", usd_per_gb: 0.5 },
          { mode: "observe_100", usd_per_gb: 1 },
        ],
      },
    ],
    ["from an older server", {}],
  ])("prices gateway logs by how they are kept, %s", (_name, more) => {
    const { rows } = table("team", {
      gateway_logs_gb: { ...PRICING.gateway_logs_gb, ...more },
    });
    expect(rows.gateway_logs_gb).toEqual([
      ["First 1 GB, shared by trace ingest and gateway logs", "Free"],
      ["Logs off (default)", "$0.00 per GB"],
      ["Raw logs", "$0.50 per GB"],
      ["Full traces, where already on", "$1.00 per GB"],
    ]);
  });

  it("keeps the tiers of an older plan", () => {
    const { rows } = table("payg", {
      storage: {
        display_name: "Storage",
        display_unit: "GB",
        tiers: [
          { up_to: 50, price_per_unit: 0 },
          { up_to: null, price_per_unit: 2 },
        ],
      },
    });
    expect(rows.storage).toEqual([
      ["First 50 GB", "Free"],
      ["Above 50 GB", "$2.00 per GB/mo"],
    ]);
  });
});
