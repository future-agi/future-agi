import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import BillingPageV2 from "../BillingPage";
import WorkspaceCostSection from "../WorkspaceCostSection";

const mocks = vi.hoisted(() => ({ get: vi.fn(), orgLevel: 15 }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mocks.orgLevel }),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("../useCentralBilling", () => ({
  useCentralBilling: () => ({
    platformWalletAvailable: false,
    creditsError: false,
  }),
}));
vi.mock("../useCustomBillingSummary", () => ({
  default: () => ({}),
  useCustomBillingSummary: () => ({}),
}));
vi.mock("../AutoReloadSettingsCard", () => ({ default: () => null }));
vi.mock("../BillingDetails", () => ({ default: () => null }));
vi.mock("../BudgetManager", () => ({ default: () => null }));
vi.mock("../DataRetentionSection", () => ({ default: () => null }));
vi.mock("../PaymentMethods", () => ({ default: () => null }));
vi.mock("../SpendLimitCard", () => ({ default: () => null }));

const OVERVIEW = "/usage/v2/usage-overview/";
const BREAKDOWN = "/usage/v2/usage-workspace-breakdown/";

const production = (usage) => ({
  workspace_id: "w1",
  workspace_name: "Production",
  usage,
});
const staging = (usage) => ({
  workspace_id: "w2",
  workspace_name: "Staging",
  usage,
});

// What the server answers. A number is an HTTP status to fail with.
let overview;
let breakdown;
let billing;

const answer = (value) => {
  // The shared client rejects with the response body itself.
  if (typeof value === "number") throw { statusCode: value };
  return { data: { result: value } };
};

const requests = (url) =>
  mocks.get.mock.calls.filter(([requested]) => requested === url);

const show = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

const cellsOf = (table) =>
  within(table)
    .getAllByRole("row")
    .map((row) => [...row.children].map((cell) => cell.textContent));

beforeEach(() => {
  mocks.orgLevel = 15;
  overview = {
    period: "2026-12",
    dimensions: [
      { key: "observe_ingest_gb", estimated_cost: 100 },
      { key: "eval_judge_runs", estimated_cost: 20 },
      { key: "sandbox_vcpu_hours", estimated_cost: 0, current_usage: 3 },
      { key: "managed_spend", estimated_cost: 500 },
    ],
  };
  breakdown = {
    observe_ingest_gb: { workspaces: [production(30), staging(10)] },
    eval_judge_runs: { workspaces: [staging(8)] },
  };
  billing = { plan: "team", period: "2026-12", total: 160, line_items: [] };
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url, config) => {
    if (url === OVERVIEW) return answer(overview);
    if (url === BREAKDOWN) return answer(breakdown[config.params.dimension]);
    if (url.includes("billing-overview")) return answer(billing);
    if (url.includes("invoices")) return answer({ invoices: [] });
    if (url.includes("notifications")) return answer({ banners: [] });
    return answer(404);
  });
});

describe("WorkspaceCostSection", () => {
  it("splits each usage charge over the workspaces and adds them up", async () => {
    show(<WorkspaceCostSection />);
    await screen.findByText("Production");
    expect(cellsOf(screen.getByRole("table"))).toEqual([
      ["Workspace", "Cost", "% of total"],
      ["Production", "$75.00", "63%"],
      ["Staging", "$45.00", "38%"],
      ["Total usage charges", "$120.00", ""],
    ]);
  });

  it("asks only for the charged meters, in the month of the overview", async () => {
    show(<WorkspaceCostSection />);
    await screen.findByText("Production");
    expect(requests(BREAKDOWN).map(([, config]) => config.params)).toEqual([
      { dimension: "observe_ingest_gb", period: "2026-12" },
      { dimension: "eval_judge_runs", period: "2026-12" },
    ]);
  });

  it("sends no month that the server would refuse", async () => {
    overview = { ...overview, period: "December 2026" };
    show(<WorkspaceCostSection />);
    await screen.findByText("Production");
    expect(requests(BREAKDOWN)[0][1].params).toEqual({
      dimension: "observe_ingest_gb",
    });
  });

  it("shows an organization with one workspace", async () => {
    breakdown = {
      observe_ingest_gb: { workspaces: [production(4)] },
      eval_judge_runs: { workspaces: [production(2)] },
    };
    show(<WorkspaceCostSection />);
    await screen.findByText("Production");
    expect(cellsOf(screen.getByRole("table"))[1]).toEqual([
      "Production",
      "$120.00",
      "100%",
    ]);
  });

  it("keeps a charge that belongs to no workspace in the table", async () => {
    breakdown.eval_judge_runs = { workspaces: [] };
    show(<WorkspaceCostSection />);
    await screen.findByText("Not linked to a workspace");
    expect(cellsOf(screen.getByRole("table")).slice(1)).toEqual([
      ["Production", "$75.00", "63%"],
      ["Staging", "$25.00", "21%"],
      ["Not linked to a workspace", "$20.00", "17%"],
      ["Total usage charges", "$120.00", ""],
    ]);
  });

  it("shows no amount while one meter can't be read, until a retry", async () => {
    const readable = breakdown.eval_judge_runs;
    breakdown.eval_judge_runs = 500;
    show(<WorkspaceCostSection />);
    expect(
      await screen.findByText("Workspace costs couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Production")).toBeNull();

    breakdown.eval_judge_runs = readable;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Production")).toBeInTheDocument();
    expect(screen.getByText("$120.00")).toBeInTheDocument();
  });

  it.each([
    ["the usage read fails", 500],
    ["the answer has no usage list", {}],
    [
      "the server could not work the amounts out",
      { amounts_unavailable: true, dimensions: [] },
    ],
  ])("does not say there is no spend when %s", async (_label, result) => {
    overview = result;
    show(<WorkspaceCostSection />);
    expect(
      await screen.findByText("Workspace costs couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No workspace spend yet")).toBeNull();
  });

  it("says so when nothing was charged yet", async () => {
    overview = { period: "2026-12", dimensions: [] };
    show(<WorkspaceCostSection />);
    expect(
      await screen.findByText("No workspace spend yet"),
    ).toBeInTheDocument();
    expect(requests(BREAKDOWN)).toEqual([]);
  });

  it("is not there on a build that does not serve usage", async () => {
    overview = 404;
    show(<WorkspaceCostSection />);
    await waitFor(() =>
      expect(screen.queryByTestId("billing-workspace-costs")).toBeNull(),
    );
    expect(requests(OVERVIEW)).toHaveLength(1);
  });

  it.each([
    ["a Member", 3],
    ["a Viewer", 1],
    ["somebody whose role is not known", null],
  ])("asks for nothing and shows nothing to %s", async (_label, level) => {
    mocks.orgLevel = level;
    show(<WorkspaceCostSection />);
    expect(screen.queryByTestId("billing-workspace-costs")).toBeNull();
    expect(mocks.get).not.toHaveBeenCalled();
  });
});

describe("the Billing page", () => {
  it.each([
    ["an Admin", 8],
    ["an Owner", 15],
  ])("shows the workspace costs to %s", async (_label, level) => {
    mocks.orgLevel = level;
    show(<BillingPageV2 />);
    const section = await screen.findByTestId("billing-workspace-costs");
    expect(await within(section).findByText("Production")).toBeInTheDocument();
    expect(within(section).getByText("Staging")).toBeInTheDocument();
  });

  it.each([
    ["for a workspace admin who is an organization Member", 3, "team"],
    ["on the Free plan, which is not billed", 15, "free"],
  ])("leaves them out %s", async (_label, level, plan) => {
    mocks.orgLevel = level;
    billing = { ...billing, plan };
    show(<BillingPageV2 />);
    expect(await screen.findByText("Current Period")).toBeInTheDocument();
    expect(await screen.findByText("No invoices yet")).toBeInTheDocument();
    expect(screen.queryByTestId("billing-workspace-costs")).toBeNull();
    expect(requests(OVERVIEW)).toEqual([]);
    expect(requests(BREAKDOWN)).toEqual([]);
  });
});
