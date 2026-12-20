import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import MapScrubber from "../MapScrubber";

const theme = createTheme({ palette: palette("light") });

// Fourteen days, Dec 4 to Dec 17.
const DAYS = Array.from(
  { length: 14 },
  (_, i) => `2026-12-${String(4 + i).padStart(2, "0")}`,
);

const scrubber = (start, markers) =>
  render(
    <ThemeProvider theme={theme}>
      <MapScrubber
        days={DAYS}
        start={start}
        length={7}
        onWindow={vi.fn()}
        playing={false}
        onPlay={vi.fn()}
        markers={markers}
      />
    </ThemeProvider>,
  );

const sideOf = (label) => screen.getByText(label).getAttribute("data-side");

describe("A release on the map's scrubber", () => {
  it("never sits on the week's bracket", () => {
    // The week shown is Dec 10 to Dec 16.
    scrubber(6, [
      { date: "2026-12-09", label: "Just before" },
      { date: "2026-12-12", label: "Inside" },
      { date: "2026-12-17", label: "Just after" },
      { date: "2026-12-04", label: "Far before" },
    ]);
    // Just before the bracket it reads to the left of its line, inside it
    // above the track, just past it to the right.
    expect(sideOf("Just before")).toBe("left");
    expect(sideOf("Inside")).toBe("up");
    expect(sideOf("Just after")).toBe("right");
    expect(sideOf("Far before")).toBe("left");
  });

  it("moves its label as the bracket moves", () => {
    const { unmount } = scrubber(6, [{ date: "2026-12-10", label: "v2.4" }]);
    // On the bracket's start: to the left, off the bracket.
    expect(sideOf("v2.4")).toBe("left");
    unmount();
    // The bracket moved to Dec 7 to Dec 13: now inside it.
    scrubber(3, [{ date: "2026-12-10", label: "v2.4" }]);
    expect(sideOf("v2.4")).toBe("up");
  });
});

describe("Dragging the week on the map's scrubber", () => {
  // A 1400px track: one day is 100px.
  const track = (start) => {
    const onWindow = vi.fn();
    render(
      <ThemeProvider theme={theme}>
        <MapScrubber
          days={DAYS}
          start={start}
          length={7}
          onWindow={onWindow}
          playing={false}
          onPlay={vi.fn()}
        />
      </ThemeProvider>,
    );
    const slider = screen.getByRole("slider", { name: "Week shown" });
    slider.getBoundingClientRect = () => ({
      left: 0,
      width: 1400,
      top: 0,
      height: 34,
    });
    return { slider, onWindow };
  };

  it("moves the week by the distance dragged from its middle", () => {
    const { slider, onWindow } = track(3);
    // Pressed on day 6 (the middle of days 3 to 9), below the bracket, and
    // dragged two days right: the week starts on day 5, not where the
    // pointer ends.
    fireEvent.pointerDown(slider, { clientX: 650, button: 0, pointerId: 1 });
    fireEvent.pointerMove(slider, { clientX: 850, pointerId: 1 });
    fireEvent.pointerUp(slider, { clientX: 850, pointerId: 1 });
    fireEvent.click(slider, { clientX: 850 });
    expect(onWindow).toHaveBeenCalledTimes(1);
    expect(onWindow).toHaveBeenCalledWith(5, 7);
  });

  it("moves the last week back by the distance dragged", () => {
    const { slider, onWindow } = track(7);
    fireEvent.pointerDown(slider, { clientX: 1050, button: 0, pointerId: 1 });
    fireEvent.pointerMove(slider, { clientX: 850, pointerId: 1 });
    fireEvent.pointerUp(slider, { clientX: 850, pointerId: 1 });
    fireEvent.click(slider, { clientX: 850 });
    expect(onWindow).toHaveBeenCalledTimes(1);
    expect(onWindow).toHaveBeenCalledWith(5, 7);
  });

  it("leaves the week where it is on a press without a drag", () => {
    const { slider, onWindow } = track(3);
    fireEvent.pointerDown(slider, { clientX: 650, button: 0, pointerId: 1 });
    fireEvent.pointerUp(slider, { clientX: 650, pointerId: 1 });
    fireEvent.click(slider, { clientX: 650 });
    expect(onWindow).not.toHaveBeenCalled();
  });

  it("ends the week on a day clicked outside it", () => {
    const { slider, onWindow } = track(3);
    fireEvent.pointerDown(slider, { clientX: 1250, button: 0, pointerId: 1 });
    fireEvent.pointerUp(slider, { clientX: 1250, pointerId: 1 });
    fireEvent.click(slider, { clientX: 1250 });
    // Day 12 clicked: the week is days 6 to 12.
    expect(onWindow).toHaveBeenCalledWith(6, 7);
  });
});
