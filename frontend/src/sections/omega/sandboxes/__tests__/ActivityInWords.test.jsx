import React from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import ActivityTab from "../detail/ActivityTab";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";

const row = async (verb, detail, actor = "acc_1") => {
  const line = {
    at: new Date().toISOString(),
    verb,
    actor,
    outcome: "ok",
    detail,
  };
  renderSandboxes(<ActivityTab sandbox={sandboxView()} />, {
    api: fakeApi({ activity: vi.fn(async () => [line]) }),
  });
  return screen.findByTestId("activity-row");
};

describe("the activity of a sandbox, in words", () => {
  it.each([
    ["sandbox.resize", "Changed the size"],
    ["sandbox.start", "Container started"],
    ["sandbox.pause", "Paused"],
    ["sandbox.code", "Ran code"],
    ["sandbox.code.context.create", "Started a code session"],
    ["sandbox.code.context.restart", "Restarted a code session"],
    ["sandbox.code.context.remove", "Ended a code session"],
    ["sandbox.startService", "Started a service"],
    ["sandbox.stopService", "Stopped a service"],
    ["sandbox.previewToken", "Made a preview link"],
    ["sandbox.exec.signal", "Sent a signal to a command"],
    ["sandbox.exec.stdin", "Sent input to a command"],
    ["sandbox.computer_pipe", "Ran a command"],
    ["sandbox.snapshot.delete", "Deleted a snapshot"],
    ["sandbox.storage.cleanup", "Cleaned up files"],
    ["sandbox.stop-intent", "Emergency stop"],
  ])("%s reads as %s", async (verb, words) => {
    const shown = await row(verb);
    expect(shown).toHaveTextContent(words);
    expect(shown).not.toHaveTextContent(verb);
  });

  it("a resize shows the old and the new size", async () => {
    const shown = await row("sandbox.resize", {
      cpusBefore: 0.5,
      memoryMbBefore: 1024,
      cpus: 2,
      memoryMb: 4096,
    });
    expect(shown).toHaveTextContent("0.5 CPU, 1 GiB → 2 CPU, 4 GiB");
  });

  it("a resize without the old size shows the new one", async () => {
    const shown = await row("sandbox.resize", { cpus: 2, memoryMb: 4096 });
    expect(shown).toHaveTextContent("2 CPU, 4 GiB");
    expect(shown).not.toHaveTextContent("→");
  });

  it("a clean-up shows how much it freed", async () => {
    const shown = await row("sandbox.storage.cleanup", {
      reclaimedBytes: 2048,
      beforeUsedBytes: 4096,
      afterUsedBytes: 2048,
    });
    expect(shown).toHaveTextContent("2 KiB freed");
  });
});
