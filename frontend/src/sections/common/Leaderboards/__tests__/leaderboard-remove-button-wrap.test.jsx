// The unavailable-dataset "Remove …" button on a leaderboard board must let a
// long dataset name wrap inside the button instead of staying single-line
// nowrap at a fixed 28 px height and clipping at both ends on a 390 px phone.
import React from "react";
import { createTheme } from "@mui/material/styles";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import LeaderboardBoard from "../LeaderboardBoard";

const h = vi.hoisted(() => ({ board: null, save: vi.fn() }));
const visible = { id: "visible", name: "Examples" };
const longFormer = {
  id: "former",
  name: "Customer_support_triage_evaluation_benchmark_regression_suite_q4_production",
};
const namedRemoval = `Remove ${longFormer.name} from this leaderboard`;
const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];

const visibleBoard = (id) => ({
  definition: {
    id,
    name: "Release board",
    dataset_ids: [visible.id, longFormer.id],
    columns,
    sort: { column: "eval:quality", dir: "desc" },
    run_filter: "",
  },
  datasets: [visible, longFormer],
  columns,
  rows: [],
  unavailable_dataset_count: 0,
});

const unavailableBoard = (id) => ({
  ...visibleBoard(id),
  definition: { ...visibleBoard(id).definition, dataset_ids: [visible.id] },
  datasets: [visible],
  unavailable_dataset_count: 1,
});

vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboard: () => ({ data: h.board }),
  useBoardDatasets: () => ({ data: [visible, longFormer] }),
  useBoardOptions: () => ({ columns, catalog: [], loading: false }),
  useDeleteLeaderboard: () => ({}),
  useCreateLeaderboard: () => ({}),
  useUpdateLeaderboard: () => ({ mutateAsync: h.save, isPending: false }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({
  default: () => null,
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

const originalInnerWidth = window.innerWidth;
const originalMatchMedia = window.matchMedia;

const mediaMatches = (query, width) => {
  const min = /min-width:\s*([\d.]+)px/.exec(query);
  const max = /max-width:\s*([\d.]+)px/.exec(query);
  return (
    (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]))
  );
};

const setWindowWidth = (width) => {
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: width,
  });
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: mediaMatches(query, width),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

const appTheme = createTheme({
  palette: palette("light"),
  typography,
  customShadows: customShadows("light"),
  shape: dsShape,
});
appTheme.components = componentsOverrides(appTheme);

const view = (viewer, boardId) => (
  <AuthContext.Provider value={{ user: { id: viewer }, authenticated: true }}>
    <LeaderboardBoard id={boardId} />
  </AuthContext.Provider>
);

const renderUnavailableWithLongName = (width) => {
  setWindowWidth(width);
  h.board = visibleBoard("board-one");
  const { rerender } = render(view("viewer-a", "board-one"), {
    theme: appTheme,
  });
  h.board = unavailableBoard("board-one");
  rerender(view("viewer-a", "board-one"));
  const banner = screen.getByTestId("leaderboard-unavailable");
  return within(banner).getByTestId("leaderboard-remove-sources");
};

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: originalInnerWidth,
  });
  window.matchMedia = originalMatchMedia;
});

describe("Leaderboard remove unavailable dataset button", () => {
  it("wraps a long dataset name inside the button at 390 px instead of clipping both ends", () => {
    const remove = renderUnavailableWithLongName(390);
    expect(remove).toHaveAccessibleName(namedRemoval);
    const style = getComputedStyle(remove);
    expect(style.maxWidth).toBe("100%");
    expect(style.whiteSpace).toBe("normal");
    expect(style.overflowWrap).toBe("anywhere");
    expect(style.height).toBe("auto");
    expect(style.minHeight).toBe("28px");
    expect(style.textAlign).toBe("left");
    expect(parseFloat(style.paddingTop)).toBeGreaterThan(0);
    expect(parseFloat(style.paddingBottom)).toBeGreaterThan(0);
  });

  it("keeps the full dataset name accessible and removes it when clicked at 390 px", async () => {
    h.save.mockResolvedValueOnce({});
    const remove = renderUnavailableWithLongName(390);
    expect(remove).toHaveAccessibleName(namedRemoval);
    fireEvent.click(remove);
    await waitFor(() =>
      expect(h.save).toHaveBeenCalledWith(
        expect.objectContaining({
          id: "board-one",
          dataset_ids: [visible.id],
        }),
      ),
    );
  });

  it("wraps a long dataset name at 1440 px while keeping the small control min height", () => {
    const remove = renderUnavailableWithLongName(1440);
    expect(remove).toHaveAccessibleName(namedRemoval);
    const style = getComputedStyle(remove);
    expect(style.whiteSpace).toBe("normal");
    expect(style.overflowWrap).toBe("anywhere");
    expect(style.height).toBe("auto");
    expect(style.minHeight).toBe("28px");
  });

  it("keeps the fallback label when the unavailable dataset name is not remembered", () => {
    setWindowWidth(390);
    h.board = unavailableBoard("board-one");
    render(view("viewer-a", "board-one"), { theme: appTheme });
    const banner = screen.getByTestId("leaderboard-unavailable");
    const remove = within(banner).getByRole("button", {
      name: "Remove from this leaderboard",
    });
    expect(remove).toBeInTheDocument();
  });
});
