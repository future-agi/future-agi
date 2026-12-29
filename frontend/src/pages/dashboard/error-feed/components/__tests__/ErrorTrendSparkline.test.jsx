/* global process */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import ErrorTrendSparkline from "../ErrorTrendSparkline";

const DAYS = [
  "2026-12-18",
  "2026-12-19",
  "2026-12-20",
  "2026-12-21",
  "2026-12-22",
  "2026-12-23",
  "2026-12-24",
];

const points = (lastValue) =>
  DAYS.map((day, i) => ({
    timestamp: `${day}T00:00:00Z`,
    value: i === DAYS.length - 1 ? lastValue : 0,
  }));

describe("ErrorTrendSparkline", () => {
  let previousZone;

  beforeEach(() => {
    previousZone = process.env.TZ;
    process.env.TZ = "America/New_York";
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-24T02:00:00.000Z"));
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    // Assigning undefined would set the zone to the string "undefined".
    if (previousZone === undefined) delete process.env.TZ;
    else process.env.TZ = previousZone;
  });

  it("labels each bucket with its UTC date in a browser west of UTC", () => {
    // Without the zone the test passes whatever the code does.
    expect(new Date("2026-12-24T00:00:00Z").getDate()).toBe(23);

    const { container } = render(
      <ErrorTrendSparkline data={points(2)} total={2} />,
    );

    expect(screen.getByLabelText("2 events in last 7d")).toBeTruthy();

    const hitZones = container.querySelectorAll("rect");
    expect(hitZones).toHaveLength(7);
    fireEvent.mouseEnter(hitZones[hitZones.length - 1]);
    expect(screen.getByLabelText("Dec 24 (UTC): 2 events")).toBeTruthy();

    fireEvent.mouseEnter(hitZones[0]);
    expect(screen.getByLabelText("Dec 18 (UTC): 0 events")).toBeTruthy();
  });

  it("shows the total it is given, not the sum of the points", () => {
    render(<ErrorTrendSparkline data={points(2)} total={5} />);
    expect(screen.getByLabelText("5 events in last 7d")).toBeTruthy();
  });

  it("shows the dash when the total is 0", () => {
    const { container } = render(
      <ErrorTrendSparkline data={points(0)} total={0} />,
    );
    expect(screen.getByText("—")).toBeTruthy();
    expect(screen.getByLabelText("No events in last 7 days")).toBeTruthy();
    expect(container.querySelector("svg")).toBeNull();
  });
});
