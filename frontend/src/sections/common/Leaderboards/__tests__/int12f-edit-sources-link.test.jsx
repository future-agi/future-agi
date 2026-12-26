import React from "react";
import { Route, Routes } from "react-router-dom";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import LeaderboardBoard from "../LeaderboardBoard";
import LeaderboardsList from "../LeaderboardsList";
import { leaderboardHref } from "../leaderboardModel";

const state = vi.hoisted(() => ({ board: {} }));
const id = "4ea5e06e-bee7-406d-bb39-186f480cc76b";
const listPath = "/dashboard/develop/leaderboards";
const datasets = [{ id: "visible", name: "Examples" }];
const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];
const board = {
  definition: {
    id,
    name: "Sample board",
    dataset_ids: ["visible"],
    columns,
    sort: { column: "eval:quality", dir: "desc" },
    run_filter: "",
  },
  datasets,
  columns,
  rows: [],
  unavailable_dataset_count: 1,
};
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => ({
    data: [
      { id, name: "Sample board", datasets, unavailable_dataset_count: 1 },
    ],
  }),
  useBoardLeader: () => ({ isLoading: true }),
  useLeaderboard: () => state.board,
  useBoardDatasets: () => ({ data: datasets }),
  useBoardOptions: () => ({ columns, catalog: [], loading: false }),
  useDeleteLeaderboard: () => ({}),
  useCreateLeaderboard: () => ({}),
  useUpdateLeaderboard: () => ({}),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({ useTags: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const routes = () => (
  <Routes>
    <Route path={listPath} element={<LeaderboardsList />} />
    <Route path={leaderboardHref(id)} element={<LeaderboardBoard id={id} />} />
  </Routes>
);

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

it.each([390, 1440])(
  "opens Datasets after one fallback link click at %i px",
  async (width) => {
    vi.stubGlobal("matchMedia", (media) => ({
      matches: width === 390 && /max-width/.test(media),
      media,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
    }));
    window.history.replaceState(null, "", listPath);
    state.board = { isLoading: true };
    const { rerender } = render(routes());
    fireEvent.click(screen.getByRole("link", { name: "Edit datasets" }));
    expect(window.location.pathname).toBe(leaderboardHref(id));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    state.board = { data: board };
    rerender(routes());
    expect(screen.queryByRole("dialog")).toBeInTheDocument();
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByRole("combobox", { name: "Datasets" }),
    ).toHaveFocus();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    rerender(routes());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  },
);
