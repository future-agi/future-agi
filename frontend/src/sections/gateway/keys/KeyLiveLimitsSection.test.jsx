import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import KeyLiveLimitsSection from "./KeyLiveLimitsSection";
import { normalizeKeyLimits } from "./hooks/useApiKeys";

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: api,
}));

const renderSection = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <KeyLiveLimitsSection gatewayId="gw-1" keyId="key-uuid" />
    </QueryClientProvider>,
  );
const reset = () => new Date(Date.now() + 42500).toISOString();

beforeEach(() => {
  api.get.mockReset();
});

describe("KeyLiveLimitsSection", () => {
  it("shows used, left and the reset of each limit and budget", async () => {
    api.get.mockResolvedValue({
      data: {
        result: {
          object: "gateway.limits",
          rate_limits: {
            rpm: { limit: 60, used: 12, remaining: 48, reset_at: reset() },
            tpm: { limit: 0 },
            concurrency: { limit: 4, in_flight: 1 },
          },
          budgets: [
            {
              scope: "key",
              period: "monthly",
              limit_usd: 50,
              spent_usd: 12.5,
              in_flight_hold_usd: 0.25,
            },
          ],
        },
      },
    });
    renderSection();
    expect(await screen.findByTestId("key-limit-rpm")).toHaveTextContent(
      /12 \/ 60 \(48 left\) · Resets in 4\ds/,
    );
    expect(screen.queryByTestId("key-limit-tpm")).toBeNull();
    expect(screen.getByTestId("key-limit-concurrency")).toHaveTextContent(
      "1 / 4 (3 left)",
    );
    const budget = screen.getByTestId("key-budget-key");
    expect(budget).toHaveTextContent(/\$12\.50? \/ \$50.* · Reset/);
    expect(budget).toHaveTextContent("+$0.2500 held in flight");
    expect(api.get).toHaveBeenCalledWith("/agentcc/api-keys/key-uuid/limits/");

    await userEvent.click(
      screen.getByRole("button", { name: "Refresh live limits" }),
    );
    expect(api.get).toHaveBeenCalledTimes(2);
  });

  it.each([404, 501])(
    "falls back to the key's settings on %s",
    async (code) => {
      api.get.mockRejectedValue({ statusCode: code });
      renderSection();
      expect(
        await screen.findByText(/does not report live counters/),
      ).toBeInTheDocument();
    },
  );

  it("does not blame the gateway for a key that it does not have yet", async () => {
    api.get.mockRejectedValue({
      statusCode: 404,
      code: "gateway_key_id_missing",
    });
    renderSection();
    expect(
      await screen.findByText(/not registered with the gateway yet/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/does not report live counters/)).toBeNull();
  });

  it("says so when the read failed", async () => {
    api.get.mockRejectedValue({ statusCode: 503 });
    renderSection();
    expect(
      await screen.findByText("Live limits for this key could not be loaded."),
    ).toBeInTheDocument();
  });
});

describe("normalizeKeyLimits", () => {
  it("reads the flat fields of GET /v1/limits and a map of budgets", () => {
    const limits = normalizeKeyLimits({
      rate_limits: {
        rpm: 60,
        tpm: 1000,
        used_rpm: 15,
        resets_at: "2030-01-01T00:00:00Z",
      },
      budgets: { org: { limit_usd: 5, reset_at: "2030-02-01T00:00:00Z" } },
    });
    expect(limits.rate_limits).toEqual({
      rpm: {
        limit: 60,
        used: 15,
        remaining: 45,
        in_flight: null,
        resets_at: "2030-01-01T00:00:00Z",
      },
      tpm: {
        limit: 1000,
        used: null,
        remaining: null,
        in_flight: null,
        resets_at: "2030-01-01T00:00:00Z",
      },
      rps: null,
      concurrency: null,
    });
    expect(limits.budgets).toMatchObject([
      { scope: "org", limit_usd: 5, resets_at: "2030-02-01T00:00:00Z" },
    ]);
  });

  it("gives an empty answer for a foreign payload", () => {
    expect(normalizeKeyLimits("<html>")).toMatchObject({
      supported: true,
      budgets: [],
      rate_limits: { rpm: null },
    });
  });
});
