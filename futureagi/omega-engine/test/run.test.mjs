// What the engine asks for in a run: every frame, in order, against a written expectation.
import assert from "node:assert/strict";
import { before, test } from "node:test";
import { OmegaRuntime } from "@future-agi/omega-core";
import { runRequest } from "../src/run.mjs";
import { greeted, startEngine } from "./support/engine.mjs";
import {
  empty,
  frames,
  holds,
  Host,
  invalid,
  play,
  refutes,
  Run,
  tools,
  usable,
} from "./support/host.mjs";

const look = { second_look: true };
const steps = (count) =>
  Array.from(
    { length: count },
    (_, index) => `answer ${index + 1}, step ${index + 1}`,
  ).join(", ");

const CASES = {
  "an answer at once": {
    replies: [usable],
    asked: "answer 1, done answer 1",
  },
  "three tool calls in one reply are one step": {
    replies: [tools(3), usable],
    asked: "answer 1, step 1, answer 2, done answer 2",
  },
  "a step of 40 calls": {
    replies: [tools(40), usable],
    asked: "answer 1, step 1, answer 2, done answer 2",
  },
  "a step of 200 calls, more than run at once": {
    replies: [tools(200), usable],
    asked: "answer 1, step 1, answer 2, done answer 2",
  },
  "the turn limit": {
    start: { max_turns: 3 },
    replies: [tools(), tools(), tools(), usable],
    asked:
      "answer 1, step 1, answer 2, step 2, answer 3, step 3, final 4, done turn_limit 4",
  },
  "tool calls on the final call are dropped by the host": {
    start: { max_turns: 2 },
    replies: [tools(2)],
    asked: "answer 1, step 1, answer 2, step 2, final 3, done turn_limit 3",
  },
  "one turn": {
    start: { max_turns: 1 },
    replies: [tools(), usable],
    asked: "answer 1, step 1, final 2, done turn_limit 2",
  },
  "the host ends the run after a step": {
    replies: [tools(1, { finish: true }), usable],
    asked: "answer 1, step 1, final 2, done answer 2",
  },
  "the host ends the run after the second step": {
    replies: [tools(2), tools(3, { finish: true }), usable],
    asked: "answer 1, step 1, answer 2, step 2, final 3, done answer 3",
  },
  "an invalid answer is repaired": {
    replies: [invalid, usable],
    asked: "answer 1, repair 2, done answer 2",
  },
  "an invalid answer is repaired only once": {
    replies: [invalid, invalid],
    asked: "answer 1, repair 2, done answer 2",
  },
  "an invalid final answer is repaired": {
    start: { max_turns: 1 },
    replies: [tools(), invalid, usable],
    asked: "answer 1, step 1, final 2, repair 3, done turn_limit 3",
  },
  "no repair when the host allows none": {
    start: { max_repairs: 0 },
    replies: [invalid],
    asked: "answer 1, done answer 1",
  },
  "no repair when there was nothing to check": {
    replies: [{}],
    asked: "answer 1, done answer 1",
  },
  "an empty first reply": {
    replies: [empty, usable],
    asked: "answer 1, final 2, done answer 2",
  },
  "an empty reply after tools": {
    replies: [tools(), tools(), empty, usable],
    asked:
      "answer 1, step 1, answer 2, step 2, answer 3, final 4, done answer 4",
  },
  "always empty": {
    replies: [empty],
    asked: "answer 1, final 2, done empty 2",
  },
  "60 single calls": {
    start: { max_turns: 200 },
    replies: (call) => (call <= 60 ? tools() : usable),
    asked: `${steps(60)}, answer 61, done answer 61`,
  },
  "second look: the answer holds": {
    start: look,
    replies: [usable, holds],
    asked: "answer 1, check 2, done answer 2",
  },
  "second look: refuted, then a new answer without a second check": {
    start: look,
    replies: [usable, refutes, usable],
    asked: "answer 1, check 2, answer 3, done answer 3",
  },
  "second look: refuted, then more evidence is read": {
    start: look,
    replies: [usable, refutes, tools(2), usable],
    asked: "answer 1, check 2, answer 3, step 3, answer 4, done answer 4",
  },
  "second look: refuted, then the new answer is invalid": {
    start: look,
    replies: [usable, refutes, invalid, usable],
    asked: "answer 1, check 2, answer 3, repair 4, done answer 4",
  },
  "second look: refuted, then an empty reply": {
    start: look,
    replies: [usable, refutes, empty, usable],
    asked: "answer 1, check 2, answer 3, final 4, done answer 4",
  },
  "second look: an invalid answer goes to repair and is not checked": {
    start: look,
    replies: [invalid, usable],
    asked: "answer 1, repair 2, done answer 2",
  },
  "second look: an empty run is not checked": {
    start: look,
    replies: [empty],
    asked: "answer 1, final 2, done empty 2",
  },
  "second look: a final answer is checked, and the host lets it stand": {
    start: { ...look, max_turns: 1 },
    replies: [tools(), usable, refutes],
    asked: "answer 1, step 1, final 2, check 3, done turn_limit 3",
  },
  "second look: off": {
    replies: [usable, refutes],
    asked: "answer 1, done answer 1",
  },
};

let engine;
before(async () => {
  engine = await startEngine("run");
});

for (const [name, { start, replies, asked }] of Object.entries(CASES)) {
  test(name, async () => {
    assert.deepEqual(await play(engine, start, replies), frames(asked));
  });
}

test("runs that take turns share nothing", async () => {
  // Each one is told something while another one waits that would change the other's course.
  const first = await Run.open(engine, look, [tools(200), usable, holds]);
  await first.advance(); // 200 calls wait for one step, more than Omega starts at once
  const second = await Run.open(engine, {}, [
    tools(3, { finish: true }),
    usable,
  ]);
  await second.advance();
  await first.advance();
  await first.advance(); // its check is open
  await second.advance(); // must finish
  const third = await Run.open(engine, {}, [invalid, usable]);
  await third.advance(); // must be repaired
  assert.deepEqual(
    await first.toEnd(),
    frames("answer 1, step 1, answer 2, check 3, done answer 3"),
  );
  assert.deepEqual(
    await second.toEnd(),
    frames("answer 1, step 1, final 2, done answer 2"),
  );
  assert.deepEqual(
    await third.toEnd(),
    frames("answer 1, repair 2, done answer 2"),
  );
});

test("a run that is cut off at any point leaves nothing behind", async () => {
  const points = [
    ["answer 1", {}, [usable]],
    ["answer 1, step 1", {}, [tools(200)]],
    ["answer 1, step 1, final 2", { max_turns: 1 }, [tools(), usable]],
    ["answer 1, check 2", look, [usable]],
    ["answer 1, repair 2", {}, [invalid]],
  ];
  for (const hangUp of ["destroy", "end"]) {
    const early = await greeted(engine);
    early.socket[hangUp]();
    for (const [asked, start, replies] of points) {
      const run = await Run.open(engine, start, replies);
      while (run.asked.length < frames(asked).length) await run.advance();
      assert.deepEqual(run.asked, frames(asked));
      run.peer.socket[hangUp]();
      assert.deepEqual(await run.peer.rest(), []);
    }
  }
  assert.deepEqual(
    await play(engine, {}, [usable]),
    frames("answer 1, done answer 1"),
  );
  assert.equal(engine.output, "ready\n");
});

/** One run without a socket, to see the two things the frames cannot show: what Omega is
 * given and what it takes the host's counts for. */
async function insideOmega(t, start, replies) {
  const { mock } = t.mock.method(OmegaRuntime.prototype, "run");
  const host = new Host(start, replies);
  let asked;
  const conn = {
    signal: new AbortController().signal,
    send: (frame) => (asked = frame),
    receive: async () => host.answer(asked),
  };
  await runRequest(conn, host.start);
  assert.equal(asked.type, "run.done");
  const { this: runtime, arguments: given, result } = mock.calls[0];
  t.mock.restoreAll();
  const [, request, options] = given;
  return { conn, runtime, request, options, result: await result };
}

test("Omega gets the options of the design contract, section 4", async (t) => {
  // Without them it asks for the same, but it traces, keeps a journal and looks through
  // everything it is given.
  for (const second_look of [false, true]) {
    const start = { second_look, max_turns: 9 };
    const { conn, runtime, request, options } = await insideOmega(t, start, [
      usable,
      holds,
    ]);
    // The signal ends a run whose host is gone, also when Omega is at work itself.
    assert.equal(request.signal, conn.signal);
    assert.equal(request.input, "host");
    const { onToolResult, ...rest } = options;
    assert.equal(typeof onToolResult, "function");
    assert.deepEqual(rest, {
      budgetWarning: false,
      preFinishCheck: false,
      actionFollowThrough: false,
      strictToolAllowlist: true,
      rawStringToolResults: true,
      skipAdversarialVerify: !second_look,
    });
    const expected = {
      contextCapture: "off",
      journalDisabled: true,
      maxTurns: 9,
      preFinishCheck: false,
      redactToolResultSecrets: false,
      screenUntrustedToolResults: false,
      toolConcurrency: 64,
    };
    const kept = Object.keys(expected).map((name) => [name, runtime[name]]);
    assert.deepEqual(Object.fromEntries(kept), expected);
  }
});

test("Omega sees as many tool calls as the host counts, and no two alike", async (t) => {
  const { result } = await insideOmega(t, {}, [tools(3), tools(1), usable]);
  const told = result.messages
    .slice(2)
    .map(({ toolCalls, toolCallId, content }) =>
      toolCalls
        ? toolCalls.map((call) => call.arguments.id)
        : toolCallId ?? content,
    );
  assert.deepEqual(told, [
    ["c1_0", "c1_1", "c1_2"],
    "c1_0",
    "c1_1",
    "c1_2",
    ["c2_0"],
    "c2_0",
    "answer 3",
  ]);
});
