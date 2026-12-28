import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import RunCards from "../RunCards";
import { readRun } from "../runModel";
import { serverRuns } from "../testing/runsApi";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const RUN_ID = "01HZX9-run-with-a-long-id";

const RUNS = serverRuns([
  {
    id: "a",
    agent_run_id: RUN_ID,
    agent_id: "support-agent",
    model: "gpt-4o",
    cost: 0.12,
    status_code: 200,
    started_at: "2026-11-11T10:00:00Z",
    latency_ms: 800,
  },
]).map(readRun);

const renderCards = (onOpen = vi.fn()) =>
  render(<RunCards rows={RUNS} onOpen={onOpen} />);

describe("Run cards do not print the run id", () => {
  it("shows an Open run link and a Copy run reference button, not the id", () => {
    const { container } = renderCards();
    expect(screen.getByRole("link", { name: "Open run" })).toHaveAttribute(
      "href",
      `/dashboard/gateway/runs/${RUN_ID}`,
    );
    expect(
      screen.getByRole("button", { name: "Copy run reference" }),
    ).toBeInTheDocument();
    expect(container.textContent).not.toContain(RUN_ID);
  });

  it("copies the id without opening the card", async () => {
    const user = userEvent.setup();
    const onOpen = vi.fn();
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    renderCards(onOpen);
    await user.click(
      screen.getByRole("button", { name: "Copy run reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(RUN_ID);
    expect(onOpen).not.toHaveBeenCalled();
  });
});
