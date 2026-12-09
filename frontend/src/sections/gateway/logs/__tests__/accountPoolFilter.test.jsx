import React from "react";
import { MemoryRouter } from "react-router-dom";
import { renderHook, act } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import useFilters from "../hooks/useFilters";
import { buildFilterParams, requestLogQueryParams } from "../hooks/useRequestLogs";
import { appliedFilterChips } from "../filterChips";

describe("Gateway Logs account_pool_id attribution filter", () => {
  it("parses ?account_pool_id= from URL and removes it cleanly via useFilters", () => {
    const wrapper = ({ children }) => (
      <MemoryRouter
        initialEntries={[
          "/dashboard/gateway/logs?account_pool_id=acc_123&user_id=usr_9&api_key_id=key_7",
        ]}
      >
        {children}
      </MemoryRouter>
    );

    const { result } = renderHook(() => useFilters(), { wrapper });
    expect(result.current.filters).toMatchObject({
      accountPoolId: "acc_123",
      userId: "usr_9",
      apiKeyId: "key_7",
    });
    expect(result.current.activeFilterCount).toBe(3);

    act(() => {
      result.current.setFilter("accountPoolId", null);
    });
    expect(result.current.filters.accountPoolId).toBeUndefined();
    expect(result.current.activeFilterCount).toBe(2);
  });

  it("passes account_pool_id through to request-logs API params", () => {
    const filters = {
      accountPoolId: "acc_123",
      userId: "usr_9",
      apiKeyId: "key_7",
    };
    expect(buildFilterParams(filters)).toMatchObject({
      account_pool_id: "acc_123",
      user_id: "usr_9",
      api_key_id: "key_7",
    });
    expect(requestLogQueryParams(filters)).toMatchObject({
      account_pool_id: "acc_123",
      user_id: "usr_9",
      api_key_id: "key_7",
      ordering: "-started_at",
    });
  });

  it("renders a removable filter chip with reference for accountPoolId", () => {
    const chips = appliedFilterChips({ accountPoolId: "acc_123" });
    expect(chips).toEqual([
      {
        key: "accountPoolId",
        label: "Connected account: this account",
        reference: { value: "acc_123", noun: "account" },
      },
    ]);
  });
});
