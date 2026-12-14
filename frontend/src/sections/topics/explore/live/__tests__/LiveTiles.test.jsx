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

  it("colours What moved by the measure's direction", () => {
    const { container } = setup({ measure: { higher_is_better: true } });
    expect(tones(container)).toEqual(["worse", "better"]);
  });

  it("colours a drop as better when lower is better", () => {
    const { container } = setup({ measure: { higher_is_better: false } });
    expect(tones(container)).toEqual(["better", "worse"]);
  });

  it("keeps one colour when the direction is unknown", () => {
    const { container } = setup();
    expect(tones(container)).toEqual(["neutral", "neutral"]);
  });

  it("opens the view behind a tile", () => {
    const { onView } = setup();
    fireEvent.click(screen.getByTitle("Explore conversation similarities"));
    expect(onView).toHaveBeenCalledWith("map");
  });

  it("marks the view on screen", () => {
    setup({ selected: "map" });
    expect(
      screen.getByTitle("Explore conversation similarities"),
    ).toHaveAttribute("aria-current", "true");
    expect(
      screen.getByTitle("Change in the selected measure"),
    ).not.toHaveAttribute("aria-current");
  });

  it("marks no tile when the view on screen is not one", () => {
    setup({ selected: "bars" });
    for (const tile of screen.getAllByRole("button"))
      expect(tile).not.toHaveAttribute("aria-current");
  });
});
