// The Leaderboards list with one board reads like the Datasets list: the
// same toolbar search (with its `/` key), a row ⋮ menu in place of a bare
// chevron, the count pinned in a footer, one chip style, and on a phone the
// leader line labelled "Leader" and wrapped rather than cut short.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({
  list: {},
  leader: vi.fn(),
  get: vi.fn(),
  editor: vi.fn(),
  remove: { mutateAsync: vi.fn(), forget: vi.fn(), isPending: false },
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardLeader: (...args) => h.leader(...args),
  useDeleteLeaderboard: () => h.remove,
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

describe("the Leaderboards list toolbar", () => {
  beforeEach(() => setViewport(1440));

  it("shows the search's `/` key and focuses the search on /", () => {
    render(<LeaderboardsList />);
    const search = screen.getByRole("textbox", { name: "Search leaderboards" });
    expect(
      within(search.closest(".MuiInputBase-root")).getByText("/"),
    ).toBeInTheDocument();
    fireEvent.keyDown(document.body, { key: "/" });
    expect(search).toHaveFocus();
  });

  it("clears the search from its clear button", () => {
    render(<LeaderboardsList />);
    const search = screen.getByRole("textbox", { name: "Search leaderboards" });
    fireEvent.change(search, { target: { value: "zzz" } });
    expect(
      screen.getByTestId("leaderboards-list-no-match"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(search).toHaveValue("");
    expect(card()).toBeInTheDocument();
  });
});

describe.each([390, 1440])("a list row's actions at %ipx", (width) => {
  beforeEach(() => setViewport(width));

  it("are a ⋮ menu: Open, Edit, Copy link and Delete", () => {
    render(<LeaderboardsList />);
    expect(
      within(card()).queryByTestId("leaderboards-list-chevron"),
    ).toBeNull();
    fireEvent.click(
      within(card()).getByRole("button", { name: "Release board actions" }),
    );
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Open", "Edit", "Copy link", "Delete"]);
  });

  it("open the editor from Edit", () => {
    render(<LeaderboardsList />);
    fireEvent.click(
      within(card()).getByRole("button", { name: "Release board actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(h.editor).toHaveBeenLastCalledWith(
      expect.objectContaining({ open: true, initial: definition }),
    );
  });

  it("ask before Delete, with the board page's words", async () => {
    h.remove.mutateAsync.mockResolvedValueOnce({});
    render(<LeaderboardsList />);
    fireEvent.click(
      within(card()).getByRole("button", { name: "Release board actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent("Delete “Release board”?");
    expect(h.remove.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await vi.waitFor(() =>
      expect(h.remove.mutateAsync).toHaveBeenCalledWith("b1"),
    );
  });
});

describe("the Leaderboards list footer and chips", () => {
  it("pins the count at the bottom of the page", () => {
    setViewport(1440);
    render(<LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-list-footer")).toHaveStyle({
      position: "sticky",
      bottom: "0px",
    });
  });

  it("draws every chip of a row in one style", () => {
    setViewport(1440);
    h.list = {
      data: [board({ unavailable_dataset_count: 1 })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    const chips = card().querySelectorAll(".MuiChip-root");
    expect(chips.length).toBeGreaterThanOrEqual(3);
    chips.forEach((chip) => expect(chip).toHaveClass("MuiChip-outlined"));
  });
});

describe("the leader line on a phone", () => {
  it("is labelled Leader and wraps instead of being cut short", () => {
    setViewport(390);
    render(<LeaderboardsList />);
    const leader = within(card()).getByTestId("leaderboards-list-leader");
    expect(within(leader).getByText("Leader")).toBeInTheDocument();
    const line = within(leader).getByTestId("leaderboards-list-leader-line");
    expect(line).toHaveTextContent("gpt-4o · concise-v2");
    expect(line).not.toHaveStyle({ whiteSpace: "nowrap" });
    expect(line).not.toHaveClass("MuiTypography-noWrap");
  });

  it("stays on one line in the table", () => {
    setViewport(1440);
    render(<LeaderboardsList />);
    const leader = within(card()).getByTestId("leaderboards-list-leader");
    expect(within(leader).queryByText("Leader")).toBeNull();
  });
});
