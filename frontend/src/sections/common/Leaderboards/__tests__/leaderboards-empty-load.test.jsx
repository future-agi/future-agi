import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";
import LeaderboardsEmpty from "../LeaderboardsEmpty";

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
  h.refetch = vi.fn();
  h.list = { data: undefined, isLoading: true, refetch: h.refetch };
});
afterEach(cleanup);

describe("first load of the Leaderboards list", () => {
  it("shows a visible loading region and no header button", () => {
    render(<LeaderboardsList />);
    expect(screen.queryByTestId("leaderboards-new")).toBeNull();
    const region = screen.getByTestId("leaderboards-list-loading");
    expect(region).toHaveAttribute("aria-label", "Loading leaderboards");
    expect(region).toBeVisible();
  });

  it("ends with exactly one New leaderboard button, the empty state's", () => {
    const { rerender } = render(<LeaderboardsList />);
    h.list = { data: [], isLoading: false, refetch: h.refetch };
    rerender(<LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("leaderboards-list-loading")).toBeNull();
    expect(
      screen.getAllByRole("button", { name: "New leaderboard" }),
    ).toHaveLength(1);
    expect(screen.queryByTestId("leaderboards-new")).toBeNull();
  });

  it("keeps the header button next to a hard read error", () => {
    h.list = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("boom"),
      refetch: h.refetch,
    };
    render(<LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-new")).toBeInTheDocument();
    expect(screen.getByTestId("leaderboards-load-error")).toBeInTheDocument();
  });

  it("keeps the header button once a board exists", () => {
    h.list = {
      data: [{ id: "b1", name: "Board one", rules: {} }],
      isLoading: false,
      refetch: h.refetch,
    };
    render(<LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-new")).toBeInTheDocument();
  });
});

describe("empty example card", () => {
  it("marks only the first row with the board's best star", () => {
    render(<LeaderboardsEmpty onNew={() => {}} onTemplate={() => {}} />);
    const card = screen.getByTestId("leaderboards-empty-preview");
    const marks = within(card).getAllByTestId("leaderboard-best-marker");
    expect(marks).toHaveLength(1);
    expect(marks[0]).toHaveAttribute("aria-label", "Best run in this example");
    const firstRow = within(card).getByText(
      "gpt-4o · concise-v2",
    ).parentElement;
    expect(firstRow).toContainElement(marks[0]);
  });
});
