import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("../useRunUnits", () => ({ useRunUnits: () => ({}) }));

import { DetailChart } from "../TopicDetailSummary";
import { rateAxis } from "../topicDetailData";

const theme = createTheme({ palette: palette("light"), typography });
// Nov 30 to Dec 13: 91% for a week, then 61%.
const series = Array.from({ length: 14 }, (_, i) => ({
  day: new Date(Date.UTC(2026, 10, 30 + i)).toISOString().slice(0, 10),
  sessions: 900,
  resolution: i < 7 ? 0.91 : 0.61,
}));
const period = {
  from: 0.92,
  to: 0.61,
  worse: true,
  tip: "Over the previous 7 days, then over this time range",
};

function draw(props = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <DetailChart series={series} {...props} />
    </ThemeProvider>,
  );
}

describe("rateAxis", () => {
  it("keeps the full 0-100% axis unless asked to fit", () => {
    expect(rateAxis([0.61, 0.92])).toEqual({
      floor: 0,
      marks: [0, 0.25, 0.5, 0.75, 1],
    });
  });

  it("fits a 92% → 61% fall to 50-100%", () => {
    expect(rateAxis([0.61, 0.92], true)).toEqual({
      floor: 0.5,
      marks: [0.5, 0.6, 0.7, 0.8, 0.9, 1],
    });
  });

  it("starts at the tens below an exact reading, not one step lower", () => {
    // (0.85 - 0.05) * 10 is 7.999999999999999 in floating point.
    expect(rateAxis([0.85, 0.92], true).floor).toBe(0.8);
    expect(rateAxis([0.95, 0.98], true).floor).toBe(0.9);
  });

  it("marks every 5 points on a narrow axis", () => {
    expect(rateAxis([0.96, 0.98], true)).toEqual({
      floor: 0.9,
      marks: [0.9, 0.95, 1],
    });
  });

  it("keeps the full axis for readings near zero", () => {
    expect(rateAxis([0.12, 0.6], true).floor).toBe(0);
    expect(rateAxis([], true).floor).toBe(0);
  });
});

describe("DetailChart", () => {
  it("heads the chart with the period's figures, the end in the direction's colour", () => {
    draw({ period, fit: true, smooth: true });
    const head = screen.getByTestId("detail-chart-period");
    // The period's 92%, not the chart's first day (91%).
    expect(head).toHaveTextContent("92% → 61%");
    expect(head).toHaveAttribute("title", period.tip);
    expect(within(head).getByText("61%")).toHaveStyle({
      color: theme.palette.error.main,
    });
    expect(screen.queryByText("91% → 61%")).toBeNull();
  });

  it("fits the rate axis and smooths the line", () => {
    const { container } = draw({ period, fit: true, smooth: true });
    expect(screen.getByText("50%")).toBeInTheDocument();
    expect(screen.getByText("100%")).toBeInTheDocument();
    expect(screen.queryByText("0%")).toBeNull();
    expect(container.querySelector("svg path").getAttribute("d")).toMatch(/C/);
  });

  it("reads a day's change against the day before at the cursor", () => {
    draw();
    const slider = screen.getByRole("slider");
    // The last day: 61%, as the day before. Under half a point says
    // nothing, as the design's chart tip does.
    expect(slider.getAttribute("aria-valuetext")).toMatch(/ · 61% resolved$/);
    // Back to the first day of the fall: 30 points down.
    for (let i = 0; i < 6; i += 1)
      fireEvent.keyDown(slider, { key: "ArrowLeft" });
    expect(slider.getAttribute("aria-valuetext")).toMatch(
      / · 61% resolved · −30 pts vs the day before$/,
    );
    // The first day has no day before.
    fireEvent.keyDown(slider, { key: "Home" });
    expect(slider.getAttribute("aria-valuetext")).not.toMatch(/day before/);
  });

  it("says one point, not one pts", () => {
    const close = series.map((point, i) => ({
      ...point,
      resolution: i === 13 ? 0.62 : 0.61,
    }));
    draw({ series: close });
    expect(screen.getByRole("slider").getAttribute("aria-valuetext")).toMatch(
      / · 62% resolved · \+1 pt vs the day before$/,
    );
  });

  it("shows the day at the crosshair in a card beside it, keeping the header", () => {
    draw({ period });
    const slider = screen.getByRole("slider");
    expect(screen.queryByTestId("detail-chart-tip")).toBeNull();
    fireEvent.focus(slider);
    for (let i = 0; i < 6; i += 1)
      fireEvent.keyDown(slider, { key: "ArrowLeft" });
    const tip = screen.getByTestId("detail-chart-tip");
    // Dec 7, the first day of the fall: its rate, its change and its volume.
    expect(tip).toHaveTextContent("Dec 7");
    expect(within(tip).getByText("Resolved")).toBeInTheDocument();
    expect(within(tip).getByText("61%")).toBeInTheDocument();
    expect(within(tip).getByText("−30 pts vs the day before")).toBeTruthy();
    expect(within(tip).getByText("900")).toBeInTheDocument();
    // The header keeps the period's figures while a day is read.
    expect(screen.getByTestId("detail-chart-period")).toHaveTextContent(
      "92% → 61%",
    );
    fireEvent.blur(slider);
    expect(screen.queryByTestId("detail-chart-tip")).toBeNull();
  });

  it("reads as before without the live options", () => {
    const { container } = draw();
    expect(screen.queryByTestId("detail-chart-period")).toBeNull();
    expect(screen.getByText("91% → 61%")).toBeInTheDocument();
    expect(screen.getByText("0%")).toBeInTheDocument();
    const path = container.querySelector("svg path").getAttribute("d");
    expect(path).toMatch(/^M/);
    expect(path).not.toMatch(/C/);
  });

  it("names any rate it draws, and an alert's dashed line", () => {
    draw({
      period,
      fit: true,
      title: "Ended badly over time",
      lineName: "Ended",
      threshold: { value: 0.45, label: "Alert below 45%" },
    });
    expect(
      screen.getByRole("region", { name: "Ended badly over time" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Ended")).toBeInTheDocument();
    expect(screen.getByTestId("detail-chart-threshold")).toHaveTextContent(
      "Alert below 45%",
    );
    // The fitted axis reaches down to the alert's line.
    expect(screen.getByText("40%")).toBeInTheDocument();
  });
});
