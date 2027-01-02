import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "src/utils/test-utils";

import AccountPoolRow from "../AccountPoolRow";
import LiveQuotaSummaryPanel from "../LiveQuotaSummaryPanel";
import {
  useDeleteOAuthClientConfig,
  useRefreshPoolUsage,
} from "../hooks/useAccountPools";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: api,
}));

const HOUR = 3600 * 1000;
const inMs = (ms) => new Date(Date.now() + ms + 500).toISOString();
const account = (extra) => ({
  id: "a1",
  provider: "anthropic",
  label: "Claude",
  auth_type: "oauth",
  scope: "personal",
  status: "active",
  ...extra,
});
const row = (extra) =>
  render(
    <AccountPoolRow
      mobile
      account={account(extra)}
      onToggleScope={vi.fn()}
      onRemove={vi.fn()}
    />,
  );

describe("an account's quota cell", () => {
  it("shows each subscription window with its share used and its reset", () => {
    row({
      quota: {
        windows: [
          { name: "5h", used_pct: 42, reset_at: inMs(2 * HOUR) },
          { name: "7d", used_pct: 18, reset_at: inMs(102 * HOUR) },
        ],
      },
    });
    expect(screen.getByTestId("pool-window-a1-5h")).toHaveTextContent(
      "5h: 42% · Resets in 2h",
    );
    expect(screen.getByTestId("pool-window-a1-7d")).toHaveTextContent(
      "7d: 18% · Resets in 4d 6h",
    );
    expect(screen.queryByText("Awaiting live usage")).toBeNull();
  });

  it("shows used and cap of the limits set here, with their next reset", () => {
    row({
      daily_token_cap: 10000,
      monthly_usd_cap: 20,
      quota: { daily_tokens_used: 2500, monthly_usd_used: 1.5 },
    });
    const cell = screen.getByTestId("pool-quota-cell-a1");
    expect(cell).toHaveTextContent(/2\.5K \/ 10\.0K tokens\/day · Reset/);
    expect(cell).toHaveTextContent(/\$1\.50 \/ \$20\/month · Reset/);
  });

  it("names a used-up subscription and its real reset, not a short 429", () => {
    row({
      status: "cooling",
      quota: {
        cooldown_until: inMs(3 * HOUR + 12 * 60 * 1000),
        cooldown_reason: "usage_limit_reached",
      },
    });
    expect(
      screen.getByText("Usage limit reached · Resets in 3h 12m"),
    ).toBeInTheDocument();
  });

  it("tells waiting for the first request from having no cap", () => {
    const view = row({ quota: { total_requests: 0 } });
    expect(screen.getByText("Awaiting live usage")).toBeInTheDocument();
    view.unmount();
    row({ quota: { total_requests: 4 } });
    expect(screen.getByText("No cap configured")).toBeInTheDocument();
  });
});

describe("LiveQuotaSummaryPanel", () => {
  it("lists plan, windows and per-minute limits, and refreshes on request", () => {
    const onRefreshUsage = vi.fn();
    render(
      <LiveQuotaSummaryPanel
        accounts={[
          account({
            plan_type: "max",
            quota: {
              windows: [{ name: "5h", used_pct: 95, reset_at: inMs(HOUR) }],
              rpm_limit: 100,
              rpm_remaining: 80,
            },
          }),
        ]}
        onRefreshUsage={onRefreshUsage}
      />,
    );
    const card = screen.getByTestId("live-quota-account-a1");
    expect(card).toHaveTextContent("Max");
    expect(card).toHaveTextContent("5h: 95% · Resets in 1h");
    expect(card).toHaveTextContent("80/100 RPM");
    fireEvent.click(screen.getByTestId("live-quota-refresh-btn"));
    expect(onRefreshUsage).toHaveBeenCalledTimes(1);
  });
});

describe("routes an older server does not have", () => {
  const wrapper = ({ children }) => (
    <QueryClientProvider client={new QueryClient()}>
      {children}
    </QueryClientProvider>
  );
  beforeEach(() => vi.clearAllMocks());

  it.each([
    [useRefreshPoolUsage, "post", "/agentcc/account-pools/a1/usage/refresh/"],
    [
      useDeleteOAuthClientConfig,
      "delete",
      "/agentcc/account-pools/oauth/client-config/a1/",
    ],
  ])(
    "%o answers unsupported on 404 and fails on 500",
    async (hook, verb, url) => {
      api[verb].mockRejectedValueOnce({ statusCode: 404 });
      const { result } = renderHook(() => hook(), { wrapper });
      await expect(result.current.mutateAsync("a1")).resolves.toEqual({
        supported: false,
      });
      expect(api[verb].mock.calls[0][0]).toBe(url);
      api[verb].mockRejectedValueOnce({ statusCode: 500 });
      await waitFor(() =>
        expect(result.current.mutateAsync("a1")).rejects.toEqual({
          statusCode: 500,
        }),
      );
    },
  );

  it("rejects a 502 from the usage refresh route", async () => {
    api.post.mockRejectedValueOnce({ statusCode: 502 });
    const { result } = renderHook(() => useRefreshPoolUsage(), { wrapper });

    await expect(result.current.mutateAsync("a1")).rejects.toEqual({
      statusCode: 502,
    });
  });
});
