import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import AdaptProgress from "../starts/AdaptProgress";
import { adaptSteps } from "../starts/adaptSteps";

// Adapting a ready environment to an agent: the page's own step, then the fit's as the server
// reports them while the fit runs.

const step = (key, state, detail = null) => ({ key, state, detail });
const progress = (...steps) => ({
  steps: steps.map(([key, state, detail]) => ({
    ...step(key, state, detail),
    label: key,
  })),
});
const states = (steps) => steps.map((one) => `${one.key}:${one.state}`);

describe("adaptSteps", () => {
  it("starts on the agent's version, before anything is asked of the server", () => {
    expect(
      states(
        adaptSteps({ version: "running", progress: null, fitRunning: false }),
      ),
    ).toEqual([
      "version:running",
      "agent:pending",
      "map:pending",
      "check:pending",
      "count:pending",
    ]);
  });

  it("puts the fit's first step under way before the server's first answer", () => {
    const steps = adaptSteps({
      version: "done",
      progress: null,
      fitRunning: true,
    });
    expect(states(steps)).toEqual([
      "version:done",
      "agent:running",
      "map:pending",
      "check:pending",
      "count:pending",
    ]);
    expect(steps[1].label).toBe("Reading your agent's tools");
  });

  it("follows the server's steps as they advance, keeping their own labels", () => {
    const steps = adaptSteps({
      version: "done",
      progress: {
        steps: [
          {
            key: "agent",
            label: "Reading your agent's tools",
            state: "done",
            detail: "11 tools",
          },
          {
            key: "map",
            label: "Mapping tools",
            state: "done",
            detail: "21 of 30 tools mapped",
          },
          {
            key: "check",
            label: "Checking unclear pairs",
            state: "running",
            detail: "9 unclear",
          },
          {
            key: "count",
            label: "Counting the cases it can measure",
            state: "pending",
            detail: null,
          },
        ],
      },
      fitRunning: true,
    });
    expect(states(steps)).toEqual([
      "version:done",
      "agent:done",
      "map:done",
      "check:running",
      "count:pending",
    ]);
    expect(steps[2].detail).toBe("21 of 30 tools mapped");
  });

  it("puts a failure the server never recorded on the step under way", () => {
    const steps = adaptSteps({
      version: "done",
      progress: progress(["agent", "done"], ["map", "running"]),
      fitRunning: false,
      error: "the request timed out",
    });
    expect(steps.find((one) => one.state === "failed")).toMatchObject({
      key: "map",
      detail: "the request timed out",
    });
  });

  it("keeps the failure the server recorded", () => {
    const steps = adaptSteps({
      version: "done",
      progress: progress([
        "agent",
        "failed",
        "this agent's tools can't be read",
      ]),
      fitRunning: false,
      error: "this agent's tools can't be read",
    });
    expect(steps.filter((one) => one.state === "failed")).toHaveLength(1);
    expect(steps[1]).toMatchObject({ key: "agent", state: "failed" });
  });
});

describe("AdaptProgress", () => {
  it("fills a bar with the steps done and names the step under way", () => {
    render(
      <AdaptProgress
        agentName="ShopMate"
        steps={adaptSteps({
          version: "done",
          progress: progress(["agent", "done", "11 tools"], ["map", "running"]),
          fitRunning: true,
        })}
      />,
    );
    const shown = screen.getByRole("status", {
      name: "Adapting the environment to ShopMate",
    });
    expect(
      within(shown).getByText("Step 3 of 5 · 2 done, 3 left"),
    ).toBeInTheDocument();
    expect(
      within(shown).getByText("map").closest("[data-state]"),
    ).toHaveAttribute("data-state", "running");
    // Two of five done and a third under way: two and a half fifths of the bar.
    expect(
      within(shown).getByRole("progressbar", { name: "2 of 5 steps done" }),
    ).toHaveAttribute("aria-valuenow", "50");
    // Only the step under way is named; finished ones are counted, not listed.
    expect(within(shown).queryByText(/11 tools/)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("names the failed step and why, with a retry", () => {
    const retry = vi.fn();
    render(
      <AdaptProgress
        agentName="ShopMate"
        onRetry={retry}
        steps={adaptSteps({
          version: "done",
          progress: progress([
            "agent",
            "failed",
            "this agent's tools can't be read from its provider",
          ]),
          fitRunning: false,
        })}
      />,
    );
    expect(
      screen.getByText("Adapting to your agent stopped"),
    ).toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(within(alert).getByText("agent failed.")).toBeInTheDocument();
    expect(
      within(alert).getByText(
        "this agent's tools can't be read from its provider",
      ),
    ).toBeInTheDocument();
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalled();
  });
});
