import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

import BillingPageV2 from "../BillingPage";

const mocks = vi.hoisted(() => ({ get: vi.fn(), credits: {} }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("../useCentralBilling", () => ({
  useCentralBilling: () => mocks.credits,
}));
vi.mock("../BudgetManager", () => ({ default: () => null }));
vi.mock("../DataRetentionSection", () => ({ default: () => null }));
vi.mock("../PaymentMethods", () => ({ default: () => null }));
vi.mock("../useCustomBillingSummary", () => ({
  default: () => ({}),
  useCustomBillingSummary: () => ({}),
}));

const OK = {
  "billing-overview": {
    plan: "team",
    plan_display_name: "Team",
    period: "2026-12",
    total: 54.35,
    line_items: [],
  },
  invoices: { invoices: [] },
  notifications: { banners: [] },
  "spend-limit": { hard_cap_usd: 50 },
  "auto-reload": { available: true, enabled: false },
};
const INVOICE = {
  id: "1",
  period_start: "2026-11-01",
  period_end: "2026-11-30",
  plan: "team",
  total: 12,
  status: "paid",
};

// Each address answers from OK, unless `changes` gives another result or an
// HTTP status to fail with.
let changes;
const renderPage = (next = {}) => {
  changes = next;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <BillingPageV2 />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  mocks.credits = { platformWalletAvailable: false, creditsError: false };
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url) => {
    const part = Object.keys(OK).find((name) => url.includes(name));
    const answer = changes[part] ?? OK[part];
    // The shared client rejects with the response body itself.
    if (typeof answer === "number") throw { statusCode: answer };
    return { data: { result: answer } };
  });
});

describe("BillingPageV2 when a part can't be read", () => {
  it("shows the plan's amounts when they were read", async () => {
    renderPage();
    expect(await screen.findByText("$54.35")).toBeInTheDocument();
    expect(await screen.findByText("No invoices yet")).toBeInTheDocument();
    expect(screen.queryByTestId("load-failed-state")).toBeNull();
  });

  it.each([
    ["the read fails", 500],
    [
      "the server could not work the amounts out",
      { plan: "payg", total: 0, line_items: [], amounts_unavailable: true },
    ],
  ])("names no plan and no amount when %s", async (_label, answer) => {
    renderPage({ "billing-overview": answer });
    expect(
      await screen.findByText("Current period couldn't be loaded"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Free plan|Pay-as-you-go|\$0/),
    ).not.toBeInTheDocument();

    changes = {};
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("$54.35")).toBeInTheDocument();
  });

  it("names the last known plan, and no amount, when only the amounts are missing", async () => {
    const unread = {
      ...OK["billing-overview"],
      plan_display_name: "Business",
      billing_data_unread: true,
      amounts_unavailable: true,
    };
    renderPage({ "billing-overview": unread });

    expect(
      await screen.findByText("Billing data cannot be read at the moment"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Your plan is Business\./)).toBeInTheDocument();
    expect(screen.queryByText("$54.35")).toBeNull();

    changes = {};
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("$54.35")).toBeInTheDocument();
  });

  it("names a month whose kept data is not in the amounts", async () => {
    renderPage({
      "billing-overview": {
        ...OK["billing-overview"],
        kept_data_not_measured: ["2026-12"],
      },
    });
    expect(await screen.findByText(/for December 2026: its/)).toBeVisible();
    expect(screen.getByText("$54.35")).toBeInTheDocument();
  });

  it.each([
    ["the read fails", 500],
    ["the payment provider did not answer", { invoices: [], incomplete: true }],
  ])("does not say there are no invoices when %s", async (_label, answer) => {
    renderPage({ invoices: answer });
    expect(
      await screen.findByText("Invoices couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No invoices yet")).toBeNull();
  });

  it("keeps the invoices it has and says that some are missing", async () => {
    renderPage({ invoices: { invoices: [INVOICE], incomplete: true } });
    expect(
      await screen.findByText("Some invoices couldn't be loaded."),
    ).toBeInTheDocument();
    expect(screen.getByText("Paid")).toBeInTheDocument();

    changes = { invoices: { invoices: [INVOICE] } };
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(
        screen.queryByText("Some invoices couldn't be loaded."),
      ).toBeNull(),
    );
    expect(screen.getByText("Paid")).toBeInTheDocument();
  });

  it.each([
    ["spend-limit", "Monthly spend limit couldn't be loaded"],
    ["auto-reload", "Automatic credit reload couldn't be loaded"],
  ])("says so for %s instead of leaving it out", async (part, title) => {
    renderPage({ [part]: 500 });
    expect(await screen.findByText(title)).toBeInTheDocument();
  });

  it.each([403, 404, 501])(
    "leaves out the parts that answer %s: not offered here",
    async (status) => {
      renderPage({ "spend-limit": status, "auto-reload": status });
      expect(await screen.findByText("$54.35")).toBeInTheDocument();
      await waitFor(() =>
        expect(mocks.get).toHaveBeenCalledWith(
          expect.stringContaining("auto-reload"),
        ),
      );
      expect(screen.queryByTestId("load-failed-state")).toBeNull();
      expect(screen.queryByTestId("spend-limit-card")).toBeNull();
    },
  );

  it("says so for the credits and reads them again on Retry", async () => {
    const retryCredits = vi.fn();
    mocks.credits = { creditsError: true, retryCredits };
    renderPage();
    expect(
      await screen.findByText("Your credit balance couldn't be loaded"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retryCredits).toHaveBeenCalled();
  });
});
