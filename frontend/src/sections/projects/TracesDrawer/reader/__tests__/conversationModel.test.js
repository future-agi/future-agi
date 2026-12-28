import { describe, expect, it } from "vitest";
import {
  callsWords,
  chooseTurns,
  DRAWN,
  drawnOf,
  failuresOf,
  firstTurns,
  gapName,
  isBrief,
  namedLines,
  pastedCode,
  readConversation,
  repeatOf,
  repeatWords,
  replyOf,
  turnName,
  turnsAt,
  withQuotes,
} from "../conversationModel";
import { exactMoney, lasted, later, money } from "../words";

// The words alone: every conversation here is as the session query gives it,
// with nothing said of it. All of them are made up.

const AT = Date.parse("2026-12-20T09:00:00Z");
/** One turn: what the user said and what the agent answered; null leaves a
 * side out. */
const turn = (index, ask, reply, extra = {}) => ({
  traceId: `t-${index + 1}`,
  index,
  startedAt: new Date(AT + index * 60000).toISOString(),
  latencyMs: 1200,
  cost: null,
  tokens: null,
  userId: null,
  evals: [],
  unavailable: [],
  toolCount: 0,
  failedToolCount: 0,
  failedTools: [],
  failure: null,
  messages: [
    ...(ask === null ? [] : [{ role: "user", text: ask }]),
    ...(reply === null ? [] : [{ role: "agent", text: reply }]),
  ],
  ...extra,
});
const talk = (...sides) => sides.map(([ask, reply], k) => turn(k, ask, reply));
const long = (n) =>
  talk(
    ...Array.from({ length: n }, (_, k) => [
      `Question ${k + 1} about my order`,
      `Answer ${k + 1}. ${"It goes on with more words than one line. ".repeat(6)}`,
    ]),
  );

describe("the turns of a conversation", () => {
  it("are called by their place, also where turns before them are not loaded", () => {
    const words = [turn(0, "First", "One"), turn(7, "Eighth", "Eight")];
    const model = readConversation(words, { total: 40 });
    expect(model.turns.map((one) => one.n)).toEqual([1, 8]);
    expect(model.of).toBe(40);
    // No time has passed "since the turn before" that is not there.
    expect(model.at(7).before).toBeNull();
    expect(model.at(3)).toBeNull();
    expect(turnName(model.at(7), model.of)).toMatch(
      /^Turn 8 of 40, \d{1,2}:\d\d(\s[AP]M)?$/,
    );
    const tag = { text: "broke", red: true };
    expect(turnName(model.at(7), model.of, { tag })).toMatch(/, broke$/);
  });

  it("name one that begins like an earlier one by where it differs", () => {
    const task = "Mwangaza metals fabricates steel for export.";
    const { turns } = readConversation(
      talk(
        [`${task} Find the total.`, "Done."],
        [`${task} Find the rate for order E20.`, "Done."],
        [`${task} Find the total.`, null],
        ["yes", null],
        ["yes", null],
      ),
    );
    expect(turns.map((one) => one.says)).toEqual([
      `${task} Find the total.`,
      "… rate for order E20.",
      // Word for word the same again: all of it.
      `${task} Find the total.`,
      "yes",
      "yes",
    ]);
  });

  it("begin with the agent where the user said nothing", () => {
    const [one] = readConversation(
      talk([null, "Hello, how can I help?"]),
    ).turns;
    expect([one.first, one.says]).toEqual(["agent", "Hello, how can I help?"]);
    expect(replyOf(one.exchange)).toBe(0);
    const [mute] = readConversation(talk(["Hello?", null])).turns;
    expect(replyOf(mute.exchange)).toBe(-1);
  });

  it("know which trace begins with them: a recorded call is one of many", () => {
    const one = (index) => ({ ...turn(index, "a", "b"), traceId: "t-1" });
    const { turns } = readConversation([one(0), one(1), one(2)]);
    expect(turns.map((x) => x.runs)).toEqual([true, false, false]);
  });

  it("stay the same objects when another page of them arrives", () => {
    const words = long(12);
    const first = readConversation(words.slice(0, 10), { total: 12 });
    const more = readConversation(words, { total: 12, was: first });
    expect(more.turns.slice(0, 10)).toEqual(first.turns);
    more.turns
      .slice(0, 10)
      .forEach((one, k) => expect(one).toBe(first.turns[k]));
  });
});

describe("what the page checks itself", () => {
  const code = Array.from({ length: 20 }, (_, k) => `value_${k} = ${k} * two`);
  const fence = (lines) => `Here:\n\`\`\`python\n${lines.join("\n")}\n\`\`\``;
  const again = (lines) =>
    readConversation(
      talk(
        ["Write it", fence(code)],
        ["Line 4 is wrong", `Fixed. ${fence(lines)}`],
      ),
    );

  it("says that the code is the same as before", () => {
    const model = again(code);
    const [, second] = model.turns;
    expect(repeatWords(repeatOf(model, second, 1))).toBe(
      "All 20 lines of the code are the same as in ",
    );
    // The number belongs to the code the user ran.
    expect(namedLines(model, second, 1, code)).toEqual([4]);
  });

  it("compares no reply whose end was not sent", () => {
    const reply = fence(code);
    const twice = (first, second) => {
      const words = talk(["Write it", reply], ["Again", reply]);
      words[0].messages[1].cut = first;
      words[1].messages[1].cut = second;
      const model = readConversation(words);
      return repeatOf(model, model.turns[1], 1)?.kind ?? null;
    };
    expect(twice(null, null)).toBe("reply");
    expect(twice(40000, 40000)).toBeNull();
    expect(twice(40000, null)).toBeNull();
    expect(twice(null, 40000)).toBeNull();
  });

  it("does not take over a line number where the code changed", () => {
    const other = code.map((line, k) => (k > 2 ? `new_${line}` : line));
    const model = again(other);
    expect(namedLines(model, model.turns[1], 1, other)).toEqual([]);
  });

  it("takes no line numbers from a log that counts them", () => {
    const log = code.map((line, k) => `app.py: line ${k + 1}: ${line}`);
    const named = (ask) => {
      const model = readConversation(talk([ask, fence(code)]));
      return namedLines(model, model.turns[0], 1, code);
    };
    expect(named(log.slice(2, 4).join("\n"))).toEqual([3, 4]);
    expect(named(log.join("\n"))).toEqual([]);
  });

  it("sets code a user pasted as code", () => {
    const codes = again(code).codes();
    const text = `I get this\n${code.slice(3, 7).join("\n")}\nwhy?`;
    const [from, to] = pastedCode(codes, text);
    expect(text.slice(from, to)).toBe(`${code.slice(3, 7).join("\n")}\n`);
    expect(pastedCode(codes, "nothing of the kind")).toBeNull();
    const trace =
      'Traceback (most recent call last):\n  File "a.py", line 3\nValueError: no';
    expect(pastedCode(codes, trace)).toEqual([0, trace.length]);
    // Code the agent never had, by how its lines end and begin.
    const other =
      "#include <stdio.h>\n\nint main() {\n    int a = 5;\n    print(a);\n    return 0;\n}";
    const asked = `${other}\nWhat does it print?`;
    expect(pastedCode(codes, asked)).toEqual([0, other.length + 1]);
    // The agent repeats only its beginning: all of it is code.
    const more = `${code.slice(0, 5).join("\n")}\n\nfunction last() {\n  a = 1;\n  b = 2;\n  c = 3;\n  go(a, b, c);\n}`;
    expect(pastedCode(codes, more)).toEqual([0, more.length]);
    // Prose with a few of the same signs is prose.
    const prose = `Two things;\nI would like this;\nif you can.\nFor me it is\nimportant that it works.\nThanks {name}`;
    expect(pastedCode(codes, prose)).toBeNull();
  });
});

describe("tool calls", () => {
  const call = (name, input, failed = false, kind = "tool") => ({
    name,
    kind,
    failed,
    input,
    result: "",
    error: "",
  });

  it("know a failure that the same call made good later", () => {
    const { failed, later: good } = failuresOf([
      call("run", "test", true),
      call("run", "test"),
      call("run", "lint", true),
      call("turn", "", true, "step"),
      call("turn", "", false, "step"),
    ]);
    expect([...good]).toEqual([0]);
    // A step of the agent is no call that is tried again.
    expect([...failed]).toEqual([2, 3]);
  });

  it("are said in one line, with the name of one that failed", () => {
    expect(callsWords(1, 0)).toBe("1 tool call");
    expect(callsWords(2, 1, ["refund.status"])).toBe(
      "2 tool calls, refund.status failed",
    );
    // Without the names only how many.
    expect(callsWords(1, 1)).toBe("1 tool call, failed");
    expect(callsWords(3, 3, ["a", "b"])).toBe("3 tool calls, all failed");
    expect(callsWords(9, 2, ["a", "b"])).toBe("9 tool calls, 2 failed");
  });
});

describe("what folds", () => {
  it("leaves short replies open, longer ones only when they are quoted", () => {
    expect(isBrief("Yes, it is done.")).toBe(true);
    const reply = "A sentence of the reply that is quoted here. ".repeat(6);
    expect(isBrief(reply)).toBe(false);
    expect(isBrief(reply, true)).toBe(true);
    expect(isBrief("a\nb\nc\nd")).toBe(false);
  });

  it("names the quotes it hides", () => {
    expect(withQuotes([])).toBe("");
    expect(withQuotes(["A"])).toBe(", with quote A");
    expect(withQuotes(["A", "B"])).toBe(", with quotes A and B");
  });

  it("draws of a very long message its beginning, or what stands around a quote", () => {
    const lines = Array.from({ length: 4000 }, (_, k) => `Line ${k} of a log`);
    const text = lines.join("\n");
    const start = drawnOf(text, []);
    expect(start).toMatchObject({ from: 0, of: text.length });
    expect(start.text.length).toBeLessThanOrEqual(DRAWN);
    const quote = [{ q: "Line 3900 of a log", n: "A", red: true }];
    const around = drawnOf(text, quote);
    expect(around.from).toBeGreaterThan(0);
    expect(around.text).toContain("Line 3900 of a log");
    expect(drawnOf("short", [])).toEqual({ text: "short", from: 0, of: null });
  });
});

describe("which turns are in the page", () => {
  const turns = (n) => readConversation(long(n)).turns;

  it("opens at its beginning with all of them, of a long one with the first", () => {
    expect(firstTurns(turns(26), null, true)).toHaveLength(26);
    expect(firstTurns(turns(500), null, true)).toEqual(
      Array.from({ length: 24 }, (_, k) => k + 1),
    );
  });

  it("opens at a turn with the one before it in two columns", () => {
    const many = turns(500);
    expect(firstTurns(many, 253, true)[0]).toBe(252);
    expect(firstTurns(many, 253, false)[0]).toBe(253);
    expect(firstTurns(many, 253, true)).toHaveLength(25);
    expect(firstTurns(turns(12), 2, true)).toHaveLength(12);
  });

  it("draws all at once of a short conversation only", () => {
    expect(turnsAt(turns(24), 9, 3)).toHaveLength(24);
    expect(turnsAt(turns(500), 253, 100)).toEqual([
      ...[1, 2, 3, 4],
      ...[98, 99, 100, 101, 102, 103],
      ...[251, 252, 253, 254, 255, 256],
      ...[498, 499, 500],
    ]);
  });

  it("lists those there is room for, and names what it leaves out", () => {
    const room = { cost: () => 26, gap: 26, reading: 253 };
    const many = turns(500);
    const items = chooseTurns(many, { ...room, room: 208, stay: [253] });
    expect(items[0]).toBe(1);
    expect(items.at(-1)).toBe(500);
    expect(items).toContain(253);
    expect(items.length).toBeLessThanOrEqual(8);
    expect(gapName(many, items, 1)).toMatch(/^Turns 2 to 25\d$/);
    // What broke stays, wherever one reads.
    const far = chooseTurns(many, {
      ...room,
      reading: 3,
      room: 208,
      stay: [253],
    });
    expect(far).toContain(253);
    const few = chooseTurns(turns(12), { ...room, reading: 1, room: 400 });
    expect(few).toHaveLength(12);
  });
});

describe("numbers and times", () => {
  it("are written as a person would", () => {
    expect([0, 0.00004, 0.0021, 0.0214, 1.5].map(money)).toEqual([
      null,
      "under $0.0001",
      "$0.0021",
      "$0.021",
      "$1.50",
    ]);
    // The tooltip has all of it.
    expect(exactMoney(0.021437)).toContain("0.021437");
    expect(
      [45000, 321000, 19 * 60000, 125 * 60000, 10 * 864e5].map(lasted),
    ).toEqual(["45 s", "5 min 21 s", "19 min", "2 h 5 min", "10 days"]);
    expect([40 * 60000, 6 * 3600000, 10 * 864e5].map(later)).toEqual([
      "40 min later",
      "6 hours later",
      "10 days later",
    ]);
  });
});
