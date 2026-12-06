import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import DevelopDetailProvider from "../DevelopDetailProvider";
import { useDevelopDetailContext } from "../Context/DevelopDetailContext";

const renderProvider = () => {
  const queryClient = new QueryClient();
  const invalidateQueries = vi.spyOn(queryClient, "invalidateQueries");
  const { result } = renderHook(() => useDevelopDetailContext(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <DevelopDetailProvider>{children}</DevelopDetailProvider>
      </QueryClientProvider>
    ),
  });
  return { context: result, invalidateQueries };
};

const gridApi = ({ destroyed = false } = {}) => ({
  isDestroyed: () => destroyed,
  refreshServerSide: vi.fn(),
});

describe("DevelopDetailProvider refreshGrid", () => {
  it("still invalidates the rows when the grid has not mounted yet", () => {
    const { context, invalidateQueries } = renderProvider();
    const refetchTable = vi.fn();
    act(() => context.current.setRefetchTable(refetchTable));

    expect(() => context.current.refreshGrid()).not.toThrow();

    // The grid that mounts later reads fresh rows instead of cached ones.
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["dataset-detail"],
    });
    expect(refetchTable).toHaveBeenCalledTimes(1);
  });

  it("refreshes a mounted grid", () => {
    const { context } = renderProvider();
    const api = gridApi();
    act(() => context.current.setGridApi(api));

    context.current.refreshGrid();

    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
  });

  it("does not call into a grid that has unmounted", () => {
    const { context, invalidateQueries } = renderProvider();
    // After unmount the provider still holds the grid's destroyed API.
    const api = gridApi({ destroyed: true });
    act(() => context.current.setGridApi(api));

    expect(() => context.current.refreshGrid()).not.toThrow();

    expect(api.refreshServerSide).not.toHaveBeenCalled();
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["dataset-detail"],
    });
  });
});
