import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { decisionColumns } from "./decisionColumns";

const NOW = new Date(2026, 11, 20, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => vi.useRealTimers());

// A decision's time is an event: the ruled absolute format, in a <time>.
describe("auto routing decision time (G2)", () => {
  it("renders the Time cell as a ruled <time> with the full timestamp as title", () => {
    const at = new Date(2026, 10, 20, 10, 0, 0);
    const Cell = decisionColumns.find((c) => c.colId === "at").cellRenderer;
    const { container } = render(<Cell value={at.toISOString()} />);
    const time = container.querySelector("time");
    expect(time).not.toBeNull();
    expect(time).toHaveAttribute("dateTime", at.toISOString());
    expect(time).toHaveTextContent("Nov 20, 10:00 AM");
    expect(time.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:00 AM/);
    expect(time.getAttribute("title")).not.toMatch(/ago/);
  });

  it("renders an em dash when there is no time", () => {
    const Cell = decisionColumns.find((c) => c.colId === "at").cellRenderer;
    const { container } = render(<Cell value="" />);
    expect(container.querySelector("time")).toBeNull();
    expect(container).toHaveTextContent("—");
  });
});
