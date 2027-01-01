import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";

import axios, { endpoints } from "src/utils/axios";
import {
  fetchCheckoutStatus,
  fetchCreditEntries,
  useCreditStatement,
  useSaveCreditSettings,
  useStartCheckout,
} from "../api";
import TopUpDialog from "../TopUpDialog";

/* eslint-disable react/prop-types, react/display-name */
function createWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

describe("managed-credit endpoints in real axios.js", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("defines all five managed-credit endpoints with exact /agentcc/managed-credits paths", () => {
    expect(endpoints.gateway.managedCredits).toBe("/agentcc/managed-credits/");
    expect(endpoints.gateway.managedCreditEntries).toBe(
      "/agentcc/managed-credits/entries/",
    );
    expect(endpoints.gateway.managedCreditStatement).toBe(
      "/agentcc/managed-credits/statement/",
    );
    expect(endpoints.gateway.managedCreditCheckout).toBe(
      "/agentcc/managed-credits/checkout/",
    );
    expect(endpoints.gateway.managedCreditCheckoutStatus("cs_test_123")).toBe(
      "/agentcc/managed-credits/checkout/cs_test_123/",
    );
    expect(endpoints.gateway.managedCreditSettings).toBe(
      "/agentcc/managed-credits/settings/",
    );
  });

  it("wires all five real endpoints into gateway-credits/api.js callers", async () => {
    const getSpy = vi.spyOn(axios, "get").mockResolvedValue({
      data: { result: { entries: [], next_cursor: null } },
    });
    const postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { checkout_url: "https://pay.example/1" } },
    });
    const putSpy = vi
      .spyOn(axios, "put")
      .mockResolvedValue({ data: { result: { ok: true } } });

    await fetchCreditEntries({ kind: "topup", limit: 25 });
    expect(getSpy).toHaveBeenCalledWith("/agentcc/managed-credits/entries/", {
      params: { limit: 25, kind: "topup" },
    });

    await fetchCheckoutStatus("cs_live_42");
    expect(getSpy).toHaveBeenCalledWith(
      "/agentcc/managed-credits/checkout/cs_live_42/",
    );

    const wrapper = createWrapper();
    renderHook(() => useCreditStatement("2026-12"), { wrapper });
    await waitFor(() =>
      expect(getSpy).toHaveBeenCalledWith(
        "/agentcc/managed-credits/statement/",
        {
          params: { month: "2026-12" },
        },
      ),
    );

    const { result: checkoutHook } = renderHook(() => useStartCheckout(), {
      wrapper,
    });
    await act(async () => {
      await checkoutHook.current.mutateAsync({ amount_usd: 25 });
    });
    expect(postSpy).toHaveBeenCalledWith("/agentcc/managed-credits/checkout/", {
      amount_usd: 25,
    });

    const { result: settingsHook } = renderHook(() => useSaveCreditSettings(), {
      wrapper,
    });
    await act(async () => {
      await settingsHook.current.mutateAsync({ auto_reload_enabled: false });
    });
    expect(putSpy).toHaveBeenCalledWith("/agentcc/managed-credits/settings/", {
      auto_reload_enabled: false,
    });
  });

  it("shows non-outage error copy on non-5xx checkout failure and outage copy on 5xx", async () => {
    vi.spyOn(axios, "post").mockRejectedValueOnce({ statusCode: 400 });

    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    render(
      <QueryClientProvider client={client}>
        <TopUpDialog open onClose={vi.fn()} minTopup={10} />
      </QueryClientProvider>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: /continue to payment/i }),
    );
    expect(
      await screen.findByText("Could not start checkout. Nothing was charged."),
    ).toBeInTheDocument();

    vi.spyOn(axios, "post").mockRejectedValueOnce({ statusCode: 503 });
    fireEvent.click(
      screen.getByRole("button", { name: /continue to payment/i }),
    );
    expect(
      await screen.findByText(
        "Credit purchase is not available right now. Nothing was charged.",
      ),
    ).toBeInTheDocument();
  });
});
