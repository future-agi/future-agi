import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveTiles from "../LiveTiles";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const theme = createTheme({ palette: palette("light"), typography });
const options = ["moved", "evals", "silent", "map"].map((id) => ({ id }));
const topic = (id, sessions, delta) => ({
  id,
  name: id,
  sessions,
  users: 10,
  measure: { value: 0.5, delta },
  sparkline: [],
});
const topics = [topic("refund", 900, -0.31), topic("track", 700, 0.02)];
const setup = (more = {}) => {
  const onView = vi.fn();
  const view = render(
    <ThemeProvider theme={theme}>
      <LiveTiles options={options} topics={topics} onView={onView} {...more} />
    </ThemeProvider>,
  );
  return { ...view, onView };
};
function tones(container) {
  const rects = container.querySelectorAll("rect[data-tone]");
  return [...rects].map((rect) => rect.getAttribute("data-tone"));
}

describe("Explore tiles", () => {
  it("draws the Map tile as its icon until a layout is known to exist", () => {
    setup();
    expect(screen.getByTestId("tile-icon-map")).toBeInTheDocument();
    expect(screen.queryByTestId("tile-map-preview")).toBeNull();
  });

  it("previews the map from the groups its read places", () => {
    setup({
      mapClusters: [
        { id: "refund", kind: "topic", size: 900, centroid: [0, 0] },
        { id: "track", kind: "topic", size: 700, centroid: [4, 2] },
      ],
    });
    expect(
      screen.getByTestId("tile-map-preview").querySelectorAll("circle"),
    ).toHaveLength(2);
    expect(screen.queryByTestId("tile-icon-map")).toBeNull();
  });

  it("keeps the Map tile's icon when the read places no topic", () => {
    setup({
      mapClusters: [{ id: "other", kind: "other", size: 9, centroid: [0, 0] }],
    });
    expect(screen.getByTestId("tile-icon-map")).toBeInTheDocument();
  });

  // The overview holds nothing for Evals, and nothing for Silent failures
  // where no topic fails quietly: a chart there would be nobody's numbers.
  it("draws no chart where the project has nothing for it", () => {
    const { container } = setup({ topics: [topic("refund", 0, null)] });
    for (const id of ["moved", "evals", "silent", "map"])
      expect(screen.getByTestId(`tile-icon-${id}`)).toBeInTheDocument();
    expect(container.querySelectorAll("svg")).toHaveLength(0);
  });

  // The Silent failures tile looked the same in every project: it now draws
  // the topics the overview flags as failing with no error.
  it("draws Silent failures from the topics failing with no error", () => {
    const quiet = [
      {
        ...topic("promo", 400, 0),
        silent: { signal: "reasked", rate: 0.38, project_rate: 0.12 },
      },
      {
        ...topic("wifi", 300, 0),
        silent: { signal: "reasked", rate: 0.21, project_rate: 0.12 },
      },
      topic("track", 700, 0.02),
    ];
    const { container } = setup({ topics: quiet });
    expect(screen.getByTestId("tile-chart-silent")).toBeInTheDocument();
    expect(screen.queryByTestId("tile-icon-silent")).toBeNull();
    const rows = container.querySelectorAll(
      '[data-testid="tile-chart-silent"] g[data-tone]',
    );
    expect([...rows].map((g) => g.getAttribute("data-tone"))).toEqual([
      "worse",
      "muted",
    ]);
    // Evals has nothing in the overview: its icon.
    expect(screen.getByTestId("tile-icon-evals")).toBeInTheDocument();
  });

  // What moved: one column per topic's share of the change, around a line;
  // only the biggest change the wrong way is red.
  const measured = (higher, unit = "pct") => ({
    measure: { unit, higher_is_better: higher },
  });
  it("marks the biggest change the wrong way red, and only it", () => {
    const { container } = setup(measured(true));
    expect(tones(container)).toEqual(["worse", "muted"]);
  });

  it("reads a rise as the wrong way when lower is better", () => {
    const { container } = setup(measured(false));
    expect(tones(container)).toEqual(["muted", "worse"]);
  });

  it("marks no change of a cost red, as nothing tests one", () => {
    const { container } = setup(measured(false, "usd"));
    expect(tones(container)).toEqual(["muted", "muted"]);
  });

  it("marks nothing red when the direction is unknown", () => {
    const { container } = setup();
    expect(tones(container)).toEqual(["muted", "muted"]);
  });

  it("opens the view behind a tile, named by its title", () => {
    const { onView } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Open Map" }));
    expect(onView).toHaveBeenCalledWith("map");
    fireEvent.click(
      screen.getByRole("button", { name: "Open What moved this week" }),
    );
    expect(onView).toHaveBeenLastCalledWith("moved");
    // The tile itself shows the short name.
    expect(screen.getByText("Moved")).toBeVisible();
  });

  it("marks the view on screen", () => {
    setup({ selected: "map" });
    expect(screen.getByRole("button", { name: "Open Map" })).toHaveAttribute(
      "aria-current",
      "true",
    );
    expect(
      screen.getByRole("button", { name: "Open What moved this week" }),
    ).not.toHaveAttribute("aria-current");
  });

  it("draws each view's own form from the topics, with one red mark", () => {
    const rich = [
      {
        id: "a",
        sessions: 1000,
        measure: { delta: -0.1 },
        outcomes: { unresolved: 400 },
        cost: { total_usd: 10 },
        trend: [1, 1, 1, 1, 1, 1, 1, 9, 9, 9, 9, 9, 9, 9].map((value) => ({
          value,
        })),
      },
      {
        id: "b",
        sessions: 3000,
        measure: { delta: 0.01 },
        outcomes: { unresolved: 300 },
        cost: { total_usd: 90 },
        trend: Array(14).fill({ value: 5 }),
      },
      {
        id: "c",
        sessions: 6000,
        measure: { delta: 0 },
        outcomes: { unresolved: 100 },
        cost: { total_usd: 20 },
        trend: Array(14).fill({ value: 2 }),
      },
    ];
    const all = ["moved", "trends", "hurt", "fixfirst", "spend"].map((id) => ({
      id,
    }));
    render(
      <ThemeProvider theme={theme}>
        <LiveTiles
          options={all}
          topics={rich}
          onView={vi.fn()}
          measure={{ unit: "pct", higher_is_better: true }}
        />
      </ThemeProvider>,
    );
    const red = (id) =>
      screen
        .getByTestId(`tile-chart-${id}`)
        .querySelectorAll('[data-tone="worse"]').length;
    // Trends is one area; every other form marks exactly one thing red.
    expect(
      screen.getByTestId("tile-chart-trends").querySelectorAll("path"),
    ).toHaveLength(2);
    for (const id of ["moved", "hurt", "fixfirst", "spend"])
      expect(red(id)).toBe(1);
    // Hardest hit is dumbbells: a dot for the rest, a dot for the group.
    expect(
      screen.getByTestId("tile-chart-hurt").querySelectorAll("circle"),
    ).toHaveLength(6);
  });

  it("marks no tile when the view on screen is not one", () => {
    setup({ selected: "bars" });
    for (const tile of screen.getAllByRole("button"))
      expect(tile).not.toHaveAttribute("aria-current");
  });
});
