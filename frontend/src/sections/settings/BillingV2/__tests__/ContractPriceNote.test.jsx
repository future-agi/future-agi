import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ContractPriceNote from "../ContractPriceNote";
import MonthlyCreditsLeft from "../../UsageSummaryV2/MonthlyCreditsLeft";

const CONTRACT = {
  contract_price_usd: 9000,
  next_invoice_date: "2027-03-01",
};

describe("ContractPriceNote", () => {
  it.each([
    [9000, "Includes the contract price of $9,000.00"],
    [0, "Without the contract price, next invoice Mar 1, 2027"],
  ])("says what the total holds of the price (%s)", (inTotal, text) => {
    render(
      <ContractPriceNote
        contract={{ ...CONTRACT, price_in_total_usd: inTotal }}
      />,
    );
    expect(screen.getByText(text)).toBeVisible();
  });

  it("names no date when no other invoice follows", () => {
    render(
      <ContractPriceNote
        contract={{
          ...CONTRACT,
          next_invoice_date: null,
          price_in_total_usd: 0,
        }}
      />,
    );
    expect(screen.getByText("Without the contract price")).toBeVisible();
  });

  it.each([
    ["there is no contract", null],
    ["the server does not say it", CONTRACT],
    [
      "the contract costs nothing",
      { contract_price_usd: 0, price_in_total_usd: 0 },
    ],
  ])("says nothing when %s", (_, contract) => {
    render(<ContractPriceNote contract={contract} />);
    expect(screen.queryByTestId("contract-price-note")).toBeNull();
  });
});

describe("MonthlyCreditsLeft", () => {
  it("names what is left for the month", () => {
    render(
      <MonthlyCreditsLeft
        credits={{ month: "2026-12", left_in_month_usd: 13.76 }}
      />,
    );
    expect(
      screen.getByRole("link", { name: "$13.76 left for December" }),
    ).toHaveAttribute("href", "/dashboard/settings/billing");
  });

  const ONCE = {
    grant_cadence: "one_time",
    left_in_month_usd: 1000,
    // The credit outlasts the programme, for the bill of its last month.
    expires_at: "2028-01-06T00:00:00+00:00",
  };
  const MONTHLY = { grant_cadence: "monthly", left_in_month_usd: 20 };
  const STARTUP = { plan_key: "startup", contract_end_date: "2027-12-01" };

  it.each([
    [
      "a startup's one-time credit, until its programme ends",
      [ONCE],
      STARTUP,
      "Startup credit: $1,000.00 left until Dec 1, 2027",
    ],
    [
      "a one-time credit that ends before the contract",
      [{ ...ONCE, expires_at: "2027-06-01T00:00:00+00:00" }],
      { plan_key: "enterprise", contract_end_date: "2027-12-01" },
      "One-time credit: $1,000.00 left until Jun 1, 2027",
    ],
    [
      "a one-time credit without an end",
      [{ ...ONCE, expires_at: null }],
      null,
      "One-time credit: $1,000.00 left",
    ],
    [
      "one-time credits with different ends",
      [ONCE, { ...ONCE, expires_at: null }],
      null,
      "One-time credit: $1,000.00 left",
    ],
    [
      "one-time and monthly credits together",
      [ONCE, MONTHLY],
      STARTUP,
      "Credits: $1,000.00 left",
    ],
    [
      "a startup's monthly credits",
      [MONTHLY],
      STARTUP,
      "Monthly credits: $1,000.00 left for January",
    ],
  ])("names %s", (_, grants, contract, text) => {
    render(
      <MonthlyCreditsLeft
        credits={{ month: "2027-01", left_in_month_usd: 1000, grants }}
        contract={contract}
      />,
    );
    expect(screen.getByTestId("usage-monthly-credits").textContent).toBe(text);
  });

  it("says nothing when the server does not know it", () => {
    render(<MonthlyCreditsLeft credits={{ total_remaining_usd: 20 }} />);
    expect(screen.queryByTestId("usage-monthly-credits")).toBeNull();
  });
});
