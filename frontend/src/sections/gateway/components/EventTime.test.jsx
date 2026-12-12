import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import EventTime from "./EventTime";

const NOW = new Date(2026, 10, 22, 15, 0, 0);

describe("EventTime", () => {
  it("renders a <time> with the instant as dateTime and the full timestamp as its title", () => {
    const when = new Date(2026, 10, 20, 10, 0, 12);
    render(<EventTime value={when} now={NOW} />);
    const el = screen.getByText("Nov 20, 10:00 AM");
    expect(el.tagName).toBe("TIME");
    expect(el).toHaveAttribute("dateTime", when.toISOString());
    expect(el.getAttribute("title")).toMatch(/^Nov 20, 2026, 10:00:12 AM/);
  });

  it("renders today's event as the clock only", () => {
    render(<EventTime value={new Date(2026, 10, 22, 6, 41)} now={NOW} />);
    expect(screen.getByText("06:41 AM").tagName).toBe("TIME");
  });

  it("renders the fallback, not a <time>, for no value", () => {
    const { container } = render(<EventTime value={null} fallback="Never" />);
    expect(screen.getByText("Never")).toBeInTheDocument();
    expect(container.querySelector("time")).toBeNull();
  });
});
