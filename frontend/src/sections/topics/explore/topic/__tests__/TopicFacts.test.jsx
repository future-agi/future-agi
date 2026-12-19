import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import TopicFacts, { headerChips } from "../TopicFacts";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// The facts row under a topic's name: Live, its count, since when.

describe("the facts row", () => {
  it("reads Live for a topic Topics sorts new units into", () => {
    render(
      <TopicFacts
        topic={{ chips: [], sessions: 12 }}
        configStatus="live"
        units="runs"
      />,
    );
    expect(screen.getByText("Live")).toBeInTheDocument();
    expect(screen.getByText("12 runs")).toBeInTheDocument();
  });

  // Its Couldn't sort is a state chip (headerChips), as an added topic's
  // Sorting is, so it shows once, worded in the project's units.
  it("says Couldn't sort, not Live, for a topic its sort could not seed", async () => {
    const topic = { chips: ["unsorted"], sessions: 0 };
    render(
      <TopicFacts
        topic={topic}
        configStatus="live"
        units="runs"
        chips={headerChips(topic, null, { units: "runs" })}
      />,
    );
    expect(screen.queryByText("Live")).not.toBeInTheDocument();
    expect(screen.getAllByText("Couldn't sort")).toHaveLength(1);
    fireEvent.mouseOver(screen.getByText("Couldn't sort"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Topics couldn't match this topic to your runs here",
    );
  });
});
