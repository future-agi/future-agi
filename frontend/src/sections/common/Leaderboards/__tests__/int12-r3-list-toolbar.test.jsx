// The Leaderboards list toolbar is the Datasets list's: the search, then
// Filter (dataset, evaluator, access), Group by (None / Dataset) and View
// (the columns), with "Press ? for shortcuts" in the footer.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { chip } from "src/theme/overrides/components/chip";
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
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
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

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  setViewport(1440);
  h.list = {
    data: [
      board(),
      board({
        id: "b2",
        name: "Refunds board",
        datasets: [{ id: "d2", name: "Refunds" }],
        unavailable_dataset_count: 1,
      }),
      board({
        id: "b3",
        name: "Both board",
        datasets: [
          { id: "d1", name: "Support" },
          { id: "d2", name: "Refunds" },
        ],
      }),
    ],
    isLoading: false,
  };
  h.leader.mockReturnValue(ready);
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

const toolbar = () => screen.getByTestId("leaderboards-list-toolbar");
const rows = () => screen.queryAllByTestId("leaderboards-list-row");

describe("the Leaderboards list toolbar matches the Datasets list", () => {
  it("offers Filter, Group by and View beside the search", () => {
    render(<LeaderboardsList />);
    const bar = within(toolbar());
    expect(bar.getByRole("button", { name: "Filter" })).toBeInTheDocument();
    expect(
      bar.getByRole("button", { name: /Group by: None/ }),
    ).toBeInTheDocument();
    expect(bar.getByRole("button", { name: /View/ })).toBeInTheDocument();
  });

  it("filters the boards to the ones on a picked dataset", () => {
    render(<LeaderboardsList />);
    expect(rows()).toHaveLength(3);
    fireEvent.click(within(toolbar()).getByRole("button", { name: "Filter" }));
    const panel = screen.getByRole("dialog", { name: "Filter leaderboards" });
    fireEvent.click(
      within(panel).getByRole("button", { name: /Add a condition/ }),
    );
    const value = within(panel).getByRole("combobox", { name: /Dataset/ });
    fireEvent.mouseDown(value);
    fireEvent.click(screen.getByRole("option", { name: /Refunds/ }));
    fireEvent.keyDown(document.activeElement, { key: "Escape" });
    expect(rows().map((r) => r.dataset.boardId)).toEqual(["b2", "b3"]);
    expect(screen.getByTestId("leaderboards-list-count")).toHaveTextContent(
      "2 of 3 leaderboards match",
    );
  });

  it("groups the boards under one heading per dataset", () => {
    render(<LeaderboardsList />);
    fireEvent.click(
      within(toolbar()).getByRole("button", { name: /Group by: None/ }),
    );
    fireEvent.click(screen.getByRole("menuitemradio", { name: /Dataset/ }));
    const headings = screen
      .getAllByTestId("leaderboards-list-group")
      .map((g) => g.textContent);
    expect(headings).toEqual(["Refunds · 2", "Support · 2"]);
  });

  it("hides a column from View's saved layout", () => {
    window.localStorage.setItem(
      "fa.layout.proto-user.leaderboardList",
      JSON.stringify({ v: 1, columns: { visible: { updated: false } } }),
    );
    render(<LeaderboardsList />);
    const heads = screen.getAllByRole("columnheader").map((c) => c.textContent);
    expect(heads).toContain("Leader");
    expect(heads).not.toContain("Updated");
  });

  it("ends the footer with the shortcuts hint", () => {
    render(<LeaderboardsList />);
    expect(
      within(screen.getByTestId("leaderboards-list-footer")).getByRole(
        "button",
        { name: /Press \? for shortcuts/ },
      ),
    ).toBeInTheDocument();
  });
});

describe("the can't-open chip", () => {
  it("draws the same visible border as the dataset chips beside it", () => {
    // The app's own chip look, where an outlined status chip is a soft pill.
    const base = createTheme({ palette: palette("light") });
    render(<LeaderboardsList />, {
      theme: createTheme(base, { components: chip(base) }),
    });
    const row = rows().find((r) => r.dataset.boardId === "b2");
    const warn = within(
      within(row).getByTestId("leaderboards-list-unavailable"),
    )
      .getByText(/Can't open|you can't open/)
      .closest(".MuiChip-root");
    const style = getComputedStyle(warn);
    expect(style.borderStyle).toBe("solid");
    expect(style.borderWidth).toBe("1px");
    expect(style.borderColor).not.toBe("transparent");
    expect(style.backgroundColor).toMatch(/transparent|rgba\(0, 0, 0, 0\)/);
  });
});
