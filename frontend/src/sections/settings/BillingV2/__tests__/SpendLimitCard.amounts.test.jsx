import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import SpendLimitCard from "../SpendLimitCard";
import SpendLimitPanel from "../SpendLimitPanel";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  update: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, put: mocks.put },
  endpoints: {
    settings: {
      v2: {
        deploymentInfo: "/usage/v2/deployment-info/",
        budgets: "/usage/v2/budgets/",
        usageOverview: "/usage/v2/usage-overview/",
      },
    },
  },
}));
vi.mock("src/hooks/use-billing-settings", () => ({
  ALERT_THRESHOLD_OPTIONS: [50, 80, 100],
  useUpdateBillingSettings: () => ({ mutate: mocks.update, isPending: false }),
}));
vi.mock("../useRawBillingSettings", () => ({
  positiveUsd: (value) => (Number(value) > 0 ? Number(value) : null),
  useRawBillingSettings: () => ({
    data: { hard_cap_usd: 500, alert_thresholds: [80] },
  }),
}));
vi.mock("../retentionConstants", async (importOriginal) => ({
  ...(await importOriginal()),
  hasBillingV2DetailsWriteSupport: () => true,
}));

const show = (card) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {card}
    </QueryClientProvider>,
  );

const NOT_AMOUNTS = ["1e3", "2e4", "0x64", "1,5", "99.999", "-5", "0", "ten"];
const AMOUNTS = [
  ["250", 250],
  [" 99.50 ", 99.5],
  ["1,000.50", 1000.5],
];
const REFUSAL = "Enter a positive amount in US dollars, such as 250 or 99.50.";

beforeEach(() => {
  vi.clearAllMocks();
  const reply = { data: { result: { hard_cap_usd: 500 } } };
  mocks.get.mockImplementation(async (url) =>
    url.includes("usage-overview")
      ? { data: { result: { total_estimated_cost: 0 } } }
      : reply,
  );
  mocks.put.mockResolvedValue(reply);
});

describe("The amount on the monthly spend limit card", () => {
  const save = async (typed) => {
    show(<SpendLimitCard />);
    const input = await screen.findByLabelText("Monthly spend limit (USD)");
    fireEvent.change(input, { target: { value: typed } });
    fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));
  };

  it.each(NOT_AMOUNTS)("does not save %s", async (typed) => {
    await save(typed);
    await waitFor(() =>
      expect(
        screen.queryAllByRole("alert").length + mocks.put.mock.calls.length,
      ).toBeGreaterThan(0),
    );

    expect(mocks.put.mock.calls).toEqual([]);
    expect(screen.getByText(REFUSAL)).toBeInTheDocument();
  });

  it.each(AMOUNTS)("saves %s", async (typed, amount) => {
    await save(typed);

    await waitFor(() =>
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: String(amount),
      }),
    );
  });

  it("says what the limit counts", async () => {
    show(<SpendLimitCard />);

    expect(
      await screen.findByText(
        /It counts this month's usage charges, without your platform fee and AI Gateway model spend/,
      ),
    ).toBeInTheDocument();
  });
});

describe("The amount in the Edit spend limit dialog", () => {
  const type = (typed) => {
    show(<SpendLimitPanel />);
    fireEvent.click(screen.getByTestId("edit-spend-limit-btn"));
    fireEvent.change(screen.getByTestId("hard-cap-input"), {
      target: { value: typed },
    });
    return screen.getByTestId("save-hard-cap-btn");
  };

  it.each(NOT_AMOUNTS)("does not take %s", (typed) => {
    expect(type(typed)).toBeDisabled();
    expect(screen.getByText(REFUSAL)).toBeInTheDocument();
  });

  it.each(AMOUNTS)("saves %s", (typed, amount) => {
    fireEvent.click(type(typed));

    expect(mocks.update.mock.calls[0][0]).toEqual({ hard_cap_usd: amount });
  });
});
