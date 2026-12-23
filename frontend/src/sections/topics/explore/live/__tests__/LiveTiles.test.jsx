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

  it("previews the map once a layout exists", () => {
    setup({ mapReady: true });
    expect(screen.getByTestId("tile-map-preview")).toBeInTheDocument();
    expect(screen.queryByTestId("tile-icon-map")).toBeNull();
  });

  it("sketches Evals vs users and Silent failures instead of an icon", () => {
    setup();
    expect(screen.getByTestId("tile-sketch-evals")).toBeInTheDocument();
    expect(screen.getByTestId("tile-sketch-silent")).toBeInTheDocument();
    expect(screen.queryByTestId("tile-icon-evals")).toBeNull();
    expect(screen.queryByTestId("tile-icon-silent")).toBeNull();
  });

  // QA: where nothing fails quietly (coding, voice) the Silent tile fell
  // back to a sketch with a red mark, and Evals drew the same red sketch in
  // every project: a sketch is drawn from no data, so it marks nothing red.
  it("draws its sketches with no red mark", () => {
    setup();
    const danger = theme.palette.status.danger.solid;
    for (const id of ["evals", "silent"]) {
      const sketch = screen.getByTestId(`tile-sketch-${id}`);
      expect(sketch).toHaveAttribute("data-tone", "neutral");
      const red = [...sketch.querySelectorAll("*")].filter(
        (el) =>
          el.getAttribute("fill") === danger ||
          el.getAttribute("stroke") === danger,
      );
      expect(red).toHaveLength(0);
    }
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
    expect(screen.queryByTestId("tile-sketch-silent")).toBeNull();
    const rows = container.querySelectorAll(
      '[data-testid="tile-chart-silent"] g[data-tone]',
    );
    expect([...rows].map((g) => g.getAttribute("data-tone"))).toEqual([
      "worse",
      "muted",
    ]);
    // Evals has nothing in the overview: still its sketch.
    expect(screen.getByTestId("tile-sketch-evals")).toBeInTheDocument();
  });

  // What moved: one column per topic's share of the change, around a line;
  // only the biggest change the wrong way is red.
  it("marks the biggest change the wrong way red, and only it", () => {
    const { container } = setup({ measure: { higher_is_better: true } });
    expect(tones(container)).toEqual(["worse", "muted"]);
  });

  it("reads a rise as the wrong way when lower is better", () => {
    const { container } = setup({ measure: { higher_is_better: false } });
    expect(tones(container)).toEqual(["muted", "worse"]);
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
          measure={{ higher_is_better: true }}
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
