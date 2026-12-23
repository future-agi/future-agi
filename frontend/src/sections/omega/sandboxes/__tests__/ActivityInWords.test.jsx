import React from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import ActivityTab from "../detail/ActivityTab";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";

const NOW = Date.now();
const line = (verb, detail, outcome = "ok", secondsAgo = 0) => ({
  at: new Date(NOW - secondsAgo * 1000).toISOString(),
  verb,
  actor: "acc_1",
  outcome,
  detail,
});
const show = async (...lines) => {
  renderSandboxes(<ActivityTab sandbox={sandboxView()} />, {
    api: fakeApi({ activity: vi.fn(async () => lines) }),
  });
  return screen.findAllByTestId("activity-row");
};
const row = async (...fields) => (await show(line(...fields)))[0];
const colour = (shown) => window.getComputedStyle(shown.lastElementChild).color;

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
    ["sandbox.storage.cleanup", "Cleared temporary files"],
    ["sandbox.stop-intent", "Emergency stop"],
    ["sandbox.stop-kept-in-place", "Emergency stop: the files were kept"],
    ["network-policy", "Changed the network rules"],
    ["sandbox.artifact.read", "Read a file from the agent's computer"],
    ["sandbox.artifact.archive", "Downloaded a folder from the agent's"],
    ["sandbox.something.new", "Other activity"],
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

  it("a clean-up that freed nothing names no amount", async () => {
    const shown = await row("sandbox.storage.cleanup", { reclaimedBytes: 0 });
    expect(shown).not.toHaveTextContent("freed");
  });

  it("a new sandbox shows its size, and the same size is not shown twice", async () => {
    const size = { cpus: 2, memoryMb: 4096 };
    const same = { ...size, cpusBefore: 2, memoryMbBefore: 4096 };
    const [made, resized] = await show(
      line("sandbox.create", size, "ok", 1),
      line("sandbox.resize", same, "ok", 2),
    );
    expect(made).toHaveTextContent("2 CPU, 4 GiB");
    expect(resized).toHaveTextContent("2 CPU, 4 GiB");
    expect(resized).not.toHaveTextContent("→");
  });
});

describe("how an action ended", () => {
  it.each([
    ["sandbox.snapshot.delete", "not_found", "Tried to delete a snapshot"],
    ["sandbox.code.context.create", "failed", "Tried to start a code session"],
    ["sandbox.code", "refused", "Tried to run code"],
    ["sandbox.exec", "runtime_error", "Tried to run a command"],
  ])("%s with %s was not done", async (verb, outcome, words) => {
    const shown = await row(verb, {}, outcome);
    expect(shown).toHaveTextContent(words);
    expect(shown).toHaveTextContent(outcome.replace("_", " "));
  });

  it.each([
    ["sandbox.exec", "failed", { exitCode: 2 }, "Ran a command"],
    ["sandbox.code", "error", {}, "Ran code"],
    ["sandbox.exec", "timed_out", { exitCode: -1 }, "Ran a command"],
  ])("%s with %s did run", async (verb, outcome, detail, words) => {
    expect(await row(verb, detail, outcome)).toHaveTextContent(words);
  });

  it("shows only what went wrong in red", async () => {
    const [failed, ...fine] = await show(
      line("sandbox.computer_pipe", { exitCode: 1 }, "exited", 1),
      line("sandbox.computer_pipe", { exitCode: 0 }, "exited", 2),
      line("sandbox.computer_pipe", { exitCode: -1 }, "closed", 3),
      line("network-policy", {}, "applied", 4),
      line("network-policy", {}, "pending", 5),
      line("sandbox.exec", { exitCode: 0 }, "ok", 6),
      line("sandbox.exec", {}, null, 7),
    );
    expect(new Set(fine.map(colour)).size).toBe(1);
    expect(colour(failed)).not.toBe(colour(fine[0]));
    expect(fine[0]).not.toHaveTextContent("exited");
  });

  it("writes waking up as one line, and keeps other starts", async () => {
    const shown = await show(
      line("sandbox.resume", {}, "ok", 1),
      line("sandbox.start", { cause: "resume" }, "ok", 2),
      line("sandbox.start", { cause: "runtime_restart" }, "ok", 500),
      line("sandbox.start", { cause: "auto_resume" }, "ok", 900),
    );
    expect(shown.map((item) => item.dataset.verb)).toEqual([
      "sandbox.resume",
      "sandbox.start",
      "sandbox.start",
    ]);
  });
});
