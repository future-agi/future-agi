import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";

import { useBudgetSpend } from "./useBudgetSpend";

// R7-BUDGET (NG-32): the hook the Budgets page's bars read, run for real
// against a mocked axios: one GET /agentcc/spend-summary/ per period, the
// session's one organization picked from the answer.

const mockGet = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
}));

function wrapper({ children }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const answer = (total) => ({
  data: {
    status: true,
    result: {
      orgs: { "org-1": { total_spend: total, per_key: {}, per_user: {} } },
    },
  },
});

describe("useBudgetSpend (R7-BUDGET)", () => {
  // A block body: an arrow returning the mock would be run as a cleanup hook.
  beforeEach(() => {
    mockGet.mockReset();
  });

  it("reads each period's organization spend from spend-summary", async () => {
    mockGet.mockImplementation((url, { params }) =>
      Promise.resolve(answer(params.period === "daily" ? 3 : 40)),
    );
    const { result } = renderHook(() => useBudgetSpend(["daily", "monthly"]), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.data.daily.total_spend).toBe(3);
    expect(result.current.data.monthly.total_spend).toBe(40);
    expect(mockGet).toHaveBeenCalledTimes(2);
    expect(mockGet.mock.calls[0][0]).toMatch(/\/agentcc\/spend-summary\/$/);
    expect(mockGet.mock.calls.map((c) => c[1].params.period).sort()).toEqual([
      "daily",
      "monthly",
    ]);
  });

  it("an organization with no spend yet reads $0", async () => {
    mockGet.mockResolvedValue({ data: { result: { orgs: {} } } });
    const { result } = renderHook(() => useBudgetSpend(["monthly"]), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.data.monthly.total_spend).toBe(0);
  });

  it("keeps what the answer says of the whole organization and of its tags", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          orgs: {},
          organization_spend: 7,
          tag_spend: { "season:winter": 2 },
          tag_spend_since: { "season:summer": "2026-12-26T11:02:00Z" },
        },
      },
    });
    const { result } = renderHook(() => useBudgetSpend(["monthly"]), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.data.monthly).toMatchObject({
      total_spend: 0,
      organization_spend: 7,
      tag_spend: { "season:winter": 2 },
      tag_spend_since: { "season:summer": "2026-12-26T11:02:00Z" },
    });
  });

  it.each([
    ["beside the organization", (live) => ({ orgs: {}, ...live })],
    ["on the organization", (live) => ({ orgs: { "org-1": live } })],
  ])("keeps the live reset and hold given %s", async (_where, result) => {
    mockGet.mockResolvedValue({
      data: {
        result: result({
          reset_at: "2027-01-01T00:00:00Z",
          in_flight_hold_usd: 0.25,
        }),
      },
    });
    const { result: hook } = renderHook(() => useBudgetSpend(["monthly"]), {
      wrapper,
    });
    await waitFor(() => expect(hook.current.isLoading).toBe(false));
    expect(hook.current.data.monthly).toMatchObject({
      resets_at: "2027-01-01T00:00:00Z",
      in_flight_hold_usd: 0.25,
    });
  });

  it("asks for nothing when no org-level budget is set", () => {
    const { result } = renderHook(() => useBudgetSpend([]), { wrapper });
    expect(result.current.data).toEqual({});
    expect(mockGet).not.toHaveBeenCalled();
  });

  it("reports a failed read", async () => {
    mockGet.mockRejectedValue(new Error("403"));
    const { result } = renderHook(() => useBudgetSpend(["monthly"]), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data.monthly).toBeUndefined();
  });
});
