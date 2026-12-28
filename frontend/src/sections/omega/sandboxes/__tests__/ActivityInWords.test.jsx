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

describe("who did it", () => {
  const by = (fields) => ({ ...line("sandbox.snapshot"), ...fields });

  it("says You for the reader, the name of a colleague, and nobody's id", async () => {
    const rows = await show(
      by({ byYou: true, actorName: "Tavi" }),
      by({ actor: "acc_2", actorName: "Olga" }),
      by({ actor: "acc_gone" }),
      by({ actor: "system:idle-reaper" }),
      by({ actor: "system:membership" }),
    );
    expect(rows.map((shown) => shown.lastElementChild.textContent)).toEqual([
      "You",
      "Olga",
      "Workspace member",
      "Automatic (idle)",
      "Automatic",
    ]);
    expect(screen.getByTestId("activity-list").textContent).not.toMatch(
      /acc_|system:|Tavi/,
    );
  });

  it("says that older actions are left out when the answer is full, and only then", async () => {
    const lines = (count) =>
      Array.from({ length: count }, (_, index) =>
        line("sandbox.exec", { command: `echo ${index}` }, "ok", index),
      );
    const { unmount } = renderSandboxes(
      <ActivityTab sandbox={sandboxView()} />,
      { api: fakeApi({ activity: vi.fn(async () => lines(100)) }) },
    );
    expect(await screen.findByTestId("activity-older")).toHaveTextContent(
      "Only the newest 100 actions are shown.",
    );
    expect(screen.getAllByTestId("activity-row")).toHaveLength(100);
    unmount();
    await show(...lines(99));
    expect(screen.queryByTestId("activity-older")).not.toBeInTheDocument();
  });
});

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
    ["sandbox.code.context.create", "timed_out", "Tried to start a code"],
    ["sandbox.code.context.restart", "cancelled", "Tried to restart a code"],
  ])("%s with %s was not done", async (verb, outcome, words) => {
    const shown = await row(verb, {}, outcome);
    expect(shown).toHaveTextContent(words);
    expect(shown).toHaveTextContent(outcome.replace("_", " "));
  });

  it.each([
    ["sandbox.exec", "failed", { exitCode: 2 }, "Ran a command"],
    ["sandbox.code", "error", {}, "Ran code"],
    ["sandbox.exec", "timed_out", { exitCode: -1 }, "Ran a command"],
    ["sandbox.computer_pipe", "idle", { exitCode: -1 }, "Ran a command"],
    ["sandbox.computer_pipe", "overflow", { exitCode: -1 }, "Ran a command"],
  ])("%s with %s did run", async (verb, outcome, detail, words) => {
    expect(await row(verb, detail, outcome)).toHaveTextContent(words);
  });

  it.each([
    ["sandbox.exec", "Sent a command, and its end is not known"],
    ["sandbox.computer_pipe", "Sent a command, and its end is not known"],
    ["sandbox.code", "Sent code, and its end is not known"],
  ])("%s whose connection broke may have run", async (verb, words) => {
    const shown = await row(verb, { exitCode: -1 }, "runtime_error");
    expect(shown).toHaveTextContent(words);
    expect(shown).not.toHaveTextContent("Tried to");
  });

  it("a snapshot that was saved is not called tried when its sandbox had trouble afterwards", async () => {
    const saved = { snapshotId: "snap_1", operationCompleted: true };
    const [done, not] = await show(
      line("sandbox.snapshot", saved, "sandboxes_unavailable", 1),
      line("sandbox.snapshot", {}, "sandboxes_unavailable", 2),
    );
    expect(done).toHaveTextContent("Took a snapshot");
    expect(done).toHaveTextContent("sandboxes unavailable");
    expect(not).toHaveTextContent("Tried to take a snapshot");
  });

  it("says when a refused deletion of a folder may have removed some of it", async () => {
    const all = { path: "old", recursive: true };
    const one = { path: "old", recursive: false };
    const [stuck, ...others] = await show(
      line("sandbox.file.delete", all, "conflict", 1),
      line("sandbox.file.delete", all, "not_found", 2),
      line("sandbox.file.delete", one, "conflict", 3),
      line("sandbox.file.delete", all, "ok", 4),
    );
    expect(stuck).toHaveTextContent("Tried to delete a file or folder");
    expect(stuck).toHaveTextContent("some of it may be gone");
    others.forEach((other) =>
      expect(other).not.toHaveTextContent("may be gone"),
    );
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

  it("keeps the start of an earlier try to wake up", async () => {
    const shown = await show(
      line("sandbox.resume", {}, "ok", 30),
      line("sandbox.exec", {}, "ok", 31),
      line("sandbox.start", { cause: "resume" }, "ok", 32),
      line("sandbox.hibernate", {}, "ok", 60),
      line("sandbox.start", { cause: "resume" }, "ok", 100),
    );
    expect(shown.map((item) => item.dataset.verb)).toEqual([
      "sandbox.resume",
      "sandbox.exec",
      "sandbox.hibernate",
      "sandbox.start",
    ]);
  });
});
