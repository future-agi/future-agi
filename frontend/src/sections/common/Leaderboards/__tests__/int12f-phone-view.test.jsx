import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import LeaderboardsList from "../LeaderboardsList";

vi.mock("../LeaderboardEditor", () => ({ default: () => null }));
vi.mock("../useLeaderboards", () => ({
  useLeaderboardsList: () => ({
    data: [
      {
        id: "sample",
        name: "Sample board",
        datasets: [{ id: "alpha", name: "Alpha source" }],
        row_count: 3,
        created_at: "2026-01-01T00:00:00Z",
      },
    ],
  }),
  useBoardLeader: () => ({ data: undefined }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const card = () => within(screen.getByTestId("leaderboards-list-row"));

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

it("uses the saved View settings on a 390 px card", () => {
  vi.stubGlobal("matchMedia", (media) => ({
    matches: /max-width/.test(media),
    media,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
  window.localStorage.setItem(
    "fa.layout.proto-user.leaderboardList",
    JSON.stringify({ v: 1, columns: { visible: { updated: false } } }),
  );
  render(<LeaderboardsList />);
  expect(card().queryByText(/^Updated /)).not.toBeInTheDocument();
  expect(
    card().getByRole("link", { name: "Sample board" }),
  ).toBeInTheDocument();
  expect(
    card().getByRole("button", { name: "Sample board actions" }),
  ).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "View options" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Show Updated" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Show Datasets" }));
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  expect(card().getByText(/^Updated /)).toBeInTheDocument();
  expect(card().queryByText("Alpha source")).not.toBeInTheDocument();
});
