import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useProjectEnvironments } from "../configApi";

const state = vi.hoisted(() => ({
  lastArgs: null,
  read: {
    data: [],
    hasNextPage: false,
    pageCount: 1,
    isFetching: false,
    isError: false,
    isFetchNextPageError: false,
    tryStartNextPage: vi.fn(),
  },
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardFilterValues: (args) => {
    state.lastArgs = args;
    return state.read;
  },
}));

describe("useProjectEnvironments", () => {
  beforeEach(() => {
    state.lastArgs = null;
    state.read = {
      data: [],
      hasNextPage: false,
      pageCount: 1,
      isFetching: false,
      isError: false,
      isFetchNextPageError: false,
      tryStartNextPage: vi.fn(),
    };
  });

  it("reads deployment.environment from the cursor-backed dashboard filter catalog", () => {
    state.read.data = [
      { value: " production " },
      { value: "staging", count: 10 },
      { value: "" },
      { value: "x".repeat(40) },
      { value: null },
    ];

    const { result } = renderHook(() => useProjectEnvironments("proj-1", true));

    expect(state.lastArgs).toEqual({
      propertyId: "custom_attribute:deployment.environment",
      metricName: "deployment.environment",
      metricType: "custom_attribute",
      projectIds: ["proj-1"],
      source: "traces",
      attributeType: "string",
      enabled: true,
    });
    expect(result.current.data).toEqual([
      { value: "production", count: null },
      { value: "staging", count: 10 },
    ]);
    expect(state.read.tryStartNextPage).not.toHaveBeenCalled();
  });

  it("walks additional pages until page cap is reached", () => {
    state.read.hasNextPage = true;
    state.read.pageCount = 2;

    renderHook(() => useProjectEnvironments("proj-1"));
    expect(state.read.tryStartNextPage).toHaveBeenCalledTimes(1);

    state.read.tryStartNextPage.mockClear();
    state.read.pageCount = 4;
    renderHook(() => useProjectEnvironments("proj-1"));
    expect(state.read.tryStartNextPage).not.toHaveBeenCalled();
  });

  it("stops walking pages after a next-page fetch error", () => {
    state.read.hasNextPage = true;
    state.read.pageCount = 1;
    state.read.isFetchNextPageError = true;

    renderHook(() => useProjectEnvironments("proj-1"));
    expect(state.read.tryStartNextPage).not.toHaveBeenCalled();
  });
});
