import { describe, expect, it } from "vitest";

import { addLine, addOutput, endLines, folderAfter } from "../lib/terminalText";

const shown = (...pieces) =>
  pieces
    .reduce((blocks, [kind, text]) => addOutput(blocks, kind, text), [])
    .map((block) => block.text);
const out = (...texts) => shown(...texts.map((text) => ["stdout", text]));

describe("terminal output", () => {
  it("puts pieces of one row together", () => {
    expect(out("Collect", "ing pan", "das\nDone\n")).toEqual([
      "Collecting pandas\nDone\n",
    ]);
    expect(
      shown(["stdout", "a"], ["stderr", "warn\n"], ["stdout", "b"]),
    ).toEqual(["a", "warn\n", "b"]);
  });

  it("draws a progress bar on one row", () => {
    expect(out("start\n", "\r10%", "\r20%", "\r100%\n")).toEqual([
      "start\n100%\n",
    ]);
    expect(out("downloading\r\u001b[Kdone\n")).toEqual(["done\n"]);
    expect(out("one\r\ntwo\r", "\nthree")).toEqual(["one\ntwo\nthree"]);
    expect(out("\u001b[32mgreen\u001b[0m\n")).toEqual(["green\n"]);
  });

  it("keeps all that one command may print", () => {
    const row = `${"x".repeat(99)}\n`;
    let blocks = [];
    for (let i = 0; i < 10_000; i += 1)
      blocks = addOutput(blocks, "stdout", row);
    expect(blocks.map((block) => block.text).join("")).toHaveLength(1_000_000);
    blocks = addLine(blocks, "system", "note");
    expect(blocks[blocks.length - 1].text).toBe("note");
  });
});

describe("the folder after a cd", () => {
  const at = (line, from = "/workspace/a") => folderAfter(from, line);

  it("follows a plain cd inside /workspace", () => {
    expect(at("cd src")).toEqual({ folder: "/workspace/a/src" });
    expect(at("cd ../b")).toEqual({ folder: "/workspace/b" });
    expect(at("cd ./x/../y/")).toEqual({ folder: "/workspace/a/y" });
    expect(at("cd ..")).toEqual({ folder: "/workspace" });
    expect(at("cd /workspace/data")).toEqual({ folder: "/workspace/data" });
    expect(at('cd "my files"')).toEqual({ folder: "/workspace/a/my files" });
  });

  it("says when the folder is outside, and leaves the rest to the shell", () => {
    for (const line of ["cd", "cd ~", "cd /tmp", "cd ../..", "cd /workspaces"])
      expect(at(line)).toEqual({ outside: true });
    for (const line of ["cd $HOME", "cd a && ls", "cd a*", "ls", "cd -"])
      expect(at(line)).toBeNull();
  });
});

describe("the end of a command", () => {
  const caps = { exec: { maxOutputBytes: 1_000_000 } };
  const texts = (exit) =>
    endLines(exit, { limit: 60, caps }).map((line) => line.text);

  it("says what the output does not", () => {
    expect(texts({ exitCode: 0, durationMs: 5 })).toEqual([]);
    expect(texts({ exitCode: 2, durationMs: 12 })).toEqual([
      "[exit 2 · 12 ms]",
    ]);
    expect(texts({ exitCode: 137, cancelled: true, durationMs: 5100 })).toEqual(
      ["[stopped · 5.1 s]"],
    );
    expect(texts({ exitCode: 137, timedOut: true })[0]).toMatch(
      /^\[stopped at the time limit of 1 min\].*"Stop after"/,
    );
    expect(texts({ exitCode: 0, truncated: true })[0]).toMatch(
      /^\[output cut after 1 MB\].*output\.txt/,
    );
  });
});
