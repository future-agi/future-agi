import { describe, expect, it } from "vitest";
import {
  aboutQuote,
  brokeNotes,
  checkedWords,
  chooseTurns,
  firstTurns,
  gapName,
  isBrief,
  marksOf,
  misfits,
  namedLines,
  pastedCode,
  readConversation,
  reasonOf,
  repeatOf,
  turnsAt,
  withQuotes,
} from "../conversationModel";
import { lasted, later, money } from "../words";
import { quoteOf, reactionOf } from "../../reading/readingWords";
import {
  answer,
  called,
  found,
  long,
  refund,
  said,
} from "../../reading/__tests__/conversations";

const read = (data, options) => readConversation(data, options);
const notes = (model) =>
  misfits(model).map(
    (one) =>
      `${one.text}${one.ref?.text ?? ""}${one.rest ?? ""}${one.quote ?? ""}`,
  );

describe("what the reader says of a conversation", () => {
  it("says what broke, in a few words and in a sentence", () => {
    const model = read(refund());
    expect(model.title).toBe("Refund claimed too early");
    expect(model.why).toBe(
      "The agent said the refund was done while it was still pending.",
    );
    expect(model.name).toBe(model.title);
    // "The user wanted the agent to" is what the label says.
    expect(model.want).toBe("Refund a double charge.");
    expect(model.ending).toEqual({
      label: "Outcome",
      outcome: "Unresolved",
      even: false,
      user: "User asked again and corrected the agent. Frustrated.",
    });
    expect(model.endingMore.user).toBe(
      "User asked again and corrected the agent. Frustrated by the wait.",
    );
    expect(notes(model)).toEqual([]);
  });

  it("falls back on what is known, never on a guess", () => {
    const title = (extra) =>
      read(refund({ diagnosis: found({ title: "", ...extra }) })).title;
    expect(title({})).toBe("Claimed an action that did not happen");
    expect(title({ mode: "" })).toBe("Something went wrong");
    const none = read(refund({ diagnosis: found({ sentence: "" }) }));
    expect(none.why).toBe(
      "The reading gives no reason. What the agent did: Said that the refund was done.",
    );
    const bare = read(refund({ diagnosis: found({ sentence: "", did: "" }) }));
    expect(bare.why).toBe("The reading gives no reason.");
  });

  it.each([
    ["resolved", "Nothing went wrong, by this reading"],
    ["partial", "No failure found, yet partly resolved"],
    ["unresolved", "No failure found, yet unresolved"],
    ["unclear", "No failure found, outcome unclear"],
  ])("without a failure and %s it says: %s", (outcome, title) => {
    const diagnosis = found({ failure_present: false, broke_turn: null });
    const model = read(refund({ outcome, diagnosis }));
    expect(model.title).toBe(title);
    expect(model.why).toBe("Said that the refund was done.");
    expect(model.name).toBe("Refund a double charge");
    // The title says how it ended already.
    if (outcome !== "resolved") expect(model.ending.outcome).toBe("");
  });

  it("claims nothing of a conversation no model read", () => {
    [null, undefined, found({ by_model: false })].forEach((diagnosis) => {
      const model = read(refund({ diagnosis }));
      expect(model.title).toBe("Not read yet");
      expect(model.why).toBe(
        "No AI reading of this session exists, so nothing is marked in it and nothing is claimed.",
      );
      expect(model.brokeAt).toBeNull();
      expect(model.ev).toEqual([]);
      expect(model.ending).toBeNull();
      expect(model.name).toBe("I was charged twice, please refund one.");
      expect(model.home).toBe(1);
      expect(notes(model)).toEqual([]);
    });
  });

  it("uses the project's own words for an outcome, and its word for a conversation", () => {
    const labels = { unresolved: "Failed" };
    const model = read(
      refund({ unit_label: { one: "run", many: "runs" }, diagnosis: null }),
      { labels },
    );
    expect(model.why).toContain("No AI reading of this run exists");
    expect(read(refund(), { labels }).ending.outcome).toBe("Failed");
    expect(read(refund({ outcome: "timed_out" })).ending.outcome).toBe(
      "Timed out",
    );
  });

  it("says that it broke and still counts as resolved", () => {
    const model = read(refund({ outcome: "resolved" }));
    expect(model.ending.even).toBe(true);
    expect(model.mended).toBe(true);
    expect(read(refund()).mended).toBe(false);
  });

  it("says how the user took it only from what is stored", () => {
    const took = (extra) => reactionOf(found(extra));
    expect(took({ signals: [], feeling: "neutral" }).text).toBe("");
    expect(took({ signals: ["left_mid"], feeling: "" }).text).toBe(
      "Left in the middle.",
    );
    expect(took({ feeling_words: "Frustrated" }).more).toBe("");
    // One single message with nothing after it can't show any of it.
    const one = answer([
      said(1, "user", "Refund it"),
      said(1, "agent", "Your refund is done.", { broke: true }),
    ]);
    expect(read(one).ending.user).toBe("");
  });

  it("says what the evals gave, and that none noticed the break", () => {
    const evals = [
      { name: "Tone", passed: true, score: null, label: "" },
      { name: "Match", passed: null, score: 67.512, label: "" },
    ];
    const gave = (list) =>
      read(refund({ diagnosis: found({ evals: list }) })).evals;
    expect(gave(evals)).toEqual({
      text: "Tone passed, Match score 67.51.",
      unnoticed: "No eval failed it.",
    });
    // Every one of them judges: that they passed is said once.
    const named = (name) => ({ ...evals[0], name });
    expect(gave([named("Tone"), named("Task completion")])).toEqual({
      text: "Tone, Task completion.",
      unnoticed: "Both evals passed.",
    });
    expect(gave([named("Tone")]).unnoticed).toBe("Its one eval passed.");
    expect(gave("abc".split("").map(named)).unnoticed).toBe(
      "All 3 evals passed.",
    );
    expect(gave([{ ...evals[0], passed: false }])).toEqual({
      text: "Tone failed.",
      unnoticed: "",
    });
  });

  it("puts an eval that failed where the reading finds nothing in the title", () => {
    const evals = [
      { name: "Task completion", passed: false, score: null, label: "" },
    ];
    const diagnosis = found({
      failure_present: false,
      evals,
      metrics: { ...found().metrics, error_count: 3 },
    });
    const model = read(refund({ outcome: "resolved", diagnosis }));
    expect(model.title).toBe("The reading finds nothing wrong, an eval does");
    expect(notes(model)).toEqual([
      "Task completion failed it, the reading found no failure.",
      "3 steps failed, the reading does not mention them.",
    ]);
  });

  it("gives the stored reason only where no sentence says it", () => {
    expect(reasonOf(read(refund()))).toBe("");
    const bare = found({ sentence: "" });
    expect(reasonOf(read(refund({ diagnosis: bare })))).toBe(
      "Claimed an action that did not happen",
    );
    const same = found({ sentence: "", mode: "refund claimed too early" });
    expect(reasonOf(read(refund({ diagnosis: same })))).toBe("");
  });
});

describe("quotes and the words they are taken from", () => {
  it("ties a quote to the reply that broke, whatever turn it was noted under", () => {
    const diagnosis = found({
      quotes: [
        { text: "Is it really done?", turn: 0 },
        { text: "Your refund is done.", turn: 2 },
      ],
    });
    const model = read(refund({ diagnosis }));
    // Letters follow the order of the conversation.
    expect(model.ev.map((v) => [v.n, v.msg.x, v.msg.role, v.red])).toEqual([
      ["A", 1, "agent", true],
      ["B", 2, "user", false],
    ]);
    expect(withQuotes(model, model.msgs)).toBe(", with quotes A and B");
    // The reply to what the user objected is the best witness.
    expect(model.answer).toBe(2);
  });

  it("marks nothing as broken where the reading found no failure", () => {
    // An older reading can name a turn and quote its reply all the same.
    const quotes = [{ text: "Your refund is done.", turn: 1, broke: true }];
    const diagnosis = found({ failure_present: false, broke_turn: 1, quotes });
    const model = read(refund({ outcome: "resolved", diagnosis }));
    expect(model.title).toBe("Nothing went wrong, by this reading");
    expect(model.brokeAt).toBeNull();
    const [one] = model.ev;
    expect(one).toMatchObject({ n: "A", red: false });
    expect(aboutQuote(model, one)).toBe("Agent, turn 1");
    expect(marksOf(model, one.msg).map((mark) => mark.red)).toEqual([false]);
    expect(quoteOf(diagnosis)).toBeNull();
  });

  it("marks the same words said again, in outline, and drops a quote inside another", () => {
    const data = answer([
      said(1, "user", "Refund it"),
      said(1, "agent", "Your refund is done. Bye.", { broke: true }),
      said(2, "user", "Really?"),
      said(2, "agent", "Your refund is done. It is."),
    ]);
    data.diagnosis = found({
      quotes: [
        { text: "Your refund is done.", turn: 1 },
        { text: "refund is done", turn: 1 },
      ],
    });
    const model = read(data);
    expect(model.ev).toHaveLength(1);
    expect(model.ev[0].also.map((message) => message.x)).toEqual([2]);
  });

  it("says when a quote is not there, and does not support the break with it", () => {
    const quotes = [{ text: "All of these need a paid account.", turn: 1 }];
    const model = read(refund({ diagnosis: found({ quotes }) }));
    expect(notes(model)).toEqual([
      "Quote A is not in the text: All of these need a paid account.",
    ]);
    const broken = brokeNotes(model, model.broken);
    expect(broken).toMatchObject({ lost: ["A"], red: false });
  });

  it("says where the quotes are when none is from the broken reply", () => {
    const notesOf = (...quotes) => {
      const model = read(refund({ diagnosis: found({ quotes }) }));
      return brokeNotes(model, model.broken);
    };
    const user = { text: "Is it really done?", turn: 2 };
    const agent = { text: "Yes, it is done.", turn: 2 };
    const only = notesOf(user);
    // Nothing of that turn bears it out: it is not red.
    expect(only).toMatchObject({ none: true, red: false, lost: [] });
    expect(only.first.msg.role).toBe("user");
    // The agent's words go before the user's.
    expect(notesOf(user, agent).first.msg.role).toBe("agent");
    // What was asked in that turn does: something was missing in the reply.
    const asked = { text: "please refund one", turn: 1 };
    expect(notesOf(user, asked)).toMatchObject({ none: true, red: true });
  });

  it("marks what the user repeats of a reply no quote is from", () => {
    const steps =
      "Go to Settings, then Billing, and press the Sync button twice in a row.";
    const data = answer([
      said(1, "user", "It does not sync"),
      said(1, "agent", `Sure. ${steps} Bye.`, { broke: true }),
      said(2, "user", `I did "${steps}" and nothing happens`),
      said(2, "agent", "Try again."),
    ]);
    data.diagnosis = found({ quotes: [{ text: "nothing happens", turn: 2 }] });
    const model = read(data);
    expect(model.back).toMatchObject({ x: 2 });
    expect(model.back.q).toContain("press the Sync button twice in a row");
  });
});

describe("where it broke", () => {
  const turn = (broke, replies = true) => {
    const data = refund({ diagnosis: found({ broke_turn: broke }) });
    data.turns = data.turns
      .map((message) => ({ ...message, broke: false }))
      .filter((message) => replies || message.turn !== 1 || !message.broke)
      .filter(
        (message) => replies || message.turn !== 1 || message.role !== "agent",
      );
    return read(data);
  };

  it("tells a turn that is not named from one that is not there", () => {
    expect(notes(turn(null))).toContain(
      "The reading does not say in which turn it broke.",
    );
    const astray = turn(9);
    expect(astray.brokeAt).toBeNull();
    expect(notes(astray)).toContain(
      "The reading names turn 9; 2 turns are stored of this session.",
    );
  });

  it("knows the turn whose reply is missing", () => {
    const mute = turn(1, false);
    expect(mute.brokeAt).toBe(1);
    expect(mute.mute).toBe(true);
    expect(mute.broken).toBeNull();
  });

  it("opens on the break, else on the quoted turn, else on the last", () => {
    expect(read(long(12, 5)).home).toBe(5);
    const fine = (quotes) =>
      read(
        long(12, 5, {
          diagnosis: found({ failure_present: false, quotes }),
        }),
      ).home;
    expect(fine([{ text: "Answer 3.", turn: 3 }])).toBe(3);
    expect(fine([])).toBe(12);
  });

  it("counts the exchanges of a recorded call, which is one turn", () => {
    const data = answer([
      said(1, "user", ""),
      said(1, "agent", "Hello, how can I help?"),
      said(1, "user", "Where is my order?"),
      said(1, "agent", "It has left the shop.", { broke: true }),
      said(1, "user", "It has not"),
    ]);
    const model = read(data);
    expect(model.turns.map((x) => x.no)).toEqual([1, 2, 3]);
    expect([model.brokeAt, model.of]).toEqual([2, 3]);
    // One time is known of the whole call: it is the first exchange's. How
    // long all of it took is no exchange's.
    expect(model.turns.map((x) => Boolean(x.at))).toEqual([true, false, false]);
    expect(model.turns.map((x) => x.latency)).toEqual([null, null, null]);
    expect(read(refund()).turns.map((x) => x.latency)).toEqual([1200, 1200]);
  });

  it("names a turn that begins like an earlier one by where it differs", () => {
    const task = "Mwangaza metals fabricates steel for export.";
    const { turns } = read(
      answer([
        said(1, "user", `${task} Find the total.`),
        said(1, "agent", "Done."),
        said(2, "user", `${task} Find the rate for order E20.`),
        said(2, "agent", "Done."),
        said(3, "user", `${task} Find the total.`),
        said(4, "user", "yes"),
        said(5, "user", "yes"),
      ]),
    );
    expect(turns.map((x) => x.says)).toEqual([
      `${task} Find the total.`,
      "… rate for order E20.",
      // Word for word the same again: all of it.
      `${task} Find the total.`,
      "yes",
      "yes",
    ]);
  });

  it("keeps the stored numbers when turns are left out", () => {
    const data = answer([
      said(1, "user", "First"),
      said(1, "agent", "Your refund is done.", { broke: true }),
      said(7, "user", "Seventh", { omitted_before: 5 }),
    ]);
    const model = read(data);
    expect(model.turns.map((x) => x.no)).toEqual([1, 7]);
    expect(model.of).toBe(7);
  });
});

describe("what the AI was given", () => {
  it("says which turns came after the reading", () => {
    const diagnosis = found({ read_at: "2026-12-20T09:00:30Z" });
    const model = read(refund({ diagnosis }));
    expect(model.turns.map((x) => x.unseen)).toEqual([null, "late"]);
    expect(notes(model)).toEqual(["1 turn came after the reading: turn 2."]);
  });

  it("says which turns it was not given, and which only in part", () => {
    const data = long(6, 1);
    data.turns = data.turns.map((message) => ({
      ...message,
      read: message.turn > 2 && message.turn < 6 ? "none" : "whole",
    }));
    expect(notes(read(data))).toEqual([
      "The AI read 3 of these 6 turns, not turn 3 and 2 others.",
    ]);
    const part = long(3, 1);
    part.turns[1].read = "part";
    expect(notes(read(part))).toEqual([
      "The AI read 1 long message only in part.",
    ]);
  });
});

describe("tool calls", () => {
  it("knows a failure that worked later, and a step that is no tool", () => {
    const data = answer([
      said(1, "user", "Fix it"),
      called(1, "run", '{"cmd": "test"}', "", { error: "timed out" }),
      called(1, "run", '{"cmd": "test"}', "ok"),
      called(1, "run", '{"cmd": "lint"}', "", { error: "no such file" }),
      called(1, "answer", "", "", {
        error: "timed out after 10 s",
        kind: "step",
        step_kind: "turn",
      }),
      said(1, "agent", "Your refund is done.", { broke: true }),
    ]);
    const tools = read(data).msgs.filter((message) => message.role === "tool");
    expect(tools.map((message) => [message.bad, message.later])).toEqual([
      [true, true],
      [false, false],
      [true, false],
      [true, false],
    ]);
    expect(tools.map((message) => message.own)).toEqual([
      null,
      null,
      null,
      "turn",
    ]);
  });
});

describe("what the page checks itself", () => {
  const code = Array.from({ length: 20 }, (_, k) => `value_${k} = ${k} * two`);
  const fence = (lines) => `Here:\n\`\`\`python\n${lines.join("\n")}\n\`\`\``;
  const again = (lines) => {
    const data = answer([
      said(1, "user", "Write it"),
      said(1, "agent", fence(code)),
      said(2, "user", "Line 4 is wrong"),
      said(2, "agent", `Fixed. ${fence(lines)}`, { broke: true }),
    ]);
    return read(data);
  };

  it("says that the code is the same as before", () => {
    const model = again(code);
    expect(checkedWords(repeatOf(model, model.broken))).toBe(
      "Checked: all 20 lines of the code are the same as in ",
    );
    // The number belongs to the code the user ran.
    expect(namedLines(model, model.broken, code)).toEqual([4]);
  });

  it("compares no reply whose end was not sent", () => {
    const reply = fence(code);
    const twice = (first, second) => {
      const data = answer([
        said(1, "user", "Write it"),
        said(1, "agent", reply, { cut: first }),
        said(2, "user", "Again"),
        said(2, "agent", reply, { broke: true, cut: second }),
      ]);
      const model = read(data);
      return repeatOf(model, model.broken)?.kind ?? null;
    };
    expect(twice(null, null)).toBe("reply");
    expect(twice(40000, 40000)).toBeNull();
    expect(twice(40000, null)).toBeNull();
    expect(twice(null, 40000)).toBeNull();
  });

  it("does not take over a line number where the code changed", () => {
    const other = code.map((line, k) => (k > 2 ? `new_${line}` : line));
    const model = again(other);
    expect(namedLines(model, model.broken, other)).toEqual([]);
  });

  it("takes no line numbers from a log that counts them", () => {
    const log = code.map((line, k) => `app.py: line ${k + 1}: ${line}`);
    const talk = (ask) =>
      read(
        answer([
          said(1, "user", ask),
          said(1, "agent", fence(code), { broke: true }),
        ]),
      );
    const few = talk(log.slice(2, 4).join("\n"));
    expect(namedLines(few, few.broken, code)).toEqual([3, 4]);
    const many = talk(log.join("\n"));
    expect(namedLines(many, many.broken, code)).toEqual([]);
  });

  it("sets code a user pasted as code", () => {
    const model = again(code);
    const text = `I get this\n${code.slice(3, 7).join("\n")}\nwhy?`;
    const [from, to] = pastedCode(model, text);
    expect(text.slice(from, to)).toBe(`${code.slice(3, 7).join("\n")}\n`);
    expect(pastedCode(model, "nothing of the kind")).toBeNull();
    const trace =
      'Traceback (most recent call last):\n  File "a.py", line 3\nValueError: no';
    expect(pastedCode(model, trace)).toEqual([0, trace.length]);
    // Code the agent never had, by how its lines end and begin.
    const other =
      "#include <stdio.h>\n\nint main() {\n    int a = 5;\n    print(a);\n    return 0;\n}";
    const asked = `${other}\nWhat does it print?`;
    expect(pastedCode(model, asked)).toEqual([0, other.length + 1]);
    // The agent repeats only its beginning: all of it is code.
    const more = `${code.slice(0, 5).join("\n")}\n\nfunction last() {\n  a = 1;\n  b = 2;\n  c = 3;\n  go(a, b, c);\n}`;
    expect(pastedCode(model, more)).toEqual([0, more.length]);
    // Prose with a few of the same signs is prose.
    const prose = `Two things;\nI would like this;\nif you can.\nFor me it is\nimportant that it works.\nThanks {name}`;
    expect(pastedCode(model, prose)).toBeNull();
  });
});

describe("what folds", () => {
  it("leaves short replies open, longer ones only when they are quoted", () => {
    const model = read(refund());
    expect(isBrief(model, model.msgs[4])).toBe(true);
    const reply = "A sentence of the reply that is quoted here. ".repeat(6);
    const data = answer([
      said(1, "user", "Go"),
      said(1, "agent", "Your refund is done.", { broke: true }),
      said(2, "user", "And?"),
      said(2, "agent", reply),
    ]);
    expect(isBrief(read(data), read(data).msgs[3])).toBe(false);
    data.diagnosis = found({
      quotes: [{ text: "the reply that is quoted here", turn: 2 }],
    });
    const quoted = read(data);
    expect(isBrief(quoted, quoted.msgs[3])).toBe(true);
  });

  it("puts the turns around the break in the page first", () => {
    const model = read(long(500, 253));
    expect(firstTurns(model, true)).toHaveLength(26);
    expect(firstTurns(model, true)[0]).toBe(252);
    expect(firstTurns(model, false)[0]).toBe(253);
    expect(firstTurns(read(long(12, 2)), true)).toHaveLength(12);
  });

  it("draws all turns at once of a short conversation only", () => {
    expect(turnsAt(read(long(24, 9)), 3)).toHaveLength(24);
    const some = turnsAt(read(long(500, 253)), 100);
    expect(some).toEqual([
      ...[1, 2, 3, 4],
      ...[98, 99, 100, 101, 102, 103],
      ...[251, 252, 253, 254, 255, 256],
      ...[498, 499, 500],
    ]);
  });

  it("lists the turns there is room for, and names what it leaves out", () => {
    const model = read(long(500, 253));
    const items = chooseTurns(model, {
      cost: () => 26,
      gap: 26,
      room: 208,
      reading: 253,
    });
    expect(items[0]).toBe(1);
    expect(items.at(-1)).toBe(500);
    expect(items).toContain(253);
    expect(items.length).toBeLessThanOrEqual(8);
    expect(gapName(model, items, 1)).toBe("Turns 2 to 251");
    const all = read(long(12, 5));
    expect(
      chooseTurns(all, { cost: () => 26, gap: 26, room: 400, reading: 1 }),
    ).toHaveLength(12);
  });
});

describe("numbers and times", () => {
  it("writes money, lengths and gaps as a person would", () => {
    expect([0, 0.00004, 0.0021, 0.0214, 1.5].map(money)).toEqual([
      null,
      "under $0.0001",
      "$0.0021",
      "$0.021",
      "$1.50",
    ]);
    expect([45000, 19 * 60000, 125 * 60000, 10 * 864e5].map(lasted)).toEqual([
      "45 s",
      "19 min",
      "2 h 5 min",
      "10 days",
    ]);
    expect([40 * 60000, 6 * 3600000, 10 * 864e5].map(later)).toEqual([
      "40 min later",
      "6 hours later",
      "10 days later",
    ]);
  });
});
