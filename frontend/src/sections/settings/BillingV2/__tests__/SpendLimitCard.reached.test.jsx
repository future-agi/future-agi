import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import SpendLimitCard from "../SpendLimitCard";

const mocks = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));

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

const LIMIT = "/usage/v2/spend-limit/";
const USAGE = "/usage/v2/usage-overview/";
const spendReads = () =>
  mocks.get.mock.calls.filter(([url]) => url === USAGE).length;

/** The card with `usage` as the answer about this month's spend. */
async function saveLimit(amount, usage, { enforced = true } = {}) {
  const replies = {
    [LIMIT]: { hard_cap_usd: null, alert_thresholds: [] },
    "/usage/v2/deployment-info/": { total_spend_budgets_enforced: enforced },
    "/usage/v2/budgets/": { budgets: [] },
  };
  mocks.get.mockImplementation((url) =>
    url === USAGE
      ? usage()
      : Promise.resolve({ data: { result: replies[url] } }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <SpendLimitCard />
    </QueryClientProvider>,
  );
  const field = await screen.findByLabelText("Monthly spend limit (USD)");
  await waitFor(() => expect(client.isFetching()).toBe(0));
  fireEvent.change(field, { target: { value: amount } });
  fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));
}

const used = (result) => () => Promise.resolve({ data: { result } });

describe("a new spend limit against this month's spend", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: 1, alert_thresholds: [] } },
    });
  });

  it.each([
    ["below", "1", "$1.00"],
    ["at", "1.22", "$1.22"],
  ])("asks first when it is %s the spend", async (_, amount, shown) => {
    await saveLimit(amount, used({ total_estimated_cost: 1.22 }));

    expect(
      await screen.findByText("This limit is already reached"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        `You have used $1.22 this month, and this limit is ${shown}. Usage will be paused after you save it. Running work can stop partway.`,
      ),
    ).toBeInTheDocument();
    expect(mocks.put).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole("button", { name: "Save and pause usage" }),
    );
    await waitFor(() =>
      expect(mocks.put).toHaveBeenCalledWith(LIMIT, { hard_cap_usd: amount }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("saves nothing and keeps the amount after Cancel", async () => {
    await saveLimit("1", used({ total_estimated_cost: 1.22 }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByLabelText("Monthly spend limit (USD)")).toHaveValue("1");
    expect(mocks.put).not.toHaveBeenCalled();
  });

  it.each([
    ["is above the spend", "1.23", { total_estimated_cost: 1.22 }],
    ["meets no spend", "5", { total_estimated_cost: 0 }],
    ["is above a spend sent as text", "5", { total_estimated_cost: "1.22" }],
  ])("saves at once when it %s", async (_, amount, usage) => {
    await saveLimit(amount, used(usage));

    await waitFor(() =>
      expect(mocks.put).toHaveBeenCalledWith(LIMIT, { hard_cap_usd: amount }),
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it.each([
    ["the read fails", () => Promise.reject(new Error("down"))],
    ["the amounts are missing", used({ amounts_unavailable: true })],
    ["the reply is empty", () => Promise.resolve({ data: {} })],
    ["the reply names no spend", used({})],
    ["the spend is null", used({ total_estimated_cost: null })],
    ["the spend is blank", used({ total_estimated_cost: "" })],
    ["the spend is not a number", used({ total_estimated_cost: "n/a" })],
    [
      "a part of the spend is not measured",
      used({ total_estimated_cost: 1, kept_data_not_measured: ["2026-12"] }),
    ],
  ])("says that it could not check when %s", async (_, usage) => {
    await saveLimit("5", usage);

    expect(
      await screen.findByText("This month's spend couldn't be checked"),
    ).toBeInTheDocument();
    expect(mocks.put).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save anyway" }));
    await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(1));
  });

  it("does not ask where the limit pauses nothing", async () => {
    await saveLimit("1", used({ total_estimated_cost: 1.22 }), {
      enforced: false,
    });

    await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(1));
    expect(spendReads()).toBe(0);
  });

  it("saves once when the button is pressed twice", async () => {
    let answer;
    await saveLimit(
      "5",
      () =>
        new Promise((resolve) => {
          answer = () =>
            resolve({ data: { result: { total_estimated_cost: 1 } } });
        }),
    );
    const button = await screen.findByRole("button", { name: "Saving..." });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    answer();

    await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(1));
    expect(spendReads()).toBe(1);
  });
});
