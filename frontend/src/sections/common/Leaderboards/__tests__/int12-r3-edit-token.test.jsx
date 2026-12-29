// Edit datasets on a board with a dataset the reader can no longer open:
// the Datasets field's token names it as the warning under it does.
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
  // The rule still lists the dataset the reader can no longer open.
  dataset_ids: ["dataset", "legacy"],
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

const openEditor = async () => {
  fireEvent.click(
    within(banner()).getByRole("button", { name: "Edit datasets" }),
  );
  return screen.findByRole("dialog");
};
const datasetTokens = (dialog) =>
  within(dialog)
    .getByRole("combobox", { name: "Datasets" })
    .closest(".MuiAutocomplete-root")
    .querySelectorAll(".MuiAutocomplete-tag");
const tokens = (dialog) => [...datasetTokens(dialog)].map((t) => t.textContent);

describe("the Datasets field token for a dataset the reader cannot open", () => {
  it("names the dataset this reader saw, as the warning under it does", async () => {
    h.board = boardWith({
      datasets: [
        { id: "dataset", name: "Examples" },
        { id: "legacy", name: "support-qa-legacy" },
      ],
      unavailable_dataset_count: 0,
    });
    renderAsViewer();
    cleanup();
    // A read omits the unavailable dataset ID; the warning is not a tag.
    h.board = boardWith({
      definition: { ...initial, dataset_ids: ["dataset"] },
    });
    renderAsViewer();
    const dialog = await openEditor();
    const field = within(dialog)
      .getByRole("combobox", { name: "Datasets" })
      .closest(".MuiAutocomplete-root");
    const warning = within(field).getByText("Can't open support-qa-legacy");
    expect(warning.closest(".MuiChip-root")).toHaveClass(
      "MuiChip-colorWarning",
    );
    // One wording: the adornment reads exactly as the warning under the field.
    expect(
      within(dialog).getAllByText("Can't open support-qa-legacy"),
    ).toHaveLength(2);
    expect(tokens(dialog)).toEqual(["Examples"]);
  });

  it("keeps the generic words when this reader never saw it", async () => {
    render(<LeaderboardBoard id="board" />);
    const dialog = await openEditor();
    expect(tokens(dialog)).toContain("Dataset you can't open");
  });
});
