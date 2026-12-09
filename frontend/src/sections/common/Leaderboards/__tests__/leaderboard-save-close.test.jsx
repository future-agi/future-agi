// A saved edit resolves as soon as the server stores it, so the editor closes
// and says "Leaderboard saved" while the board's rows are read again.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useUpdateLeaderboard } from "../useLeaderboards";

const h = vi.hoisted(() => ({ patch: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, patch: (...args) => h.patch(...args) },
  };
});

afterEach(() => vi.clearAllMocks());

describe("saving an edit", () => {
  it("resolves without waiting for the board to be read again", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    // The re-read of every leaderboard query takes as long as it takes.
    const reread = vi
      .spyOn(client, "invalidateQueries")
      .mockReturnValue(new Promise(() => {}));
    h.patch.mockResolvedValue({
      data: {
        status: true,
        result: { definition: { id: "board", updated_at: "later" } },
      },
    });
    const { result } = renderHook(() => useUpdateLeaderboard(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    let outcome;
    await act(async () => {
      outcome = await Promise.race([
        result.current
          .mutateAsync({ id: "board", name: "Renamed" })
          .then(() => "saved"),
        new Promise((resolve) => setTimeout(() => resolve("waiting"), 500)),
      ]);
    });
    expect(outcome).toBe("saved");
    expect(reread).toHaveBeenCalled();
  });
});
