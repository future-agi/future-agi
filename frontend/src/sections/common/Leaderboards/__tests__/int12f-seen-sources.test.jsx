import React from "react";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import LeaderboardBoard from "../LeaderboardBoard";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({ board: null, save: vi.fn() }));
const visible = { id: "visible", name: "Examples" };
const former = { id: "former", name: "Archived examples" };
const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];
const visibleBoard = (id) => ({
  definition: {
    id,
    name: "Sample board",
    dataset_ids: [visible.id, former.id],
    columns,
    sort: { column: "eval:quality", dir: "desc" },
    run_filter: "",
  },
  datasets: [visible, former],
  columns,
  rows: [],
  unavailable_dataset_count: 0,
});
const unavailableBoard = (id) => ({
  ...visibleBoard(id),
  // The API omits both the name and the ID of a source that can't be opened.
  definition: { ...visibleBoard(id).definition, dataset_ids: [visible.id] },
  datasets: [visible],
  unavailable_dataset_count: 1,
});
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboard: () => ({ data: h.board }),
  useLeaderboardsList: () => ({
    data: [
      {
        ...h.board.definition,
        datasets: h.board.datasets,
        unavailable_dataset_count: h.board.unavailable_dataset_count,
        row_count: 0,
      },
    ],
  }),
  useBoardLeader: () => ({ data: { definition: h.board.definition, columns } }),
  useBoardDatasets: () => ({ data: [visible, former] }),
  useBoardOptions: () => ({ columns, catalog: [], loading: false }),
  useDeleteLeaderboard: () => ({}),
  useCreateLeaderboard: () => ({}),
  useUpdateLeaderboard: () => ({ mutateAsync: h.save }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({ useTags: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

const view = (viewer, boardId, list = false) => (
  <AuthContext.Provider value={{ user: { id: viewer }, authenticated: true }}>
    {list ? <LeaderboardsList /> : <LeaderboardBoard id={boardId} />}
  </AuthContext.Provider>
);
const banner = () => screen.getByTestId("leaderboard-unavailable");
const openDatasets = () => {
  fireEvent.click(
    within(banner()).getByRole("button", { name: "Edit datasets" }),
  );
  return within(screen.getByRole("dialog"));
};

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.clearAllMocks();
});

it("keeps a remembered dataset name in the field without saving it as a selection", async () => {
  h.board = visibleBoard("board-one");
  const { rerender } = render(view("viewer-a", "board-one"));
  h.board = unavailableBoard("board-one");
  rerender(view("viewer-a", "board-one"));
  const dialog = openDatasets();
  const field = dialog
    .getByRole("combobox", { name: "Datasets" })
    .closest(".MuiAutocomplete-root");
  const adornment = within(field).queryByText("Can't open Archived examples");
  expect(adornment).toBeInTheDocument();
  const chip = adornment.closest(".MuiChip-root");
  expect(chip).toHaveClass("MuiChip-outlined", "MuiChip-colorWarning");
  expect(chip).not.toHaveClass("MuiAutocomplete-tag", "MuiChip-deletable");
  fireEvent.click(dialog.getByTestId("leaderboard-editor-remove-hidden"));
  fireEvent.change(dialog.getByRole("textbox", { name: "Name" }), {
    target: { value: "Renamed board" },
  });
  h.save.mockResolvedValueOnce({});
  fireEvent.click(dialog.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(h.save).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Renamed board",
        dataset_ids: [visible.id],
      }),
    ),
  );
});

it("only names an unavailable dataset for the same viewer and board", () => {
  h.board = visibleBoard("board-one");
  const { rerender } = render(view("viewer-a", "board-one"));
  h.board = unavailableBoard("board-one");
  rerender(view("viewer-a", "board-one"));
  expect(banner()).toHaveTextContent("Archived examples");
  openDatasets();
  rerender(view("viewer-b", "board-one"));
  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveTextContent("1 dataset you can't open");
  expect(dialog).not.toHaveTextContent("Archived examples");
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(banner()).toHaveTextContent("1 dataset you can't open");
  expect(banner()).not.toHaveTextContent("Archived examples");

  h.board = unavailableBoard("board-two");
  window.localStorage.setItem(
    "fa.leaderboards.seen-datasets",
    JSON.stringify({ "board-two": { former: former.name } }),
  );
  rerender(view("viewer-a", "board-two"));
  expect(banner()).toHaveTextContent("1 dataset you can't open");
  expect(banner()).not.toHaveTextContent("Archived examples");
});

const unknownReason =
  "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.";
const namedRemoval = `Remove ${former.name} from this leaderboard`;

it("r13-source-name: the list, board, and editor name the remembered dataset and explain the same uncertainty", () => {
  const id = "board-one";
  h.board = visibleBoard(id);
  const { rerender } = render(view("viewer-a", id, true));
  h.board = unavailableBoard(id);
  rerender(view("viewer-a", id, true));
  const chip = within(screen.getByTestId("leaderboards-list-unavailable"))
    .getByText(`Can't open ${former.name}`)
    .closest(".MuiChip-root");
  expect(chip).toHaveAccessibleDescription(unknownReason);

  rerender(view("viewer-a", id));
  expect(banner()).toHaveTextContent(`Can't open ${former.name}`);
  expect(banner()).toHaveTextContent(unknownReason);
  const notice = openDatasets().getByTestId(
    "leaderboard-editor-hidden-sources",
  );
  expect(notice).toHaveTextContent(`Can't open ${former.name}`);
  expect(notice).toHaveTextContent(unknownReason);
});

it.each(["deleted", "not shared"])(
  "r13-source-unknown: the read cannot distinguish a dataset that was %s",
  () => {
    const id = "board-one";
    // Both causes give the viewer the same count-only response.
    h.board = unavailableBoard(id);
    render(view("viewer-a", id));
    expect(banner()).toHaveTextContent("1 dataset you can't open");
    expect(banner()).toHaveTextContent(unknownReason);
    expect(banner()).not.toHaveTextContent(former.name);
    const notice = openDatasets().getByTestId(
      "leaderboard-editor-hidden-sources",
    );
    expect(notice).toHaveTextContent("1 dataset you can't open");
    expect(notice).toHaveTextContent(unknownReason);
  },
);

it("r13-source-remove-board: the board removal names the dataset it affects", () => {
  const id = "board-one";
  h.board = visibleBoard(id);
  const { rerender } = render(view("viewer-a", id));
  h.board = unavailableBoard(id);
  rerender(view("viewer-a", id));
  expect(
    within(banner()).getByTestId("leaderboard-remove-sources"),
  ).toHaveAccessibleName(namedRemoval);
});

it("r13-source-remove-editor: the draft removal names the dataset it affects", () => {
  const id = "board-one";
  h.board = visibleBoard(id);
  const { rerender } = render(view("viewer-a", id));
  h.board = unavailableBoard(id);
  rerender(view("viewer-a", id));
  const dialog = openDatasets();
  const remove = dialog.getByTestId("leaderboard-editor-remove-hidden");
  expect(remove).toHaveAccessibleName(namedRemoval);
  fireEvent.click(remove);
  expect(
    dialog.queryByText(`Can't open ${former.name}`),
  ).not.toBeInTheDocument();
  fireEvent.click(dialog.getByRole("button", { name: "Undo" }));
  expect(dialog.getByRole("button", { name: namedRemoval })).toHaveFocus();
});

it("r13-source-no-id: a remembered UUID is not used as the unavailable dataset name", () => {
  const id = "board-one";
  const uuid = "0537e273-52b4-4da9-882d-ba525638fc05";
  h.board = visibleBoard(id);
  h.board.datasets = [visible, { ...former, name: uuid }];
  const { rerender } = render(view("viewer-a", id));
  h.board = unavailableBoard(id);
  rerender(view("viewer-a", id));
  expect(banner()).not.toHaveTextContent(uuid);
  expect(banner()).toHaveTextContent("1 dataset you can't open");
  openDatasets();
  expect(screen.getByRole("dialog")).not.toHaveTextContent(uuid);
});

it("r13-source-save: remembers the source name from a successful save before the next board read", async () => {
  const id = "board-one";
  h.board = { ...unavailableBoard(id), unavailable_dataset_count: 0 };
  render(view("viewer-a", id));
  fireEvent.click(screen.getByTestId("leaderboard-edit"));
  const dialog = within(screen.getByRole("dialog"));
  fireEvent.mouseDown(dialog.getByRole("combobox", { name: "Datasets" }));
  fireEvent.click(screen.getByRole("option", { name: former.name }));
  h.save.mockResolvedValueOnce({ data: { result: visibleBoard(id) } });
  fireEvent.click(dialog.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(h.save).toHaveBeenCalledWith(
    expect.objectContaining({ dataset_ids: [visible.id, former.id] }),
  );

  cleanup();
  h.board = unavailableBoard(id);
  render(view("viewer-a", id));
  expect(banner()).toHaveTextContent(former.name);
});
