import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import VolumeBarChart, { formatVolumeUtcDayLabel } from "../VolumeBarChart";

describe("formatVolumeUtcDayLabel", () => {
  it("anchors index 29 on UTC today and counts back in UTC calendar days", () => {
    // 2026-12-21T01:30:00Z is still Dec 20 in UTC-8, but index 29 is UTC Dec 21
    // and index 28 is UTC Dec 20.
    const lateUtcRollover = new Date("2026-12-21T01:30:00Z");
    expect(formatVolumeUtcDayLabel(29, lateUtcRollover)).toBe("Dec 21");
    expect(formatVolumeUtcDayLabel(28, lateUtcRollover)).toBe("Dec 20");
    expect(formatVolumeUtcDayLabel(0, lateUtcRollover)).toBe("Nov 22");

    // 2026-12-20T19:00:00Z is already Dec 21 in UTC+5:30, but index 29 is UTC Dec 20.
    const earlyUtcRollover = new Date("2026-12-20T19:00:00Z");
    expect(formatVolumeUtcDayLabel(29, earlyUtcRollover)).toBe("Dec 20");
    expect(formatVolumeUtcDayLabel(28, earlyUtcRollover)).toBe("Dec 19");
  });

  it("rolls cleanly across year boundaries in UTC", () => {
    const newYearsDay = new Date("2026-01-01T00:15:00Z");
    expect(formatVolumeUtcDayLabel(29, newYearsDay)).toBe("Jan 1");
    expect(formatVolumeUtcDayLabel(28, newYearsDay)).toBe("Dec 31");
  });
});

describe("VolumeBarChart UTC hover labels", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("displays the UTC calendar date when hovering a bar across a timezone date boundary", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-21T01:30:00Z"));

    const dailyVolume = Array(30).fill(0);
    dailyVolume[28] = 7;

    const { container } = render(
      <VolumeBarChart dailyVolume={dailyVolume} height={28} />,
    );
    const bars = Array.from(container.firstChild.firstChild.children);
    expect(bars).toHaveLength(30);

    fireEvent.mouseEnter(bars[28]);
    expect(screen.getByText("Dec 20")).toBeInTheDocument();
    expect(screen.getByText("7")).toBeInTheDocument();

    fireEvent.mouseEnter(bars[29]);
    expect(screen.getByText("Dec 21")).toBeInTheDocument();
    expect(screen.getByText("0")).toBeInTheDocument();
  });
});
