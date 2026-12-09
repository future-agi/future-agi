// Leaderboards round 8: the empty list mounts in the light theme, one star
// glyph, Open full results closes the drawer, a one-line source banner, the
// Created tooltip clear of the labels.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { dsShape } from "src/theme/ds-tokens";
import { runsCatalogFor } from "src/sections/common/filters/runsScope";
import LeaderboardsList from "../LeaderboardsList";
import LeaderboardsEmpty from "../LeaderboardsEmpty";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";
import { baseBoard, renderBoard, setViewport } from "./board-test-kit";

const h = vi.hoisted(() => ({ list: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardDatasets: () => ({ data: [{ id: "d", name: "Support" }] }),
  useBoardOptions: () => ({
    columns: [],
    catalog: runsCatalogFor([], { metricDefs: [] }),
    loading: false,
    runs: [],
  }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <i data-testid="icon" data-icon={icon} />,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: shared } = await import("./board-http");
  return { ...real, default: shared };
});
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const appTheme = (mode) =>
  createTheme({ palette: palette(mode), typography, shape: dsShape });

beforeEach(() => {
  h.list = { data: [], isLoading: false };
  setViewport(1440);
});
afterEach(cleanup);

describe("the empty list in the light theme", () => {
  it("mounts its headline, example and button at desktop width", () => {
    render(
      <ThemeProvider theme={appTheme("light")}>
        <MemoryRouter>
          <LeaderboardsList />
        </MemoryRouter>
      </ThemeProvider>,
    );
    expect(screen.getByText("No leaderboard yet")).toBeVisible();
    expect(screen.getByTestId("leaderboards-empty-preview")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "New leaderboard" }),
    ).toBeVisible();
  });
});

describe("one best glyph", () => {
  it("draws the example's best row with the board's star, not a medal", () => {
    render(<LeaderboardsEmpty onNew={() => {}} onTemplate={() => {}} />);
    const preview = screen.getByTestId("leaderboards-empty-preview");
    const icons = within(preview)
      .queryAllByTestId("icon")
      .map((i) => i.dataset.icon);
    expect(icons.some((i) => i.includes("medal"))).toBe(false);
    expect(icons).toContain("solar:star-linear");
    expect(
      within(preview).getAllByTestId("leaderboard-best-marker"),
    ).toHaveLength(1);
  });
});

describe("Open full results", () => {
  it("closes the drawer when it navigates away", () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter>
        <LeaderboardRunDrawer
          board={baseBoard}
          run={baseBoard.rows[0]}
          onClose={onClose}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("leaderboard-run-open-full"));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("the unavailable-source banner", () => {
  it("states the uncertainty and offers Edit datasets", async () => {
    renderBoard({ ...baseBoard, unavailable_dataset_count: 1 });
    const banner = await screen.findByTestId("leaderboard-unavailable");
    expect(banner).toHaveTextContent("1 dataset you can't open");
    expect(banner).toHaveTextContent(
      "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.",
    );
    expect(banner.textContent).not.toMatch(/ask its owner/);
    expect(
      within(banner).getByRole("button", { name: "Edit datasets" }),
    ).toBeInTheDocument();
  });
});

describe("the Created tooltip", () => {
  it("sits to the right of the value, away from the labels", async () => {
    const run = {
      ...baseBoard.rows[0],
      created_at: new Date(Date.now() - 24000).toISOString(),
    };
    render(
      <MemoryRouter>
        <LeaderboardRunDrawer
          board={{ columns: baseBoard.columns, rows: [run], unranked: [] }}
          run={run}
          onClose={() => {}}
        />
      </MemoryRouter>,
    );
    fireEvent.mouseOver(screen.getByTestId("leaderboard-run-created"));
    const tip = await screen.findByRole("tooltip");
    expect(tip.getAttribute("data-popper-placement") ?? "right").toMatch(
      /^right/,
    );
  });
});
