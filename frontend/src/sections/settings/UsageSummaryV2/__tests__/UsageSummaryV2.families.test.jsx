import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import UsageSummaryV2 from "../UsageSummaryV2";
import { STATEMENT_FAMILIES } from "../statement-families";
import { CATALOG_DIMENSIONS, catalogMeter } from "./price-catalog.fixture";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../SimulationRunLimitCard", () => ({ default: () => null }));

// $29 a month, $40 of eligible usage, $5 at vendor cost: $45 is due.
const TEAM = {
  plan: "team",
  plan_display_name: "Team",
  is_pricing_v2: true,
  plan_minimum_usd: 29,
  unconsumed_minimum_usd: 0,
  platform_fee: 0,
  eligible_usage_usd: 40,
  net_eligible_usage_usd: 40,
  passthrough_usage_usd: 5,
  credits_applied: 0,
  total_estimated_cost: 45,
  total_with_platform: 45,
  dimensions: [
    catalogMeter("sandbox_vcpu_hours", {
      display_name: "Sandbox Compute",
      current_usage: 25724,
      current_usage_raw: 25724,
      free_allowance: 10,
      estimated_cost: 36,
      tier_breakdown: [
        {
          range: "First 10 vcpu_hour (included)",
          rate: "$0.00",
          usage: 10,
          cost: 0,
        },
        { range: "Above 10 vcpu_hour", rate: "$0.0014", usage: 25714, cost: 36 },
      ],
    }),
    catalogMeter("sandbox_minutes", { current_usage: 77 }),
    catalogMeter("mcp_byo_calls", {
      display_name: "BYO MCP Calls",
      current_usage: 116667,
      current_usage_raw: 116667,
      free_allowance: 100000,
      estimated_cost: 4,
      tier_breakdown: [
        { range: "Above 100000 call", rate: "$0.00024", usage: 16667, cost: 4 },
      ],
    }),
    catalogMeter("observe_ingest_gb", { free_allowance: 1 }),
    catalogMeter("sandbox_gpu_h100_hours"),
    catalogMeter("model_passthrough_usd", {
      current_usage: 5,
      estimated_cost: 5,
    }),
  ],
};

let overview;
let statement;
const show = (props) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <UsageSummaryV2 {...props} />
    </QueryClientProvider>,
  );
const statementCalls = () =>
  mocks.get.mock.calls.filter(([url]) => /managed-credits/.test(url));
const families = () =>
  screen
    .queryAllByTestId(/^statement-family-/)
    .map((row) => row.dataset.testid.replace("statement-family-", ""));
const openFamily = (label) =>
  fireEvent.click(
    screen.getByRole("button", { name: `Show ${label} details` }),
  );
const showUnused = () =>
  screen.getByRole("checkbox", { name: /^Show unused \/ \$0 meters \(\d+\)$/ });

beforeEach(() => {
  overview = TEAM;
  statement = {
    spend_by_model: [
      { model: "a", count: 3, spend_usd: "4.500000" },
      { model: "b", count: 1, spend_usd: "2.500000" },
    ],
  };
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url) => {
    if (url.includes("usage-overview")) return { data: { result: overview } };
    if (url.includes("managed-credits")) {
      if (!statement) throw { statusCode: 500 };
      return { data: { result: statement } };
    }
    return { data: { result: {} } };
  });
});

describe("usage in statement families", () => {
  it("lists only used families, with one subtotal each and no sum of quantities", async () => {
    show();
    await screen.findByTestId("statement-families");
    expect(families()).toEqual([
      "compute",
      "network_operations",
      "vendor_passthrough",
    ]);
    const compute = screen.getByTestId("statement-family-compute");
    expect(compute).toHaveTextContent("$36.00");
    expect(compute).not.toHaveTextContent(/vCPU-hr|25,?801/);
    expect(screen.queryByTestId(/^statement-meter-/)).toBeNull();
    expect(screen.queryByText(/View pricing tiers/)).toBeNull();
  });

  it("opens a family to its meters in their own units, with rates and allowance", async () => {
    show();
    await screen.findByTestId("statement-families");
    openFamily("Compute");
    const vcpu = screen.getByTestId("statement-meter-sandbox_vcpu_hours");
    expect(vcpu).toHaveTextContent("25,724 vCPU-hr");
    expect(vcpu).toHaveTextContent(
      "10 vCPU-hr free, shared by sandbox and deployment compute",
    );
    expect(vcpu).toHaveTextContent(
      "Above 10 vCPU-hr: 25,714 vCPU-hr at $0.0014/vCPU-hr, $36.00",
    );
    expect(vcpu).toHaveTextContent("$36.00");
    openFamily("Network & Operations");
    const calls = screen.getByTestId("statement-meter-mcp_byo_calls");
    expect(calls).toHaveTextContent("116,667 calls");
    expect(calls).toHaveTextContent("100,000 calls free, 16,667 calls billed");
    expect(calls).toHaveTextContent("16,667 calls at $0.00024/call");
  });

  it("shows unused, retired and $0 meters only when asked", async () => {
    show();
    await screen.findByTestId("statement-families");
    openFamily("Compute");
    expect(screen.queryByTestId("statement-meter-sandbox_minutes")).toBeNull();
    expect(screen.queryByTestId("dimension-chip-observe_ingest_gb")).toBeNull();

    fireEvent.click(showUnused());
    expect(families()).toEqual([
      "compute",
      "gpu_compute",
      "network_operations",
      "observability",
      "vendor_passthrough",
    ]);
    expect(
      screen.getByTestId("statement-meter-sandbox_minutes"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("dimension-chip-observe_ingest_gb"),
    ).toBeInTheDocument();

    fireEvent.click(showUnused());
    expect(families()).toHaveLength(3);
  });

  it("shows each of the 51 meters once, in one of the ten families", async () => {
    overview = {
      ...TEAM,
      dimensions: CATALOG_DIMENSIONS.map(([id]) => catalogMeter(id)),
    };
    show();
    expect(await screen.findByText("No usage yet")).toBeInTheDocument();
    fireEvent.click(showUnused());
    const billed = STATEMENT_FAMILIES.filter((f) => f.settlement !== "prepaid");
    expect(families()).toEqual(billed.map((f) => f.key));
    billed.forEach((family) =>
      fireEvent.click(screen.getByTestId(`statement-family-${family.key}`)),
    );
    const meters = screen
      .getAllByTestId(/^statement-meter-/)
      .map((row) => row.dataset.testid.replace("statement-meter-", ""));
    expect([...meters, "managed_spend"].sort()).toEqual(
      CATALOG_DIMENSIONS.map(([id]) => id).sort(),
    );
    expect(screen.getByTestId("prepaid-managed-usage")).toBeInTheDocument();
    expect(screen.queryByText("Other")).toBeNull();
  });

  it("keeps vendor cost apart from usage that counts towards the plan minimum", async () => {
    show();
    await screen.findByTestId("statement-families");
    const eligible = screen.getByTestId("statement-group-eligible");
    expect(eligible).toHaveTextContent("$40.00");
    expect(eligible).toHaveTextContent(
      "Your plan includes $29.00 of platform usage a month, all of it used. $11.00 is on top.",
    );
    const passthrough = screen.getByTestId("statement-group-passthrough");
    expect(passthrough).toHaveTextContent("$5.00");
    expect(passthrough).toHaveTextContent(
      "Billed at upstream cost (0% markup), on top of platform usage",
    );
  });

  it("names what is left of the plan minimum: $34 is due for $10 and $5", async () => {
    overview = {
      ...TEAM,
      eligible_usage_usd: 10,
      net_eligible_usage_usd: 10,
      unconsumed_minimum_usd: 19,
      platform_fee: 19,
      total_with_platform: 34,
    };
    show();
    expect(
      await screen.findByTestId("statement-group-eligible"),
    ).toHaveTextContent(
      "Your plan includes $29.00 of platform usage a month. $10.00 used so far.",
    );
    expect(screen.getByTestId("statement-total-commitment")).toHaveTextContent(
      "Rest of your monthly commitment",
    );
    expect(screen.getByTestId("statement-total-commitment")).toHaveTextContent(
      "$19.00",
    );
    expect(screen.getByTestId("statement-total-due")).toHaveTextContent(
      "$34.00",
    );
  });

  it("shows the credits that were applied, once and for the whole statement", async () => {
    overview = {
      ...TEAM,
      net_eligible_usage_usd: 30,
      credits_applied: 11,
      scoped_credits_applied_usd: 10,
      wallet_credits_applied_usd: 1,
      total_with_platform: 34,
    };
    show();
    expect(
      await screen.findByTestId("statement-total-monthly-credits"),
    ).toHaveTextContent("-$10.00");
    expect(
      screen.getByTestId("statement-total-balance-credits"),
    ).toHaveTextContent("-$1.00");
    expect(screen.getByTestId("statement-total-due")).toHaveTextContent(
      "$34.00",
    );
  });

  it("says why a meter costs more than its rows when the allowance was shared", async () => {
    overview = {
      ...TEAM,
      dimensions: [
        catalogMeter("deployment_vcpu_hours", {
          current_usage: 10,
          free_allowance: 10,
          estimated_cost: 0.48,
          tier_breakdown: [
            {
              range: "First 10 vcpu_hour (included)",
              rate: "$0.00",
              usage: 10,
              cost: 0,
            },
          ],
        }),
      ],
    };
    show();
    await screen.findByTestId("statement-families");
    openFamily("Compute");
    expect(
      screen.getByTestId("statement-meter-deployment_vcpu_hours"),
    ).toHaveTextContent("Other usage took part of the shared allowance");
  });

  it("shows a meter it does not know, with its cost", async () => {
    overview = {
      ...TEAM,
      dimensions: [
        { key: "a_52nd_dimension", current_usage: 2, estimated_cost: 3.5 },
      ],
    };
    show();
    expect(
      await screen.findByTestId("statement-family-unrecognized"),
    ).toHaveTextContent("$3.50");
    expect(screen.getByTestId("statement-group-unknown")).toHaveTextContent(
      "Already counted in the total",
    );
    expect(screen.queryByTestId("statement-group-eligible")).toBeNull();
    openFamily("New usage types");
    expect(
      screen.getByTestId("statement-meter-a_52nd_dimension"),
    ).toBeInTheDocument();
  });

  it("says nothing of the monthly commitment for a range of months", async () => {
    show();
    await screen.findByTestId("statement-families");
    expect(screen.getAllByText(/^Your plan includes/)).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "3M" }));
    await waitFor(() =>
      expect(screen.queryByText(/^Your plan includes/)).toBeNull(),
    );
  });

  it("hides the kept figures of a meter while another range loads", async () => {
    show();
    await screen.findByTestId("statement-families");
    openFamily("Network & Operations");
    expect(screen.getByText(/16,667 calls billed/)).toBeVisible();
    mocks.get.mockImplementation(() => new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: "3M" }));
    await waitFor(() =>
      expect(screen.getByText(/100,000 calls free/)).not.toBeVisible(),
    );
  });

  it("lets the lines add up when the server's figures are rounded apart", async () => {
    overview = {
      ...TEAM,
      plan_minimum_usd: 0,
      eligible_usage_usd: 4.01,
      net_eligible_usage_usd: 1.5,
      passthrough_usage_usd: 0,
      net_passthrough_usage_usd: 0,
      credits_applied: 2.5,
      scoped_credits_applied_usd: 2.5,
      total_with_platform: 1.5,
    };
    show();
    expect(
      await screen.findByTestId("statement-total-monthly-credits"),
    ).toHaveTextContent("-$2.51");
    expect(screen.getByTestId("statement-total-due")).toHaveTextContent(
      "$1.50",
    );
  });

  it("does not call use billed that costs nothing, and shows cents of credits", async () => {
    overview = {
      ...TEAM,
      dimensions: [
        catalogMeter("setup_helper_runs", {
          current_usage: 60,
          current_usage_raw: 60,
          free_allowance: 50,
        }),
        catalogMeter("rl_environment_model_usd", {
          current_usage: 0.4,
          current_usage_raw: 0.4,
          estimated_cost: 0.4,
        }),
      ],
    };
    show();
    await screen.findByTestId("statement-families");
    openFamily("Simulation & Training");
    expect(
      screen.getByTestId("statement-meter-rl_environment_model_usd"),
    ).toHaveTextContent("0.40 credits");
    fireEvent.click(showUnused());
    openFamily("Observability");
    const runs = screen.getByTestId("statement-meter-setup_helper_runs");
    expect(runs).toHaveTextContent("60 runs · Included at no charge");
    expect(runs).not.toHaveTextContent(/billed|50 runs|\$0\/run/);
  });

  it("tells use at no charge from no use", async () => {
    overview = {
      ...TEAM,
      dimensions: [
        catalogMeter("gateway_requests", {
          current_usage: 5000,
          current_usage_raw: 5000,
        }),
      ],
    };
    show();
    expect(await screen.findByText("No charges")).toBeInTheDocument();
    expect(screen.queryByText("No usage yet")).toBeNull();
  });

  it("gives a shared allowance to trace ingest before gateway logs in the savings", async () => {
    const meter = (id, rate) =>
      catalogMeter(id, {
        current_usage: 5,
        free_allowance: 1,
        estimated_cost: 4,
        tier_breakdown: [{ range: "Above 1 gb", rate, usage: 4, cost: 4 }],
      });
    overview = {
      ...TEAM,
      dimensions: [
        meter("gateway_logs_gb", "$0.50"),
        meter("observe_ingest_gb", "$1.00"),
      ],
    };
    show();
    const label = await screen.findByText("Free tier savings");
    expect(label.closest("div")).toHaveTextContent("$1.00");
  });

  it("keeps the limits of a company on the earlier free plan", async () => {
    overview = {
      ...TEAM,
      plan: "free",
      dimensions: [
        catalogMeter("storage", {
          display_name: "Storage",
          display_unit: "GB",
          free_allowance: 50,
        }),
      ],
    };
    show();
    expect(await screen.findByText("Products")).toBeInTheDocument();
    expect(screen.getByText(/of 50 GB free/)).toBeInTheDocument();
    expect(screen.queryByTestId("statement-families")).toBeNull();
  });

  it("leaves an older plan on its own meters", async () => {
    overview = { ...TEAM, is_pricing_v2: undefined };
    show();
    expect(await screen.findByText("Products")).toBeInTheDocument();
    expect(screen.queryByTestId("statement-families")).toBeNull();
    expect(screen.queryByTestId("statement-totals")).toBeNull();
  });
});

describe("prepaid managed usage", () => {
  const WALLET = { enabled: true, available_usd: "3", granted_usd: "10" };

  it("shows $7 of the ledger beside a total that stays $45", async () => {
    show({ credits: WALLET });
    const panel = await screen.findByTestId("prepaid-managed-usage");
    await within(panel.parentElement).findByText("$7.00 spent");
    expect(screen.getByTestId("prepaid-managed-usage")).toHaveTextContent(
      "Not part of the total above or of any invoice",
    );
    expect(screen.getByTestId("statement-total-due")).toHaveTextContent(
      "$45.00",
    );
    expect(screen.queryByText(/\$52/)).toBeNull();
    expect(
      within(screen.getByTestId("statement-families")).queryByText(/Prepaid/),
    ).toBeNull();
  });

  it("is in no sum when the usage reply itself holds it", async () => {
    overview = {
      ...TEAM,
      eligible_usage_usd: undefined,
      passthrough_usage_usd: undefined,
      dimensions: [
        ...TEAM.dimensions,
        catalogMeter("managed_spend", { current_usage: 7, estimated_cost: 7 }),
      ],
    };
    show();
    expect(
      await screen.findByTestId("prepaid-managed-usage"),
    ).toHaveTextContent("$7.00 spent");
    expect(screen.getByTestId("statement-group-eligible")).toHaveTextContent(
      "$40.00",
    );
    expect(screen.getByTestId("statement-group-passthrough")).toHaveTextContent(
      "$5.00",
    );
    expect(families()).not.toContain("prepaid_managed");
    expect(screen.queryByTestId("dimension-chip-managed_spend")).toBeNull();
  });

  it("does not show an amount it could not read as zero", async () => {
    statement = null;
    show({ credits: WALLET });
    expect(
      await screen.findByText(/^Couldn't be loaded for/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText(/spent$/)).toBeNull();
  });

  it.each([
    ["that never had credit", { available_usd: "0", granted_usd: "0" }, 0],
    ["with credit", WALLET, 1],
  ])(
    "names no amount for a range, for an organization %s",
    async (_n, credits, panels) => {
      statement = { spend_by_model: [] };
      show({ credits });
      await screen.findByTestId("statement-families");
      fireEvent.click(screen.getByRole("button", { name: "3M" }));
      await waitFor(() =>
        expect(screen.queryAllByTestId("prepaid-managed-usage")).toHaveLength(
          panels,
        ),
      );
      expect(screen.queryByText(/spent$/)).toBeNull();
    },
  );

  it("does not ask the ledger for an organization without a wallet", async () => {
    show();
    await screen.findByTestId("statement-families");
    expect(statementCalls()).toEqual([]);
    expect(screen.queryByTestId("prepaid-managed-usage")).toBeNull();
  });
});
