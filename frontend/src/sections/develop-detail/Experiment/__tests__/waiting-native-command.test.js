import { describe, expect, it, vi } from "vitest";
import { waitingOf, terminalRunOf } from "../waitingModel";

// these checks pin the commands a released local run prints
// (when the publish switch is off, sdk-runner-not-released.test.jsx checks the gate).
vi.mock("../sdkRunner", async (importOriginal) => ({
  ...(await importOriginal()),
  SDK_RUN_COMMANDS_PUBLISHED: true,
  sdkCommandsAvailable: () => true,
}));

const run = {
  run_id: "created-run-id",
  label: "#1",
  trials: 3,
  config: {
    kind: "code",
    framework: { id: "langchain" },
    execution: { mode: "local" },
    limits: { tries: 3, concurrency: 2, timeout_s: 90 },
    row_labels: ["T2", "T5"],
  },
};

describe("post-create local command", () => {
  const waitOf = (r) =>
    waitingOf(
      r,
      { entryId: "langchain", mode: "local", config: r.config },
      { datasetId: "dataset-1" },
    );
  const once = {
    ...run,
    trials: 1,
    config: { ...run.config, limits: { tries: 1 } },
  };
  it("starts a one-try run with fagi and the persisted run id", () => {
    const wait = waitOf(once);
    expect(wait.command).toBe(
      "fagi eval run --dataset-id dataset-1 --run-id created-run-id agent.py:target",
    );
    expect(wait.install).toBe("npm i -g @future-agi/cli");
    expect(wait.unavailable).toBeNull();
    expect(terminalRunOf(once, { datasetId: "dataset-1" }).command).toBe(
      wait.command,
    );
  });
  it("starts a run with several tries from the short script", () => {
    const wait = waitOf(run);
    expect(wait.command).toBe("python run_experiment.py");
    expect(wait.fileName).toBe("run_experiment.py");
    expect(wait.install).toBe("pip install -U futureagi");
  });
  it("keeps the full script's start and retry lines beside either", () => {
    [once, run].forEach((r) => {
      const { standalone } = waitOf(r);
      expect(standalone.command).toMatch(
        /^python run_and_upload\.py --agent \S+ --run created-run-id$/,
      );
      expect(standalone.resumeCommand).toMatch(
        /^python run_and_upload\.py --agent \S+ --rows failed --run created-run-id$/,
      );
    });
  });
  it("starts a harness run with its own runner and limits", () => {
    const wait = waitingOf({
      ...run,
      config: {
        kind: "harness",
        harness: { id: "claude_code" },
        execution: { mode: "local" },
        limits: { tries: 3, concurrency: 2, timeout_s: 90 },
      },
    });
    expect(wait.way).toBe("harness");
    expect(wait.command).toBe(
      "python run_harness_and_upload.py --workdir . --run created-run-id --trials 3 --concurrency 2 --timeout-s 90",
    );
  });
  it("does not offer a local runner for uncreated or nonlocal runs", () => {
    expect(terminalRunOf({ ...run, run_id: null })).toBeNull();
    for (const mode of ["ci", "sandbox", "remote", "upload"]) {
      expect(
        terminalRunOf({
          ...run,
          config: { ...run.config, execution: { mode } },
        }),
      ).toBeNull();
    }
  });
});
