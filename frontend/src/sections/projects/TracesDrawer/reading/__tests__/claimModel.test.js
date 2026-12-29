import { describe, expect, it } from "vitest";
import {
  endingsOf,
  evalsRow,
  isEchoed,
  judged,
  misfits,
  sessionResults,
  spotsOf,
} from "../claimModel";
import { readingOver } from "../readingModel";
import { reactionOf } from "../readingWords";
import {
  answer,
  called,
  found,
  long,
  refund,
  said,
  talkOf,
} from "./conversations";

const lay = (data, change = (words) => words) => {
  const { exchanges: all, reading } = talkOf(data);
  const exchanges = change(all);
  return { exchanges, reading, over: readingOver(exchanges, reading) };
};
const claimed = (extra, more) => {
  const { over } = lay(refund({ diagnosis: found(extra), ...more }));
  return [over.title, over.why];
};
const notes = (laid, { total = laid.exchanges.length, ...options } = {}) =>
  misfits({ ...laid, total, ...options }).map(
    ({ text, to, rest = "", quote = "" }) =>
      `${text}${to?.text ?? ""}${rest}${quote}`,
  );

describe("what the claim says", () => {
  it("says what broke, in a few words and in a sentence", () => {
    expect(claimed()).toEqual([
      "Refund claimed too early",
      "The agent said the refund was done while it was still pending.",
    ]);
  });

  it("falls back on what is known, never on a guess", () => {
    expect(claimed({ title: "" })[0]).toBe(
      "Claimed an action that did not happen",
    );
    expect(claimed({ title: "", mode: "" })[0]).toBe("Something went wrong");
    expect(claimed({ sentence: "" })[1]).toBe(
      "The reading gives no reason. What the agent did: Said that the refund was done.",
    );
    expect(claimed({ sentence: "", did: "" })[1]).toBe(
      "The reading gives no reason.",
    );
  });

  it.each([
    ["resolved", "Nothing went wrong, by this reading"],
    ["partial", "No failure found, yet partly resolved"],
    ["unresolved", "No failure found, yet unresolved"],
    ["unclear", "No failure found, outcome unclear"],
  ])("without a failure and %s it says: %s", (outcome, title) => {
    expect(
      claimed({ failure_present: false, broke_turn: null }, { outcome }),
    ).toEqual([title, "Said that the refund was done."]);
  });

  it("gives the letters by the turn they stand in", () => {
    const quotes = [
      { text: "Your refund is done.", turn: 1 },
      { text: "Is it really done?", turn: 2 },
    ];
    const { over } = lay(refund({ diagnosis: found({ quotes }) }));
    const { broke, own, others } = spotsOf(over);
    expect(broke).toBe(1);
    expect(own.map((v) => v.n)).toEqual(["A"]);
    expect(others.map(({ n, quotes: list }) => [n, list[0].n])).toEqual([
      [2, "B"],
    ]);
  });
});

describe("how it ended", () => {
  const endings = (extra, { labels, ...more } = {}) => {
    const laid = lay(refund({ diagnosis: found(extra), ...more }));
    return endingsOf({ ...laid, labels, whole: true });
  };

  it("says the outcome and how the user took it, in one row", () => {
    expect(endings()).toEqual({
      row: {
        label: "Outcome",
        outcome: "Unresolved",
        even: false,
        user: "User asked again and corrected the agent. Frustrated.",
      },
      more: expect.objectContaining({
        user: "User asked again and corrected the agent. Frustrated by the wait.",
      }),
    });
  });

  it("uses the project's own words for an outcome", () => {
    const labels = { unresolved: "Failed" };
    expect(endings({}, { labels }).row.outcome).toBe("Failed");
    expect(endings({}, { outcome: "timed_out" }).row.outcome).toBe("Timed out");
  });

  it("says that it broke and still counts as resolved", () => {
    expect(endings({}, { outcome: "resolved" }).row.even).toBe(true);
  });

  it("does not repeat the outcome the title gives", () => {
    const { row } = endings({ failure_present: false }, { outcome: "partial" });
    expect(row).toMatchObject({ label: "User", outcome: "" });
  });

  it("says how the user took it only from what is stored", () => {
    const took = (extra) => reactionOf(found(extra));
    expect(took({ signals: [], feeling: "neutral" }).text).toBe("");
    expect(took({ signals: ["left_mid"], feeling: "" }).text).toBe(
      "Left in the middle.",
    );
    expect(took({ feeling_words: "Frustrated" }).more).toBe("");
    // One single message with nothing after it can't show any of it.
    const one = lay(
      answer([
        said(1, "user", "Refund it"),
        said(1, "agent", "Your refund is done."),
      ]),
    );
    expect(endingsOf({ ...one, whole: true }).row.user).toBe("");
    expect(endingsOf({ ...one, whole: false }).row.user).not.toBe("");
  });

  it("knows what the user wanted from their own first words", () => {
    const wanted = { wanted: "I was charged twice, please refund one" };
    const { exchanges } = talkOf(refund());
    expect(isEchoed(found(wanted), exchanges)).toBe(true);
    expect(isEchoed(found(), exchanges)).toBe(false);
  });
});

describe("what does not fit", () => {
  it("is nothing where everything does", () => {
    expect(notes(lay(refund()))).toEqual([]);
  });

  it("tells a turn that is not named from one that is not stored", () => {
    const broke = (turn) =>
      notes(lay(refund({ diagnosis: found({ broke_turn: turn }) })));
    expect(broke(null)).toEqual([
      "The reading does not say in which turn it broke.",
    ]);
    expect(broke(9)).toEqual([
      "The turn in which the reading says it broke is not stored any more.",
    ]);
  });

  it("does not call the turn of a recorded call lost that nothing names", () => {
    const quotes = [{ text: "I have told you my number twice.", turn: 1 }];
    const laid = lay(
      answer(
        [
          said(1, "user", "Where is my order?"),
          said(1, "agent", "What is your number?"),
          said(1, "user", "I have told you my number twice."),
          said(1, "agent", "Thank you."),
        ],
        { diagnosis: found({ quotes }) },
      ),
    );
    expect(laid.over.broke).toBeNull();
    expect(notes(laid)).toEqual([
      "The reading does not say in which turn it broke.",
    ]);
  });

  it("never says that words are not there while turns are not loaded", () => {
    const quotes = [{ text: "All of these need a paid account.", turn: 1 }];
    const laid = lay(refund({ diagnosis: found({ quotes }) }));
    expect(notes(laid)).toEqual([
      "Quote A could not be marked in the text: All of these need a paid account.",
    ]);
    expect(notes(laid, { total: 40 })).toEqual([
      "Quote A: not found in the 2 turns loaded: All of these need a paid account.",
    ]);
    expect(misfits({ ...laid, total: 40 })[0].load).toBe(true);
  });

  it("says nothing of its quotes before the server has said where they are", () => {
    const quotes = [{ text: "Words that are nowhere", turn: 1 }];
    const { exchanges, reading } = talkOf(
      refund({ diagnosis: found({ quotes }) }),
    );
    const row = { ...reading, named: [], partial: true };
    const over = readingOver(exchanges, row);
    expect(notes({ exchanges, reading: row, over })).toEqual([]);
  });

  it("tells a value that was hidden from the AI from words that are missing", () => {
    const quotes = [{ text: "<EMAIL_ADDRESS>", turn: 1 }];
    expect(notes(lay(refund({ diagnosis: found({ quotes }) })))[0]).toMatch(
      /only a value that was hidden from the AI/,
    );
  });

  it("names the turns that came after the reading", () => {
    const read = (at) => found({ read_at: at });
    expect(
      notes(lay(refund({ diagnosis: read("2026-12-20T09:00:30Z") }))),
    ).toEqual(["1 turn came after the reading: turn 2."]);
    const data = long(6, 1);
    data.diagnosis.read_at = "2026-12-20T09:01:30Z";
    expect(notes(lay(data))).toEqual([
      "4 turns came after the reading: turns 3 to 6.",
    ]);
  });

  it("says that the run failed where the claim does not", () => {
    const failed = (failure) => (words) => [
      { ...words[0], failure },
      ...words.slice(1),
    ];
    expect(notes(lay(refund(), failed("timed out after 10 s")))).toEqual([
      "The run failed: timed out after 10 s. The reading does not mention it.",
    ]);
    // Only that it failed is known of a session's trace.
    expect(notes(lay(refund(), failed("")))).toEqual([
      "The run failed. The reading does not mention it.",
    ]);
    const sentence = "The agent timed out before it could refund";
    const data = refund({ diagnosis: found({ sentence }) });
    expect(notes(lay(data, failed("timed out after 10 s")))).toEqual([]);
  });

  it("says what of a run or a call the AI was not given", () => {
    const given = (...reads) => {
      const data = refund();
      data.turns.forEach((one, k) => {
        one.read = reads[k] ?? "whole";
      });
      return notes(lay(data));
    };
    expect(given()).toEqual([]);
    expect(given("whole", "none", "none")).toEqual([
      "The AI read 3 of these 5 messages.",
    ]);
    expect(given("whole", "part")).toEqual([
      "The AI read 1 long message only in part.",
    ]);
  });

  it("puts an eval that failed where the reading finds nothing in the title", () => {
    const evals = [{ name: "Task completion", passed: false }];
    const metrics = { ...found().metrics, error_count: 3 };
    const data = refund({
      outcome: "resolved",
      diagnosis: found({ failure_present: false, evals, metrics }),
    });
    const laid = lay(data);
    expect(laid.over.title).toBe(
      "The reading finds nothing wrong, an eval does",
    );
    expect(notes(laid)).toEqual([
      "Task completion failed in at least one turn, the reading found no failure.",
      "Something failed in 3 turns, the reading found no failure.",
    ]);
    expect(notes(laid, { one: "run" })[0]).toBe(
      "Task completion failed it, the reading found no failure.",
    );
  });

  it("says what failed in the measure that is stored, and only what was compared", () => {
    const failing = (did, { unlisted = false } = {}) => {
      const metrics = { ...found().metrics, error_count: 1 };
      const laid = lay(
        answer(
          [
            said(1, "user", "Fix it"),
            called(1, "search", "{}", "", { error: "timed out" }),
            called(1, "search", "{}", "", { error: "timed out" }),
            said(1, "agent", "Which file do you mean?", {
              steps_unlisted: unlisted,
            }),
          ],
          {
            outcome: "resolved",
            diagnosis: found({ failure_present: false, did, metrics }),
          },
        ),
      );
      return ["run", "session"].map((one) => notes(laid, { one })[0]);
    };
    expect(failing("Asked which file is meant")).toEqual([
      "2 steps failed, the reading found no failure.",
      "Something failed in 1 turn, the reading found no failure.",
    ]);
    expect(failing("The search failed twice, so it asked the user")).toEqual([
      "2 steps failed.",
      "Something failed in 1 turn.",
    ]);
    // Not all of its calls are listed.
    expect(failing("Asked which file is meant", { unlisted: true })[0]).toBe(
      "Something failed in this run, the reading found no failure.",
    );
  });
});

describe("what evals say", () => {
  const item = (extra) => ({
    eval_name: "Tone",
    status: "completed",
    detail: {},
    ...extra,
  });

  it("reads a result as the Evals tab colours it", () => {
    expect(
      ["Passed", "pass", "FAILED", "85%", "70%", "50%", "12.5%", "blue"].map(
        judged,
      ),
    ).toEqual([true, true, false, true, true, null, false, null]);
  });

  it("reads the results of the whole session, and why one has none", () => {
    const pages = [
      {
        items: [
          item({ score: 0.9 }),
          item({ detail: { output_bool: false } }),
          // As the store has it.
          item({ detail: { output_bool: 0 } }),
          item({ detail: { output_bool: 1 } }),
          item({ result: '{"score": 0.5}' }),
          item({ status: "error" }),
          item({ status: "running" }),
        ],
      },
      null,
    ];
    expect(
      sessionResults(pages).map(({ passed, state }) => [passed, state]),
    ).toEqual([
      [true, null],
      [false, null],
      [false, null],
      [true, null],
      [null, null],
      [null, "errored"],
      [null, "running"],
    ]);
    expect(sessionResults(undefined)).toEqual([]);
  });

  it("counts a choice without a reason, and one with a score that judges nothing", () => {
    const choice = (output_str, extra) =>
      item({ detail: { output_str }, ...extra });
    const session = sessionResults([
      {
        items: [
          choice("Unhelpful", { result: "Unhelpful" }),
          choice('{"score": 0.5, "choice": "Partly"}', { reason: "Half." }),
          choice("Unhelpful", { status: "running" }),
        ],
      },
    ]);
    expect(session.map(({ passed, state }) => [passed, state])).toEqual([
      [null, null],
      [null, null],
      [null, "running"],
    ]);
    expect(evalsRow({ ...lay(refund()), session })).toEqual({
      missed: false,
      text: "Tone Unhelpful. Tone score 0.5. 1 still running.",
    });
  });

  it("names what an eval of the whole session answered, and calls it neither good nor bad", () => {
    const whole = (...items) =>
      evalsRow({ ...lay(refund()), session: sessionResults([{ items }]) });
    // As the server sends a choice without a score.
    const no = item({
      eval_name: "Did the assistant resolve the customer's issue?",
      status: "success",
      result: "No",
      score: null,
      reason: "It never did.",
    });
    expect(whole(no)).toEqual({
      missed: false,
      text: "Did the assistant resolve the customer's issue? No.",
    });
    expect(whole({ ...no, reason: "" }).text).toBe(whole(no).text);
    const partly = '{"score": 0.5, "choice": "Partly"}';
    expect(
      whole(
        item({ result: '{"score": 0.5}' }),
        item({ eval_name: "Solved", result: partly.replaceAll('"', "'") }),
        item({ status: "error", eval_status: "errored", reason: "Timed out" }),
        item({ status: "skipped", eval_status: "skipped", reason: "Limit" }),
        item({ status: "success", result: "", reason: "It says why" }),
      ).text,
    ).toBe(
      "Tone score 0.5. Solved score 0.5. 1 of the whole session gave a reason but no score. 1 ended in an error. 1 was skipped.",
    );
    const answers = ["a", "b", "c", "d", "e"].map((result) => item({ result }));
    expect(whole(...answers).text).toBe(
      "Tone a. Tone b. Tone c. 2 more answers are in the Evals tab.",
    );
    expect(whole(answers[0], answers[0], answers[1]).text).toBe(
      "Tone a (2 times). Tone b.",
    );
  });

  it("says also of those that have not finished, as the tab counts them", () => {
    const whole = (over, ...items) =>
      evalsRow({ ...lay(refund(over)), session: sessionResults([{ items }]) });
    const passes = item({ status: "success", result: "Passed", score: 1 });
    const waits = item({ status: "pending", eval_status: "pending" });
    const runs = item({ status: "running", eval_status: "running" });
    expect(whole({}, passes, passes, passes, waits)).toEqual({
      // The last one may still find it.
      missed: false,
      text: "3 evals of the whole session passed. 1 queued.",
    });
    expect(whole({}, passes, passes, passes).missed).toBe(true);
    expect(whole({}, runs, waits)).toEqual({
      missed: false,
      text: "1 still running. 1 queued.",
    });
    // Those stored with the reading stand for the others until then.
    const evals = [{ name: "Task", passed: true, score: null, label: "" }];
    expect(whole({ diagnosis: found({ evals }) }, waits).text).toBe(
      "Task passed where it ran. 1 queued.",
    );
  });

  it("counts every result that failed, not only its name", () => {
    // As the server sends it, with the store's 0 for false.
    const fails = item({
      status: "success",
      result: "Failed",
      score: 0,
      detail: { output_bool: 0 },
    });
    const session = sessionResults([
      { items: [fails, fails, { ...fails, eval_name: "Task" }] },
    ]);
    expect(evalsRow({ ...lay(refund()), session }).text).toBe(
      "Tone (2 times) and Task failed.",
    );
  });

  const withEvals = (...lists) =>
    lay(refund(), (words) =>
      words.map((one, k) => ({
        ...one,
        evals: (lists[k] ?? []).map(([name, result]) => ({ name, result })),
      })),
    );
  const row = (laid, session = []) => evalsRow({ ...laid, session });

  it("says that none noticed the break only where one looked at it", () => {
    expect(row(withEvals([["Tone", "Passed"]]))).toEqual({
      missed: true,
      text: "1 passed, in turn 1.",
    });
    // Another turn is not where it broke.
    expect(row(withEvals([], [["Tone", "Passed"]])).missed).toBe(false);
    const whole = [{ name: "Task", passed: true, reason: true }];
    expect(row(withEvals(), whole)).toEqual({
      missed: true,
      text: "1 eval of the whole session passed.",
    });
    // Those that were not read may have failed it.
    expect(
      evalsRow({ ...withEvals(), session: whole, isAll: false }).missed,
    ).toBe(false);
  });

  it("names those that failed and counts the others", () => {
    const laid = withEvals(
      [
        ["Tone", "Failed"],
        ["Match", "90%"],
      ],
      [
        ["Tone", "Passed"],
        ["Style", "50%"],
      ],
    );
    expect(row(laid, [{ name: "Task", passed: null, reason: true }])).toEqual({
      missed: false,
      text: "Tone failed. 2 passed, in 2 turns. 1 gave no clear result. 1 of the whole session gave a reason but no score.",
    });
  });

  it("gives the answer to a question somebody asked, and judges it only where the bad one is named", () => {
    const REFUND = "Did the agent say it was done while the tool said pending?";
    const answer = (choice, asked, name = REFUND) =>
      item({
        eval_name: name,
        reason: "The tool said pending.",
        asked,
        detail: {
          output_str: JSON.stringify({
            score: choice === "No" ? 0 : 1,
            choice,
          }),
        },
      });
    const say = (...items) => row(withEvals(), sessionResults([{ items }]));
    const neutral = { question: REFUND, problem_answer: null };
    expect(say(answer("Yes", neutral))).toEqual({
      missed: false,
      text: `${REFUND} Yes.`,
    });
    expect(say(answer("Refund", neutral, "Reason")).text).toBe(
      "Reason: Refund.",
    );
    // One stored as a plain list, which the server joins, has no score.
    const listed = item({ asked: neutral, result: "Yes", reason: "Said so." });
    expect(say({ ...listed, eval_name: "Done?" }).text).toBe("Done? Yes.");
    expect(
      say(
        answer("No", neutral, "A?"),
        answer("Yes", neutral, "B?"),
        answer("Yes", neutral, "C?"),
        answer("No", neutral, "D?"),
      ).text,
    ).toBe("A? No. B? Yes. C? Yes. 1 more answer is in the Evals tab.");
    // A topic's eval names it.
    const named = { question: REFUND, problem_answer: "No" };
    expect(say(answer("No", named, "Refund: handled right")).text).toBe(
      "Refund: handled right failed.",
    );
    // Any other eval's score judges as before.
    expect(say(answer("Yes")).text).toBe("1 eval of the whole session passed.");
  });

  const stored = (evals, { one, ...more } = {}) =>
    evalsRow({
      ...lay(refund({ diagnosis: found({ evals }), ...more })),
      session: [],
      one,
    });
  const passed = { name: "Task", passed: true, score: null, label: "" };
  const measured = { name: "Tone", passed: null, score: 0.9213, label: "" };
  const named = { name: "Mood", passed: null, score: null, label: "calm" };

  it("takes those stored with the reading until the others are there", () => {
    expect(row(lay(refund()))).toBeNull();
    // They are of its traces, and which ones is not known.
    expect(stored([passed])).toEqual({
      missed: false,
      text: "Task passed where it ran.",
    });
    expect(stored([passed, { ...passed, name: "Style" }]).text).toBe(
      "Task and Style passed where they ran.",
    );
    expect(stored([{ ...passed, passed: false }]).text).toBe(
      "Task failed in at least one turn.",
    );
    expect(stored([measured, named]).text).toBe(
      "Tone score 0.92 on average. Mood calm most often.",
    );
  });

  it("names only what failed while those of the whole session are not read", () => {
    const unread = (laid) => evalsRow({ ...laid, session: [], isUnread: true });
    const text = "Tone failed.";
    expect(unread(withEvals([["Tone", "Failed"]]))).toEqual({
      missed: false,
      text,
    });
    expect(unread(withEvals([["Tone", "Passed"]]))).toBeNull();
    const kept = (evals) => lay(refund({ diagnosis: found({ evals }) }));
    expect(unread(kept([passed]))).toBeNull();
    expect(unread(kept([{ ...passed, passed: false }])).text).toBe(
      "Task failed in at least one turn.",
    );
  });

  it("knows of a run or a call that its stored results are of all of it", () => {
    expect(stored([passed], { one: "run" })).toEqual({
      missed: true,
      text: "1 eval of the whole run passed.",
    });
    // What gave only a score judges nothing.
    expect(stored([passed, measured], { one: "call" })).toEqual({
      missed: false,
      text: "1 eval of the whole call passed. Tone score 0.92.",
    });
    const nothing = { ...measured, score: null };
    expect(stored([nothing], { one: "run" }).text).toBe("Tone gave no result.");
  });

  it("says nothing of a break that a person found to be none", () => {
    const by = (word) => ({
      verdicts: [
        {
          verdict: "wrong",
          nothing_broke: false,
          turn: null,
          by: null,
          mine: true,
          at: "2026-12-26T14:02:00Z",
          ...word,
        },
      ],
    });
    const missed = (word) =>
      stored([passed], { one: "run", ...by(word) }).missed;
    expect(missed({ verdict: "right" })).toBe(true);
    expect(missed({ nothing_broke: true })).toBe(false);
    expect(missed({})).toBe(false);
    expect(missed({ turn: 2 })).toBe(true);
    const even = (word) =>
      endingsOf({
        ...lay(refund({ outcome: "resolved", ...by(word) })),
        whole: true,
      }).row.even;
    expect(even({ verdict: "right" })).toBe(true);
    expect(even({ nothing_broke: true })).toBe(false);
  });
});
