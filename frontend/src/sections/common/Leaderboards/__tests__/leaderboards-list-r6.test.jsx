// The list never shows raw server text; a status shows only when the server
// sent one; the phone button reads as it does everywhere else.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({ list: {} }));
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

const serverError = (status, text) =>
  Object.assign(new Error(text), {
    response: { status, data: { result: text } },
  });
const setPhone = (on) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: on && /max-width/.test(query),
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
};

beforeEach(() => {
  setPhone(false);
  h.list = {
    data: undefined,
    isLoading: false,
    isError: true,
    error: serverError(500, "boom"),
    refetch: vi.fn(),
  };
});
afterEach(cleanup);

describe("leaderboards list error words", () => {
  it("shows the shared retry copy and never the server's text", () => {
    render(<LeaderboardsList />);
    const alert = screen.getByTestId("leaderboards-load-error");
    expect(alert).toHaveTextContent("Try again in a moment.");
    expect(alert).not.toHaveTextContent("boom");
  });

  it("shows the status as muted secondary text when the server sent one", () => {
    render(<LeaderboardsList />);
    expect(screen.getByText("Error 500")).toBeInTheDocument();
  });

  it("shows no status when none came back", () => {
    h.list.error = new Error("boom");
    render(<LeaderboardsList />);
    expect(screen.queryByText(/Error \d+/)).toBeNull();
    expect(screen.getByTestId("leaderboards-load-error")).not.toHaveTextContent(
      "boom",
    );
  });

  it("keeps raw text out of a failed refresh as well", () => {
    h.list = {
      ...h.list,
      data: [],
    };
    render(<LeaderboardsList />);
    const alert = screen.getByTestId("leaderboards-refresh-error");
    expect(alert).toHaveTextContent("Try again in a moment.");
    expect(alert).not.toHaveTextContent("boom");
  });
});

describe("the new button on a phone", () => {
  it("reads New leaderboard, as it does on a wide screen", () => {
    setPhone(true);
    h.list = {
      data: [{ id: "b1", name: "Release", columns: [], datasets: [] }],
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };
    render(<LeaderboardsList />);
    const button = screen.getByRole("button", { name: "New leaderboard" });
    expect(button).toHaveTextContent("New leaderboard");
  });
});
