import React from "react";
import { render, screen } from "@testing-library/react";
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
