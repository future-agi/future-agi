// A board whose dataset was deleted (or is no longer shared): the banner's
// Edit datasets opens the editor on its Datasets field, not on Name; a
// dataset this reader saw on the board before is named, not just counted;
// and the banner's Edit datasets is the same outlined button as the list's.
import React from "react";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardBoard from "../LeaderboardBoard";

const renderAsViewer = () =>
  render(
    <AuthContext.Provider
      value={{ authenticated: true, user: { id: "viewer" } }}
    >
      <LeaderboardBoard id="board" />
    </AuthContext.Provider>,
  );

const h = vi.hoisted(() => ({
  board: {},
  options: {},
  datasets: {},
  update: { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false },
  remove: { mutateAsync: vi.fn(), isPending: false },
  create: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboard: () => h.board,
  useUpdateLeaderboard: () => h.update,
  useDeleteLeaderboard: () => h.remove,
  useCreateLeaderboard: () => h.create,
  useBoardDatasets: () => h.datasets,
  useBoardOptions: () => h.options,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const LOADED = "2026-01-02T03:04:05.123456Z";
const initial = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
  updated_at: LOADED,
};
const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];
const board = {
  definition: initial,
  datasets: [{ id: "dataset", name: "Examples" }],
  columns,
  rows: [],
  unranked: [],
  matched: 0,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 1,
};

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  h.board = { data: board, isLoading: false, isError: false, refetch: vi.fn() };
  h.options = { columns, catalog: [], loading: false };
  h.datasets = { data: [{ id: "dataset", name: "Examples" }] };
});
afterEach(cleanup);

const banner = () => screen.getByTestId("leaderboard-unavailable");
const boardWith = (patch) => ({
  data: { ...board, ...patch },
  isLoading: false,
  isError: false,
  refetch: vi.fn(),
});

describe("Edit datasets on a board with a dataset the reader cannot open", () => {
  it("opens the editor on its Datasets field", async () => {
    render(<LeaderboardBoard id="board" />);
    fireEvent.click(
      within(banner()).getByRole("button", { name: "Edit datasets" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("combobox", { name: "Datasets" }),
    ).toHaveFocus();
    expect(
      within(dialog).getByRole("textbox", { name: "Name" }),
    ).not.toHaveFocus();
  });

  it("keeps Edit in the header opening on Name", async () => {
    render(<LeaderboardBoard id="board" />);
    fireEvent.click(screen.getByTestId("leaderboard-edit"));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveFocus();
  });

  it("is an outlined button, as on the list", () => {
    render(<LeaderboardBoard id="board" />);
    const edit = within(banner()).getByRole("button", {
      name: "Edit datasets",
    });
    expect(edit).toHaveClass("MuiButton-outlined");
  });
});

describe("naming the dataset the reader can no longer open", () => {
  it("names a dataset this reader saw on the board before", async () => {
    h.board = boardWith({
      datasets: [
        { id: "dataset", name: "Examples" },
        { id: "legacy", name: "support-qa-legacy" },
      ],
      unavailable_dataset_count: 0,
    });
    renderAsViewer();
    cleanup();
    h.board = boardWith({});
    renderAsViewer();
    expect(banner()).toHaveTextContent("support-qa-legacy");
    expect(
      screen.getByTestId("leaderboard-unavailable-chip"),
    ).toHaveTextContent("Can't open support-qa-legacy");
    fireEvent.click(
      within(banner()).getByRole("button", { name: "Edit datasets" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByTestId("leaderboard-editor-hidden-sources"),
    ).toHaveTextContent("Can't open support-qa-legacy");
  });

  it("counts it when this reader never saw it", () => {
    render(<LeaderboardBoard id="board" />);
    expect(banner()).toHaveTextContent("1 dataset you can't open");
    expect(banner()).not.toHaveTextContent("support-qa-legacy");
  });

  it("forgets a dataset taken off the board while none is hidden", () => {
    h.board = boardWith({
      datasets: [
        { id: "dataset", name: "Examples" },
        { id: "legacy", name: "support-qa-legacy" },
      ],
      unavailable_dataset_count: 0,
    });
    renderAsViewer();
    cleanup();
    h.board = boardWith({ unavailable_dataset_count: 0 });
    renderAsViewer();
    cleanup();
    h.board = boardWith({});
    renderAsViewer();
    expect(banner()).toHaveTextContent("1 dataset you can't open");
    expect(banner()).not.toHaveTextContent("support-qa-legacy");
  });
});
