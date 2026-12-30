import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import PricingPage from "../PricingPage";

vi.mock("src/utils/axios", async (load) => {
  const real = await load();
  return { ...real, default: { get: vi.fn(), post: vi.fn(), put: vi.fn() } };
});

// What the server falls back to: the old plans, with the wrong one marked.
const GUESS = {
  plan_v2: "team",
  current_plan: "payg",
  tiers: [
    { key: "free", display_name: "Free", is_current: false },
    { key: "payg", display_name: "Pay-as-you-go", is_current: true },
  ],
  addons: [{ key: "boost", display_name: "Boost", is_current: false }],
  plan_unavailable: true,
};
const BUSINESS = {
  plan_v2: "business",
  current_plan: "business",
  tiers: [
    { key: "team", display_name: "Team", is_current: false },
    { key: "business", display_name: "Business", is_current: true },
  ],
  addons: [],
};

const NOT_READ = /Billing data cannot be read at the moment/;

let plans;

const renderPage = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PricingPage />
    </QueryClientProvider>,
  );

describe("PricingPage when the plan can't be read", () => {
  beforeEach(() => {
    axios.get.mockImplementation((url) => {
      if (!String(url).includes("plans-and-addons")) {
        return Promise.resolve({ data: { result: {} } });
      }
      return plans
        ? Promise.resolve({ data: { result: plans } })
        : Promise.reject({ statusCode: 500 });
    });
  });

  it.each([
    ["the read fails", null],
    ["the server only guessed the plan", GUESS],
  ])("names and offers no plan when %s", async (_label, answer) => {
    plans = answer;
    renderPage();
    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Current:|Choose your tier|Pay-as-you-go|Boost|Free/),
    ).toBeNull();

    plans = BUSINESS;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/Current: Business/)).toBeInTheDocument();
    expect(screen.queryByText("Plans couldn't be loaded")).toBeNull();
    expect(screen.queryByText(NOT_READ)).toBeNull();
  });

  it("goes on showing the last known plan, and says that it was not read", async () => {
    plans = { ...BUSINESS, billing_data_unread: true };
    renderPage();

    expect(await screen.findByText(/Current: Business/)).toBeInTheDocument();
    expect(screen.getByText(NOT_READ)).toBeInTheDocument();
    expect(screen.queryByText("Plans couldn't be loaded")).toBeNull();
  });

  it("names no plan when the server knows none, whatever else it says", async () => {
    plans = { ...GUESS, billing_data_unread: true };
    renderPage();

    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Current:|Pay-as-you-go|Boost/)).toBeNull();
  });
});
