// The Leaderboards list row of a board whose dataset was deleted (or is no
// longer shared): Edit datasets is the board banner's outlined button and
// opens the editor on its Datasets field, a dataset this reader saw on the
// board before is named, and the Name column is sized to the name (no wrap).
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
import LeaderboardsList from "../LeaderboardsList";

const renderAsViewer = () =>
  render(
    <AuthContext.Provider
      value={{ authenticated: true, user: { id: "viewer" } }}
    >
      <LeaderboardsList />
    </AuthContext.Provider>,
  );

const h = vi.hoisted(() => ({
  list: {},
  leader: vi.fn(),
  get: vi.fn(),
  editor: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardLeader: (...args) => h.leader(...args),
}));
vi.mock("../LeaderboardEditor", () => ({
  default: (props) => {
    h.editor(props);
    return props.open ? (
      <div data-testid="editor-stub">{props.initial?.id ?? "new"}</div>
    ) : null;
  },
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: Boolean(max) && width <= Number(max[1]),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

const evalId = "2ec15534-363e-4687-88e4-8a294476ec96";
const answer = {
  key: evalId,
  name: "Answer correctness",
  output_type: "pass_fail",
  higher_is_better: true,
};
const definition = {
  id: "b1",
  name: "Release board",
  dataset_ids: ["d1"],
  columns: [{ key: evalId, label: null }],
  run_filter: "",
  sort: { column: evalId, dir: "desc" },
  updated_at: "2026-01-02T00:00:00Z",
};
const board = (patch = {}) => ({
  id: "b1",
  name: "Release board",
  datasets: [{ id: "d1", name: "Support" }],
  columns: [{ key: evalId, label: null }],
  sort: { column: evalId, dir: "desc" },
  row_count: 3,
  created_by: "Ada Lovelace",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  unavailable_dataset_count: 0,
  read_error: null,
  ...patch,
});
const ready = {
  isLoading: false,
  data: {
    leader: { name: "gpt-4o · concise-v2", values: { [evalId]: 0.95 } },
    columns: [answer],
    definition,
  },
};
const card = () => screen.getByTestId("leaderboards-list-row");

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  h.list = { data: [board()], isLoading: false };
  h.leader.mockReturnValue(ready);
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

describe("a list row with a dataset the reader cannot open", () => {
  beforeEach(() => {
    setViewport(1440);
    h.list = {
      data: [board({ unavailable_dataset_count: 1 })],
      isLoading: false,
    };
  });

  it("offers Edit datasets as the banner's outlined button", () => {
    render(<LeaderboardsList />);
    const note = within(card()).getByTestId("leaderboards-list-unavailable");
    expect(
      within(note).getByRole("button", { name: "Edit datasets" }),
    ).toHaveClass("MuiButton-outlined");
  });

  it("opens the editor on its Datasets field", () => {
    render(<LeaderboardsList />);
    const note = within(card()).getByTestId("leaderboards-list-unavailable");
    fireEvent.click(
      within(note).getByRole("button", { name: "Edit datasets" }),
    );
    expect(h.editor).toHaveBeenLastCalledWith(
      expect.objectContaining({ open: true, focusField: "datasets" }),
    );
  });

  it("opens New leaderboard on Name", () => {
    render(<LeaderboardsList />);
    fireEvent.click(screen.getByTestId("leaderboards-new"));
    expect(h.editor).toHaveBeenLastCalledWith(
      expect.objectContaining({ open: true, focusField: "name" }),
    );
  });

  it("names a dataset this reader saw on the board before", () => {
    h.list = {
      data: [
        board({
          datasets: [
            { id: "d1", name: "Support" },
            { id: "d0", name: "support-qa-legacy" },
          ],
        }),
      ],
      isLoading: false,
    };
    renderAsViewer();
    cleanup();
    h.list = {
      data: [board({ unavailable_dataset_count: 1 })],
      isLoading: false,
    };
    renderAsViewer();
    const note = within(card()).getByTestId("leaderboards-list-unavailable");
    expect(note).toHaveTextContent("Can't open support-qa-legacy");
  });

  it("sizes the Name column to the name, without wrapping", () => {
    render(<LeaderboardsList />);
    const name = within(card()).getByRole("link", { name: "Release board" });
    expect(name.closest("td")).toHaveStyle({ whiteSpace: "nowrap" });
  });
});
