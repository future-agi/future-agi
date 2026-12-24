import { describe, expect, it } from "vitest";

import {
  addLine,
  addOutput,
  asWritten,
  endLines,
  folderAfter,
  isAlone,
} from "../lib/terminalText";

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
    // A spinner: erase the row, go to its first column.
    expect(out("a 1", "\u001b[2K\u001b[1Ga 2", "\u001b[2K\u001b[Ga 3")).toEqual(
      ["a 3"],
    );
    expect(out("\u{1F600}abc\rx")).toEqual(["xabc"]);
  });

  it("puts a terminal code together that came in two pieces", () => {
    expect(out("one \u001b[3", "2mtwo\u001b", "[0m three")).toEqual([
      "one two three",
    ]);
    expect(shown(["stdout", "a\u001b["], ["stderr", "31 rows"])).toEqual([
      "a",
      "31 rows",
    ]);
  });

  // A link and a title may end with BEL or with ESC \.
  const ENDS = [["\u0007"], ["\u001b\\"]];
  const link = (end) =>
    `\u001b]8;;https://a.test/r?id=1${end}report\u001b]8;;${end}`;

  it.each(ENDS)("shows all that comes after a link or a title (%j)", (end) => {
    const text = `Report: ${link(end)}\nTotal: 42 rows, 3 failed\n`;
    const plain = "Report: report\nTotal: 42 rows, 3 failed\n";
    expect(out(text)).toEqual([plain]);
    expect(out(`\u001b]0;build${end}step 1\nFAILED: 2\n`)).toEqual([
      "step 1\nFAILED: 2\n",
    ]);
    expect(
      shown(["stdout", text], ["stderr", "warn\n"], ["stdout", "row B\n"]),
    ).toEqual([plain, "warn\n", "row B\n"]);
    // Cut anywhere, it comes together again.
    for (let at = 1; at < text.length; at += 1)
      expect(out(text.slice(0, at), text.slice(at))).toEqual([plain]);
    expect(out(...text)).toEqual([plain]);
  });

  it("never holds text back: what looks like a code may be none", () => {
    const stray = "head\n\u001b]notes\nline 1\nline 2\n";
    expect(out(stray)).toEqual([stray]);
    expect(out("a \u001b]8;;last words")).toEqual(["a \u001b]8;;last words"]);
    expect(shown(["stdout", "a \u001b]0;b"], ["stderr", "warn\n"])).toEqual([
      "a \u001b]0;b",
      "warn\n",
    ]);
    expect(out("a \u001b]0;b", "c\u001b", "\\d")).toEqual(["a d"]);
    expect(out(`${"x".repeat(9000)}\n\u001b]0;b`, "\u0007end")).toEqual([
      `${"x".repeat(9000)}\nend`,
    ]);
  });

  it("leaves out the other codes of common programs", () => {
    const codes = [
      "[38:2::255:0:0m",
      "[>4;1m",
      "[?2004h",
      "[2 q",
      "[3~",
      "(B",
      "7",
      "=",
      "Pq#0~\u001b\\",
    ];
    for (const code of codes)
      expect(out(`one\u001b${code} two`)).toEqual(["one two"]);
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

  it("keeps output that goes back and forth between two streams, and says when the first of it is gone", () => {
    const both = (count) => {
      let blocks = [];
      for (let i = 1; i <= count; i += 1) {
        blocks = addOutput(blocks, "stdout", `row ${i}\n`);
        blocks = addOutput(blocks, "stderr", `warning ${i}\n`);
      }
      return blocks.map((block) => block.text);
    };
    const all = both(500);
    expect(all).toHaveLength(1000);
    expect(all[0]).toBe("row 1\n");
    const cut = both(3000);
    expect(cut[0]).toBe("[earlier output is not shown]");
    expect(cut.filter((text) => text === cut[0])).toHaveLength(1);
    expect(cut[cut.length - 1]).toBe("warning 3000\n");
    expect(cut.length).toBeGreaterThan(1500);
  });
});

describe("a whole text", () => {
  it("stands as a terminal leaves it", () => {
    expect(asWritten("plain\n")).toBe("plain\n");
    expect(asWritten("a\r\nb\r\r\nc")).toBe("a\nb\nc");
    expect(asWritten("10%\r50%\r\r100%")).toBe("100%");
    expect(asWritten("\u001b[1;31mError\u001b[0m: no\u001b[")).toBe(
      "Error: no",
    );
  });

  it("is read at once, also when it only goes back to the start of the row", () => {
    expect(asWritten("\r".repeat(1_000_000))).toBe("");
    expect(out("\r".repeat(1_000_000), "end")).toEqual(["end"]);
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
    expect(at("cd my\\ files")).toEqual({ folder: "/workspace/a/my files" });
    expect(at("cd -- -x")).toEqual({ folder: "/workspace/a/-x" });
  });

  it("says when the folder is outside, and leaves the rest to the shell", () => {
    const outside = "cd|cd --|cd ~|cd /tmp|cd ../..|cd /workspaces";
    for (const line of outside.split("|"))
      expect(at(line)).toEqual({ outside: true });
    const others =
      "cd $HOME|cd a && ls|cd a*|ls|cd -|cd -- -|cd -P|cd -L src|cd #a|cd\nsrc";
    for (const line of others.split("|")) expect(at(line)).toBeNull();
  });
});

it("knows a line that stands alone", () => {
  for (const line of ["cd 'a'b", "cd $HOME ", "cd -P b"])
    expect(isAlone(line)).toBe(true);
  for (const line of ["cd a && ls", "cd a; ls", "cd a | ls", "cd a\nls"])
    expect(isAlone(line)).toBe(false);
});

describe("the end of a command", () => {
  const caps = {
    exec: {
      defaultTimeoutSeconds: 60,
      maxTimeoutSeconds: 900,
      maxOutputBytes: 1_000_000,
    },
  };
  const texts = (exit, limit = 60) =>
    endLines(exit, { limit, caps }).map((line) => line.text);

  it("says what the output does not", () => {
    expect(texts({ exitCode: 0, durationMs: 5 })).toEqual([]);
    expect(texts({ exitCode: 2, durationMs: 12 })).toEqual([
      "[exit 2 · 12 ms]",
    ]);
    // A command that was ended has no exit code.
    const ended = { exitCode: null, signal: "SIGKILL", durationMs: 5100 };
    expect(texts({ ...ended, cancelled: true })).toEqual(["[stopped · 5.1 s]"]);
    expect(texts({ ...ended, timedOut: true })[0]).toMatch(
      /^\[stopped at the time limit of 1 min\].*"Stop after"/,
    );
    expect(texts({ ...ended, timedOut: true }, 900)).toEqual([
      "[stopped at the time limit of 15 min] This is the longest time here.",
    ]);
    expect(texts({ ...ended, timedOut: true }, null)).toEqual([
      "[stopped at the time limit]",
    ]);
    expect(texts({ exitCode: 0, truncated: true })[0]).toMatch(
      /^\[output cut after 1 MB\].*output\.txt/,
    );
  });

  it("never lets a command that was killed look like a good end", () => {
    const killed = { exitCode: null, timedOut: false, cancelled: false };
    expect(texts({ ...killed, signal: "SIGKILL", durationMs: 1800 })).toEqual([
      expect.stringMatching(
        /^\[ended without an exit code \(SIGKILL\) · 1\.8 s\] .*out of memory/,
      ),
    ]);
    expect(texts({ ...killed, signal: "SIGTERM" })).toEqual([
      "[ended without an exit code (SIGTERM)]",
    ]);
    expect(texts({ ...killed, error: "channel closed" })).toEqual([
      "[the end of this command is not known: channel closed] It may have run in part, or not at all.",
    ]);
    // Two commands on one line: the shell reports the kill as 137.
    expect(texts({ exitCode: 137 })[0]).toMatch(/^\[exit 137\] .*memory/);
  });
});
