import React from "react";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import ConnectedAccountPlayground from "../ConnectedAccountPlayground";

const run = vi.hoisted(() => vi.fn());
vi.mock("../../providers/hooks/useConnectedAccountModels", async (orig) => ({
  ...(await orig()),
  default: () => ({
    connectedModels: [],
    groupedByProvider: [],
    isLoading: false,
  }),
  useConnectedTestRun: () => ({
    running: false,
    result: null,
    run,
    reset: vi.fn(),
  }),
}));

const renderPlayground = (props) =>
  render(
    <HelmetProvider>
      <MemoryRouter>
        <ConnectedAccountPlayground modelKey="pool:openai/gpt-5" {...props} />
      </MemoryRouter>
    </HelmetProvider>,
  );
const prompt = () => screen.getByTestId("connected-playground-prompt");
const runButton = () => screen.getByTestId("connected-playground-run-btn");

describe("ConnectedAccountPlayground prompt", () => {
  it("cuts a longer prompt from a link to what the gateway takes", () => {
    renderPlayground({ initialPrompt: "x".repeat(200) });
    expect(prompt()).toHaveValue("x".repeat(64));
    expect(screen.getByText(/^64 \/ 64 · Connectivity probe/)).toBeVisible();
    expect(screen.queryByLabelText(/System/)).toBeNull();
    fireEvent.click(runButton());
    expect(run).toHaveBeenCalledWith({
      provider: "openai",
      modelId: "gpt-5",
      prompt: "x".repeat(64),
    });
  });

  it("holds Run for text the gateway counts as longer than it looks", () => {
    renderPlayground();
    fireEvent.change(prompt(), { target: { value: "é".repeat(40) } });
    expect(screen.getByText(/^80 \/ 64/)).toBeVisible();
    expect(runButton()).toBeDisabled();
  });
});
