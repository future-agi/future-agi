import { describe, it, expect, vi, beforeEach } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import CreditStatement from "../CreditStatement";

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
});
