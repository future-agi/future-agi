import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import RunCards from "./RunCards";
import { readRun } from "./runModel";
import { serverRuns } from "./testing/runsApi";

vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const RUNS = serverRuns([
  {
    id: "a",
    agent_run_id: "run-triage-b2",
    agent_id: "agent-checkout",
    model: "gpt-4o",
    cost: 0.12,
    status_code: 200,
    started_at: "2026-11-11T10:00:00Z",
    latency_ms: 800,
  },
]).map(readRun);

describe("Run cards at 390 px", () => {
  it("is not a button wrapping the Copy run reference button", () => {
    render(<RunCards rows={RUNS} onOpen={vi.fn()} />);
    const copy = screen.getByRole("button", { name: "Copy run reference" });
    expect(copy.parentElement.closest('[role="button"]')).toBeNull();
    expect(screen.queryByTestId("stacked-row-card")).not.toHaveAttribute(
      "role",
    );
  });

  it("leads with the agent and opens the run from its own Open run link", () => {
    render(<RunCards rows={RUNS} />);
    expect(screen.getByText("agent-checkout")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open run" })).toHaveAttribute(
      "href",
      "/dashboard/gateway/runs/run-triage-b2",
    );
  });

  it("a tap that misses the copy button does nothing", async () => {
    const user = userEvent.setup();
    const onOpen = vi.fn();
    render(<RunCards rows={RUNS} onOpen={onOpen} />);
    await user.click(screen.getByText("agent-checkout"));
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("keeps Copy run reference on one line", () => {
    render(<RunCards rows={RUNS} />);
    const copy = screen.getByRole("button", { name: "Copy run reference" });
    expect(copy.parentElement).toHaveStyle({ whiteSpace: "nowrap" });
  });
});
