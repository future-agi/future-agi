// The server takes a board's create, edit and delete from people who can write
// to the workspace only (BoardView.writable). Read-only roles read the boards
// without those write controls offered.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardBoard from "../LeaderboardBoard";
import LeaderboardsList from "../LeaderboardsList";
import { VIEWER_LEADERBOARD_REASON } from "../useCanEditLeaderboards";

const h = vi.hoisted(() => ({ list: {}, board: {}, leader: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useLeaderboard: () => h.board,
  useBoardLeader: () => h.leader,
  useBoardDatasets: () => ({ data: [] }),
  useBoardOptions: () => ({ columns: [], catalog: [], loading: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// BoardReadSerializer and BoardSummarySerializer
// (futureagi/model_hub/serializers/leaderboards.py).
const definition = {
  id: "b1",
  name: "Release board",
  dataset_ids: ["d1"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
  updated_at: "2026-01-02T00:00:00Z",
};
const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];
const summary = {
  id: "b1",
  name: "Release board",
  datasets: [{ id: "d1", name: "Support" }],
  columns: definition.columns,
  sort: definition.sort,
  row_count: 3,
  created_by: "Ada Lovelace",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  unavailable_dataset_count: 1,
  read_error: null,
};
const board = {
  definition,
  datasets: [{ id: "d1", name: "Support" }],
  columns,
  rows: [],
  unranked: [],
  matched: 0,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 1,
};

const READERS = ["workspace_viewer", "Viewer", "workspace_operator"];
// Undefined: the role has not loaded yet.
const WRITERS = [
  "workspace_member",
  "Member",
  "workspace_admin",
  "Owner",
  undefined,
];

const renderAs = (role, page) =>
  render(
    <AuthContext.Provider
      value={{ authenticated: true, user: { id: "u1" }, role }}
    >
      {page}
    </AuthContext.Provider>,
  );

beforeEach(() => {
  h.list = { data: [summary], isLoading: false };
  h.leader = {
    isLoading: false,
    data: { leader: null, columns, definition },
  };
  h.board = { data: board, isLoading: false, isError: false, refetch: vi.fn() };
});
afterEach(cleanup);

const rowMenu = () => {
  fireEvent.click(
    screen.getByRole("button", { name: "Release board actions" }),
  );
  return within(screen.getByRole("menu"));
};
const boardMenu = () => {
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
  return within(screen.getByRole("menu"));
};

describe.each(READERS)("leaderboards for %s", (role) => {
  it("hides New, Edit and Delete on the list", () => {
    renderAs(role, <LeaderboardsList />);
    expect(screen.queryByTestId("leaderboards-new")).toBeNull();
    expect(screen.queryByTestId("leaderboards-list-edit-sources")).toBeNull();

    const menu = rowMenu();
    expect(menu.getByRole("menuitem", { name: "Open" })).not.toHaveAttribute(
      "aria-disabled",
    );
    ["Edit", "Delete"].forEach((name) =>
      expect(menu.queryByRole("menuitem", { name })).toBeNull(),
    );
  });

  it("hides the first board and its templates and notes view access", () => {
    h.list = { data: [], isLoading: false };
    renderAs(role, <LeaderboardsList />);
    expect(
      screen.queryByRole("button", { name: "New leaderboard" }),
    ).toBeNull();
    expect(screen.queryAllByTestId(/^leaderboards-template-/)).toHaveLength(0);
    expect(screen.getByText(/You have view access/)).toBeInTheDocument();
  });

  it("hides Edit, Delete and the source repairs on a board", () => {
    renderAs(role, <LeaderboardBoard id="b1" />);
    [
      "leaderboard-edit",
      "leaderboard-edit-sources",
      "leaderboard-remove-sources",
    ].forEach((id) => expect(screen.queryByTestId(id)).toBeNull());
    expect(screen.getByTestId("leaderboard-copy-link")).toBeEnabled();
    expect(boardMenu().queryByRole("menuitem", { name: "Delete" })).toBeNull();
  });

  it("hides Delete on a board that cannot be read", () => {
    h.board = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: { statusCode: 400, result: "Too many runs" },
      refetch: vi.fn(),
    };
    renderAs(role, <LeaderboardBoard id="b1" />);
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
  });
});

describe.each(WRITERS)("leaderboards for %s", (role) => {
  it("offers New, Edit and Delete on the list", () => {
    renderAs(role, <LeaderboardsList />);
    expect(screen.queryByLabelText(VIEWER_LEADERBOARD_REASON)).toBeNull();
    expect(screen.getByTestId("leaderboards-list-edit-sources")).toBeEnabled();
    const menu = rowMenu();
    fireEvent.click(menu.getByRole("menuitem", { name: "Delete" }));
    expect(screen.getByText("Delete “Release board”?")).toBeInTheDocument();
  });

  it("opens the editor from New leaderboard", () => {
    renderAs(role, <LeaderboardsList />);
    fireEvent.click(screen.getByTestId("leaderboards-new"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("offers Edit, Delete and the source repairs on a board", () => {
    renderAs(role, <LeaderboardBoard id="b1" />);
    [
      "leaderboard-edit",
      "leaderboard-edit-sources",
      "leaderboard-remove-sources",
    ].forEach((id) => expect(screen.getByTestId(id)).toBeEnabled());
    fireEvent.click(boardMenu().getByRole("menuitem", { name: "Delete" }));
    expect(screen.getByText("Delete “Release board”?")).toBeInTheDocument();
  });
});
