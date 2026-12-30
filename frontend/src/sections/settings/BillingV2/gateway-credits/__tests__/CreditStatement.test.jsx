import { describe, it, expect, vi, beforeEach } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import CreditStatement from "../CreditStatement";
import { otherEntriesOf } from "../statementEntries";

const mockUseCreditStatement = vi.fn();

vi.mock("../api", () => ({
  useCreditStatement: (...args) => mockUseCreditStatement(...args),
  downloadCreditCsv: vi.fn().mockResolvedValue(undefined),
}));

describe("CreditStatement month selector dropdown", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUseCreditStatement.mockReturnValue({
      data: {
        opening_balance: "10.00",
        closing_balance: "8.00",
        credits_by_kind: {},
        spend_by_model: [],
      },
      isLoading: false,
      isError: false,
    });
  });

  it("opens the Month menu below the field with bounded scrollable height", async () => {
    render(<CreditStatement />);

    const trigger = screen.getByRole("combobox", { name: "Month" });
    await userEvent.click(trigger);

    const listbox = await screen.findByRole("listbox");
    const paper = listbox.closest(".MuiPaper-root");
    expect(paper).not.toBeNull();
    expect(window.getComputedStyle(paper).maxHeight).toBe("304px");

    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(36);

    await userEvent.click(options[1]);
    expect(mockUseCreditStatement).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["25.00", true],
    ["0.00", false],
  ])("leads from top-ups of %s to their receipts: %s", (topup, leads) => {
    mockUseCreditStatement.mockReturnValue({
      data: {
        opening_balance: "10.00",
        closing_balance: "35.00",
        credits_by_kind: { topup, grant: "10.00" },
        spend_by_model: [],
      },
      isLoading: false,
      isError: false,
    });
    render(<CreditStatement />);
    const link = screen.queryByRole("link", { name: "invoice history" });
    expect(Boolean(link)).toBe(leads);
    if (leads) expect(link).toHaveAttribute("href", "#billing-invoices");
  });
});

describe("the entries that lead to the closing balance", () => {
  const MONTH = {
    opening_balance: "20.00",
    credits_by_kind: { grant: "5.00" },
    spend_by_model: [{ model: "m", spend_usd: "1.00" }],
  };
  it("names platform usage that the server sends", () => {
    expect(
      otherEntriesOf({
        ...MONTH,
        platform_usage_usd: "8.00",
        other_adjustments_usd: "-2.00",
        closing_balance: "14.00",
      }),
    ).toEqual([
      { label: "Platform usage", amount: -8 },
      { label: "Other changes", amount: -2 },
    ]);
  });
  it("names what an older server leaves out", () => {
    expect(otherEntriesOf({ ...MONTH, closing_balance: "16.00" })).toEqual([
      { label: "Platform usage and other changes", amount: -8 },
    ]);
    expect(otherEntriesOf({ ...MONTH, closing_balance: "24.00" })).toEqual([]);
  });
});
