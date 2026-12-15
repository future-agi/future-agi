import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";

const state = vi.hoisted(() => ({
  boards: [],
  isLoading: false,
  isError: false,
  error: null,
  refetch: vi.fn(),
}));

vi.mock("../useLeaderboards", () => ({
  useLeaderboardsList: () => ({
    data: state.isError ? undefined : state.boards,
    isLoading: state.isLoading,
    isError: state.isError,
    error: state.error,
    refetch: state.refetch,
  }),
  useDeleteLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("../LeaderboardEditor", () => ({ default: () => null }));
vi.mock("../LeaderboardLeader", () => ({
  default: () => null,
  useRowLeader: () => ({ state: "idle", read: null }),
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
}));

const BOARDS = [
  {
    id: "lb-1",
    name: "Quality Board",
    datasets: [{ id: "ds-1", name: "Demo-dataset" }],
    columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
    sort: { column: "eval:quality", dir: "desc" },
    run_count: 3,
    updated_at: "2026-12-10T10:00:00Z",
    definition: { id: "lb-1", name: "Quality Board" },
  },
  {
    id: "lb-2",
    name: "Latency Board",
    datasets: [{ id: "ds-1", name: "Demo-dataset" }],
    columns: [{ key: "ops:latency", label: "Latency", kind: "ops" }],
    sort: { column: "ops:latency", dir: "asc" },
    run_count: 2,
    updated_at: "2026-12-10T09:00:00Z",
    definition: { id: "lb-2", name: "Latency Board" },
  },
];

beforeEach(() => {
  state.boards = BOARDS;
  state.isLoading = false;
  state.isError = false;
  state.error = null;
  state.refetch.mockReset();
});

describe("OME-1632: LeaderboardsList uses shared ListToolbar, FormSearchField, Solar icons, and ErrorState", () => {
  it("renders ListToolbar + FormSearchField with Solar icons only, and supports / focus and Escape clear/blur", () => {
    render(<LeaderboardsList />);

    expect(screen.getByTestId("leaderboards-list-toolbar")).toBeInTheDocument();
    const searchInput = screen.getByLabelText("Search leaderboards");
    expect(searchInput).toBeInTheDocument();

    const icons = screen
      .getAllByTestId("iconify")
      .map((el) => el.getAttribute("data-icon"));
    expect(icons).toContain("solar:magnifer-linear");
    expect(icons).toContain("solar:menu-dots-bold");
    expect(icons).toContain("solar:tuning-2-linear");
    expect(
      icons.filter((name) => /^(mdi|eva|mingcute):/.test(name || "")),
    ).toEqual([]);

    expect(document.activeElement).not.toBe(searchInput);
    fireEvent.keyDown(document, { key: "/" });
    expect(document.activeElement).toBe(searchInput);

    fireEvent.change(searchInput, { target: { value: "Latency" } });
    expect(screen.getByText("Latency Board")).toBeInTheDocument();
    expect(screen.queryByText("Quality Board")).not.toBeInTheDocument();
    expect(
      screen
        .getAllByTestId("iconify")
        .map((el) => el.getAttribute("data-icon")),
    ).toContain("solar:close-circle-linear");

    fireEvent.keyDown(searchInput, { key: "Escape" });
    expect(searchInput).toHaveValue("");
    expect(screen.getByText("Quality Board")).toBeInTheDocument();
    expect(document.activeElement).toBe(searchInput);

    fireEvent.keyDown(searchInput, { key: "Escape" });
    expect(document.activeElement).not.toBe(searchInput);
  });

  it("renders the shared ListLoadError / ErrorState on load failure and retries", () => {
    state.isError = true;
    state.error = { response: { status: 500 } };

    render(<LeaderboardsList />);

    expect(screen.getByTestId("leaderboards-load-error")).toBeInTheDocument();
    expect(screen.getByTestId("error-state")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Try again/i }));
    expect(state.refetch).toHaveBeenCalledTimes(1);
  });
});
