import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import TopUpDialog from "../TopUpDialog";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    gateway: { managedCreditCheckout: "/agentcc/managed-credits/checkout/" },
    settings: { v2: { plansAndAddons: "/usage/v2/plans-and-addons/" } },
  },
}));

const LIMITS = "At least $25.00, at most $10,000.00.";
const CATALOG = {
  data: { result: { pricing_v2: { credits: { custom_max_usd: 10000 } } } },
};

const pay = (amount) => {
  fireEvent.change(screen.getByLabelText("Amount (USD)"), {
    target: { value: amount },
  });
  fireEvent.click(screen.getByRole("button", { name: "Continue to payment" }));
};
const open = () =>
  render(<TopUpDialog open onClose={() => {}} minTopup={25} />);

describe("the limits of a top-up", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue(CATALOG);
    // The address of the payment page is not opened here.
    mocks.post.mockResolvedValue({ data: { result: {} } });
  });

  it("names both, and refuses an amount outside them before it is sent", async () => {
    open();
    expect(await screen.findByText(LIMITS)).toBeInTheDocument();

    pay("10000.01");
    expect(
      screen.getByText("A top-up must be at most $10,000.00."),
    ).toBeInTheDocument();
    pay("24.99");
    expect(
      screen.getByText("A top-up must be at least $25.00."),
    ).toBeInTheDocument();
    pay("25.999");
    expect(
      screen.getByText("A top-up must be in whole cents, such as 25.50."),
    ).toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();

    pay("10000");
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/agentcc/managed-credits/checkout/",
        expect.objectContaining({ amount_usd: 10000 }),
      ),
    );
  });

  it.each([
    ["the body", { code: "topup_amount_out_of_range", result: "Refused." }],
    [
      "the response",
      {
        response: {
          status: 400,
          data: { code: "topup_amount_out_of_range", result: "Refused." },
        },
      },
    ],
  ])("knows a refused amount by the code in %s", async (_, refusal) => {
    mocks.post.mockRejectedValue(refusal);
    open();
    await screen.findByText(LIMITS);
    pay("50");

    expect(
      await screen.findByText(`This amount can't be charged. ${LIMITS}`),
    ).toBeInTheDocument();
  });

  it.each([
    [CATALOG, LIMITS, `This amount can't be charged. ${LIMITS}`],
    [
      { data: { result: {} } },
      "At least $25.00.",
      "This amount can't be charged. Try another amount.",
    ],
  ])(
    "puts the server's refusal in words (%#)",
    async (catalog, limits, message) => {
      mocks.get.mockResolvedValue(catalog);
      mocks.post.mockRejectedValue({
        statusCode: 400,
        result: "amount_usd: Ensure this value is less than or equal to 10000.",
      });
      open();
      await screen.findByText(limits);
      pay("50");

      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(screen.queryByText(/amount_usd/)).not.toBeInTheDocument();
    },
  );
});
