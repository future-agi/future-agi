// OME-1632: an open leaderboard fills the page width like Datasets and
// Evaluations, instead of sitting in a centred 1040 px column.
import React from "react";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import LeaderboardBoard from "../LeaderboardBoard";

const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];
const dataset = { id: "ds-1", name: "Examples" };
const board = {
  definition: {
    id: "board-one",
    name: "Release board",
    dataset_ids: [dataset.id],
    columns,
    sort: { column: "eval:quality", dir: "desc" },
    run_filter: "",
  },
  datasets: [dataset],
  columns,
  rows: [],
  unavailable_dataset_count: 0,
};

vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboard: () => ({ data: board }),
  useBoardDatasets: () => ({ data: [dataset] }),
  useBoardOptions: () => ({ columns, catalog: [], loading: false }),
  useDeleteLeaderboard: () => ({}),
  useCreateLeaderboard: () => ({}),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

afterEach(() => cleanup());

describe("OME-1632: leaderboard board width", () => {
  it("does not cap or centre the board at 1040 px", () => {
    render(
      <AuthContext.Provider
        value={{ user: { id: "viewer-a" }, authenticated: true }}
      >
        <LeaderboardBoard id="board-one" />
      </AuthContext.Provider>,
    );
    const root = screen.getByTestId("leaderboard-board");
    const style = getComputedStyle(root);
    expect(style.maxWidth).not.toBe("1040px");
    expect(["", "none"]).toContain(style.maxWidth);
    expect(style.width).toBe("100%");
  });
});
