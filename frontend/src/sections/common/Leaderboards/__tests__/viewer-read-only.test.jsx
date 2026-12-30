// A Viewer is refused every leaderboard write by the server (403), so the
// pages offer none: before, New, Edit and Delete showed and failed on Save.
import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import LeaderboardBoard from "../LeaderboardBoard";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({ list: {}, board: {}, editor: vi.fn() }));
vi.mock("../useLeaderboards", async (importOriginal) => {
  const idle = { mutateAsync: vi.fn(), mutate: vi.fn(), forget: vi.fn() };
  return {
    ...(await importOriginal()),
    useLeaderboardsList: () => h.list,
    useBoardLeader: () => ({ data: h.board.data, isLoading: false }),
    useLeaderboard: () => h.board,
    useUpdateLeaderboard: () => idle,
    useDeleteLeaderboard: () => idle,
  };
});
vi.mock("../LeaderboardEditor", () => ({
  default: ({ open }) => (open ? <div data-testid="editor" /> : null),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../seenDatasets", () => ({ useHiddenDatasetNames: () => [] }));

const ID = "11111111-1111-4111-8111-111111111111";
const board = {
  id: ID,
  name: "Release",
  dataset_ids: ["d"],
  datasets: [{ id: "d", name: "Alpha" }],
  columns: [{ key: "ops:latency", name: "Latency", unit: "ms" }],
  run_filter: "",
  sort: { column: "ops:latency", dir: "asc" },
  unavailable_dataset_count: 1,
  row_count: 0,
};

const As = ({ role, children }) => (
  <AuthContext.Provider
    value={{ role, user: { id: "u" }, authenticated: true }}
  >
    {children}
  </AuthContext.Provider>
);
As.propTypes = { role: PropTypes.string, children: PropTypes.node };
const renderAs = (role, page) => render(<As role={role}>{page}</As>);

beforeEach(() => {
  h.list = { data: [board], isLoading: false, isError: false };
  h.board = {
    isLoading: false,
    isError: false,
    data: { ...board, definition: board, rows: [] },
    refetch: vi.fn(),
  };
});

describe.each(["Viewer", "workspace_viewer"])("as %s", (role) => {
  it("the list offers Open and Copy link only", () => {
    renderAs(role, <LeaderboardsList />);
    expect(screen.queryByTestId("leaderboards-new")).toBeNull();
    expect(screen.queryByTestId("leaderboards-list-edit-sources")).toBeNull();
    fireEvent.click(screen.getAllByTestId("leaderboards-list-row-menu")[0]);
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual(["Open", "Copy link"]);
  });

  it("the empty list says who can create one", () => {
    h.list = { data: [], isLoading: false, isError: false };
    renderAs(role, <LeaderboardsList />);
    expect(screen.queryByText("New leaderboard")).toBeNull();
    expect(screen.queryAllByTestId(/leaderboards-template-/)).toHaveLength(0);
    expect(screen.getByText(/You have view access/)).toBeVisible();
  });

  it("a board has no Edit, Edit datasets or Delete", () => {
    renderAs(role, <LeaderboardBoard id={ID} />);
    expect(screen.queryByTestId("leaderboard-edit")).toBeNull();
    expect(screen.queryByTestId("leaderboard-edit-sources")).toBeNull();
    fireEvent.click(screen.getByTestId("leaderboard-more-actions"));
    expect(screen.getByTestId("leaderboard-export-csv")).toBeVisible();
    expect(screen.queryByTestId("leaderboard-delete")).toBeNull();
  });
});

describe("as a Member", () => {
  it("keeps every control", () => {
    const { unmount } = renderAs("Member", <LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-new")).toBeVisible();
    fireEvent.click(screen.getAllByTestId("leaderboards-list-row-menu")[0]);
    expect(screen.getByTestId("leaderboards-list-delete")).toBeVisible();
    unmount();
    renderAs("Member", <LeaderboardBoard id={ID} />);
    expect(screen.getByTestId("leaderboard-edit")).toBeVisible();
    expect(screen.getByTestId("leaderboard-edit-sources")).toBeVisible();
  });
});
