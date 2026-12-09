import { describe, expect, it, vi } from "vitest";
import { waitingOf, terminalRunOf } from "../waitingModel";

// OME-403: these checks pin the script command a released local run prints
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
  it("uses the script composer with the persisted run id", () => {
    const wait = waitingOf(run, {
      entryId: "langchain",
      mode: "local",
      config: run.config,
    });
    expect(wait.command).toMatch(
      /^python run_and_upload\.py --agent \S+ --run created-run-id$/,
    );
    expect(wait.resumeCommand).toMatch(
      /^python run_and_upload\.py --agent \S+ --rows failed --run created-run-id$/,
    );
    expect(wait.command).not.toMatch(/futureagi-py|simulate/);
    expect(wait.unavailable).toBeNull();
    expect(terminalRunOf(run).command).toBe(wait.command);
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
