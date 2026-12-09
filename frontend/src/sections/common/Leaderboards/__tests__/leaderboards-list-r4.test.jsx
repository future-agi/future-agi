import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({ list: {}, refetch: vi.fn() }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardLeader: () => ({ isLoading: false, data: null }),
  useBoardDatasets: () => ({ data: [] }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useBoardOptions: () => ({ columns: [], catalog: [], loading: false }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

beforeEach(() => {
  vi.useFakeTimers();
  h.refetch = vi.fn();
  h.list = { data: undefined, isLoading: true, refetch: h.refetch };
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("list that does not answer", () => {
  it("shows the skeleton at first, with no error", () => {
    render(<LeaderboardsList />);
    expect(screen.getByLabelText("Loading leaderboards")).toBeInTheDocument();
    expect(screen.queryByTestId("leaderboards-load-error")).toBeNull();
  });

  it("swaps an endless skeleton for the error state after 15 seconds", () => {
    render(<LeaderboardsList />);
    act(() => vi.advanceTimersByTime(15_100));
    const err = screen.getByTestId("leaderboards-load-error");
    expect(err).toHaveTextContent(/taking too long/i);
    expect(screen.queryByLabelText("Loading leaderboards")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(h.refetch).toHaveBeenCalled();
  });

  it("offers Try again when the read fails outright", () => {
    h.list = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("boom"),
      refetch: h.refetch,
    };
    render(<LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-load-error")).toHaveTextContent(
      "Could not load leaderboards",
    );
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(h.refetch).toHaveBeenCalled();
  });
});
