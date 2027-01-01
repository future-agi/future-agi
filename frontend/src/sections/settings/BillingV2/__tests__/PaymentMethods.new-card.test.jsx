import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { render, waitFor } from "src/utils/test-utils";
import PaymentMethods from "../PaymentMethods";

const mocks = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, put: mocks.put },
  endpoints: {
    settings: { v2: { paymentMethods: "/usage/v2/payment-methods/" } },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

describe("after a card was added", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({ data: { status: true, result: [] } });
    window.history.replaceState({}, "", "?card=added&session_id=cs_test");
  });

  it.each([
    [true, "Card added. It is now your default card."],
    [
      false,
      'Card added. Your default card has not changed. To pay with the new card, press "Set default".',
    ],
  ])(
    "says which card is the default (new one: %s)",
    async (isDefault, text) => {
      mocks.put.mockResolvedValue({
        data: {
          status: true,
          result: { payment_method_id: "pm_new", set_as_default: isDefault },
        },
      });

      render(
        <QueryClientProvider client={new QueryClient()}>
          <PaymentMethods />
        </QueryClientProvider>,
      );

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(text, {
          variant: "success",
        });
      });
    },
  );
});
