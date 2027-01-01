import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CHIP_LABELS } from "../../live/liveModel";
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
    expect(screen.queryByText(/read$/)).not.toBeInTheDocument();
  });

  // Its count is of the sessions Topics read, a share the project chose.
  it("says that the counts are of a share", async () => {
    render(
      <TopicFacts
        topic={{ chips: [], sessions: 90, share: 0.11 }}
        configStatus="live"
        coverageRate={0.7}
      />,
    );
    fireEvent.mouseOver(screen.getByText("90 sessions · 11% of traffic"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Share of the sessions Topics read in this time range",
    );
    expect(screen.getByText("70% of sessions read")).toBeInTheDocument();
  });

  // The chip stands on what users did: 0% of the sessions may end badly.
  it("says of Few errors what users did, not how the sessions ended", () => {
    const topic = { chips: ["silent_failure"], silent_failure: true };
    const [plain] = headerChips(topic, null);
    expect(plain.label).toBe("Few errors");
    expect(plain.label).toBe(CHIP_LABELS.silent_failure);
    expect(plain.tip).toBe(
      "Users struggle here with few or no errors logged, so mostly behaviour shows the problem",
    );
    const [named] = headerChips(topic, null, {
      silentTip: "Few or no errors in Error Feed, but 38% of users asked again",
    });
    expect(named.tip).toBe(
      "Few or no errors in Error Feed, but 38% of users asked again. Silent failure: users struggle here with few or no errors logged, so mostly behaviour shows the problem.",
    );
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
