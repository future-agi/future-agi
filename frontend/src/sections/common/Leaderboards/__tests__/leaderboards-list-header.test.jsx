import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({ list: {} }));
vi.mock("../useLeaderboards", () => ({
  useBoardDatasets: () => ({ data: [] }),
  useLeaderboardsList: () => h.list,
  useBoardLeader: () => ({ isLoading: true }),
  useBoardOptions: () => ({ columns: [], catalog: [], loading: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  boardErrorOf: (e) => ({ message: e.message, errors: {} }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const board = { id: "b1", name: "Release", datasets: [], row_count: 2 };
const phoneQuery = (matches) => (query) => ({
  matches: matches && query.includes("max-width:639"),
  media: query,
  addListener: () => {},
  removeListener: () => {},
  addEventListener: () => {},
  removeEventListener: () => {},
});

beforeEach(() => {
  h.list = { data: [board], isLoading: false };
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

describe("list page header", () => {
  it("is the Datasets-style heading with the agreed subtitle", () => {
    render(<LeaderboardsList />);
    expect(
      screen.getByRole("heading", { level: 1, name: "Leaderboards" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Rank experiment runs across datasets by the evals you choose. New runs that match your filter appear automatically.",
      ),
    ).toBeInTheDocument();
  });

  it("says what the page is in one crisp line under the heading", () => {
    render(<LeaderboardsList />);
    const tagline = screen.getByTestId("leaderboards-subtitle");
    expect(tagline).toHaveTextContent(
      "Auto-ranked comparison of your Experiment Runs across Datasets",
    );
    expect(tagline.textContent).not.toMatch(/\n/);
  });

  it("has a primary New leaderboard button that opens the editor", () => {
    render(<LeaderboardsList />);
    fireEvent.click(screen.getByRole("button", { name: "New leaderboard" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("keeps the full New leaderboard label on a phone", () => {
    window.matchMedia = phoneQuery(true);
    render(<LeaderboardsList />);
    const button = screen.getByRole("button", { name: "New leaderboard" });
    expect(button).toHaveAttribute("data-testid", "leaderboards-new");
    expect(button).toHaveTextContent(/^New leaderboard$/);
  });
});
