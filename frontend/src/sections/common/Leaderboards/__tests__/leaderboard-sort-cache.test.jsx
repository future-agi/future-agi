import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { leaderboardKey, useUpdateLeaderboard } from "../useLeaderboards";

const h = vi.hoisted(() => ({ patch: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, patch: (...args) => h.patch(...args) },
  };
});

afterEach(() => vi.clearAllMocks());

describe("a saved sort", () => {
  it("updates the open board's version at once, keeping its rows", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const rows = [{ run_id: "run" }];
    client.setQueryData(leaderboardKey("board"), {
      data: {
        status: true,
        result: {
          definition: {
            id: "board",
            updated_at: "2026-01-02T03:04:05.000001Z",
            sort: { column: "eval:quality", dir: "desc" },
          },
          rows,
        },
      },
    });
    const definition = {
      id: "board",
      updated_at: "2026-01-02T03:04:06.000002Z",
      sort: { column: "eval:quality", dir: "asc" },
    };
    h.patch.mockResolvedValue({
      data: { status: true, result: { definition, rows: [] } },
    });
    const { result } = renderHook(() => useUpdateLeaderboard(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(() =>
      result.current.mutateAsync({
        id: "board",
        sort: { column: "eval:quality", dir: "asc" },
      }),
    );
    // An Edit opened before the refetch lands seeds from this version, so it
    // is not refused for the user's own sort.
    const cached = client.getQueryData(leaderboardKey("board"));
    expect(cached.data.result.definition).toEqual(definition);
    expect(cached.data.result.rows).toBe(rows);
  });
});
