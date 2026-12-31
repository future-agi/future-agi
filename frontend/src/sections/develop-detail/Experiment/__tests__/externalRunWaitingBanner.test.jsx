// The waiting banner keeps a run recoverable once the New experiment drawer
// is closed: its id and its commands can be copied from the experiment page.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";

const state = vi.hoisted(() => ({ runs: [] }));
vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  useExperimentDetail: () => ({
    data: { dataset_id: "ds-1", runs: state.runs },
  }),
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/sections/common/Runs/RunChip", () => ({ default: () => null }));
vi.mock("../runTrayStore", () => ({ trackRuns: vi.fn() }));

import ExternalRunWaitingBanner from "../ExternalRunWaitingBanner";

const run = (extra = {}) => ({
  run_id: "run-1",
  label: "#4A",
  name: "LangGraph",
  status: "WaitingForResults",
  target_type: "external",
  progress: { done: 0, total: 30 },
  ...extra,
});
const writeText = vi.fn();

beforeEach(() => {
  writeText.mockReset().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});

const copy = async (name) => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
  return writeText.mock.lastCall[0];
};

describe("ExternalRunWaitingBanner", () => {
  it("copies the run id and the upload command", async () => {
    state.runs = [run()];
    render(<ExternalRunWaitingBanner experimentId="exp-1" />);
    expect(await copy("Copy run ID")).toBe("run-1");
    expect(await copy("Copy upload command")).toBe(
      "fagi experiments upload --file results.jsonl --run-id run-1 --wait",
    );
    expect(
      screen.getByRole("button", { name: "Copy upload command · Copied" }),
    ).toBeInTheDocument();
  });

  it("copies the run command with the dataset and the run", async () => {
    state.runs = [
      run({
        config: {
          kind: "code",
          framework: { id: "langgraph" },
          execution: { mode: "local" },
        },
      }),
    ];
    render(<ExternalRunWaitingBanner experimentId="exp-1" />);
    expect(await copy("Copy run command")).toBe(
      "fagi eval run --dataset-id ds-1 --run-id run-1 agent.py:target",
    );
  });

  it("shows nothing once no run waits", () => {
    state.runs = [run({ status: "Completed" })];
    render(<ExternalRunWaitingBanner experimentId="exp-1" />);
    expect(screen.queryByTestId("external-run-waiting-banner")).toBeNull();
  });
});
