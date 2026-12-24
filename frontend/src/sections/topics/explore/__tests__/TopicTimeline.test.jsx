import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import TopicTimeline from "../TopicTimeline";

const theme = createTheme({ palette: palette("light"), typography });
const day = (i) =>
  new Date(Date.UTC(2026, 10, 30 + i)).toISOString().slice(0, 10);
// Two topics over 5 days: Refund status falls from 90% to 60% on day 4.
const topic = (id, name, rates) => ({
  id,
  name,
  sparkline: rates.map((_, i) => ({ date: day(i), value: 100 })),
  daily: rates.map((value, i) => ({ date: day(i), value })),
});
const topics = [
  topic("t1", "Refund status", [0.9, 0.9, 0.9, 0.6, 0.6]),
  topic("t2", "Track order", [0.8, 0.8, 0.8, 0.8, 0.8]),
];
const measure = { label: "Resolution rate", unit: "pct" };

function draw() {
  return render(
    <ThemeProvider theme={theme}>
      <TopicTimeline topics={topics} measure={measure} />
    </ThemeProvider>,
  );
}

describe("TopicTimeline", () => {
  it("shows the day at the crosshair in a card, with each change vs the day before", () => {
    draw();
    const slider = screen.getByRole("slider", { name: "Resolution rate" });
    expect(screen.queryByTestId("topic-timeline-tip")).toBeNull();
    fireEvent.keyDown(slider, { key: "End" });
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    const tip = screen.getByTestId("topic-timeline-tip");
    // Day 4 (Dec 3): Refund status fell 30 points, Track order held.
    expect(tip).toHaveTextContent("Dec 3");
    expect(within(tip).getByText("Refund status")).toBeInTheDocument();
    const fell = within(tip).getByText("↓ 30 pp vs day before");
    expect(fell).toBeInTheDocument();
    expect(within(tip).getByText("same vs day before")).toBeInTheDocument();
    fireEvent.blur(slider);
    expect(screen.queryByTestId("topic-timeline-tip")).toBeNull();
  });

  it("lists only the topic in focus", () => {
    draw();
    fireEvent.click(screen.getByRole("button", { name: /Track order/ }));
    const slider = screen.getByRole("slider", { name: "Resolution rate" });
    fireEvent.keyDown(slider, { key: "Home" });
    const tip = screen.getByTestId("topic-timeline-tip");
    expect(within(tip).getByText("Track order")).toBeInTheDocument();
    expect(within(tip).queryByText("Refund status")).toBeNull();
    // The first day has no day before.
    expect(within(tip).queryByText(/vs day before/)).toBeNull();
  });
});
