// Random runs against the loop the host would use without this engine. When a new version of
// Omega asks for anything else, it is a different judge, and this must fail.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { before, test } from "node:test";
import { startEngine } from "./support/engine.mjs";
import { frames, Host, play } from "./support/host.mjs";

let engine;
before(async () => {
  engine = await startEngine("run");
});

/** Replies that depend on the seed, the call and the purpose, not on who asks. */
function script(seed) {
  const chance = (what) =>
    createHash("sha256").update(`${seed} ${what}`).digest().readUInt32BE() /
    2 ** 32;
  const pick = (what, list) => list[Math.floor(chance(what) * list.length)];
  const share = {
    tools: chance("tools"),
    empty: pick("empty", [0, 0.1, 0.4]),
    invalid: pick("invalid", [0, 0.3, 1]),
    finish: pick("finish", [0, 0.2]),
  };
  return {
    max_turns: pick("turns", [1, 2, 3, 5, 15]),
    max_repairs: pick("repairs", [0, 1, 1]),
    reply(call, purpose) {
      const happens = (what) =>
        chance(`${call} ${purpose} ${what}`) < (share[what] ?? 0.5);
      return {
        tool_calls: happens("tools")
          ? 1 + Math.floor(chance(`${call} many`) * 6)
          : 0,
        finish: happens("finish"),
        empty: happens("empty"),
        valid:
          happens("nothing to check") && call % 5 === 0
            ? undefined
            : !happens("invalid"),
        refuted: happens("refuted"),
      };
    },
  };
}

/** `ee/agent_runtime/python_driver.py`, with the second look of the design contract. */
function pythonLoop(start, reply) {
  const host = new Host(start, reply);
  const asked = [];
  let calls = 0;
  const model = (purpose) => {
    calls += 1;
    asked.push(`${purpose} ${calls}`);
    return host.model(calls, purpose);
  };
  let checked = false;
  let atTurnLimit = false;
  for (let last; ; ) {
    const turnsUsed = host.turns >= host.start.max_turns;
    const isFinal = host.finish || turnsUsed || last?.empty === true;
    atTurnLimit = turnsUsed && !host.finish && !last?.empty;
    last = model(isFinal ? "final" : "answer");
    if (last.tool_calls) {
      asked.push(`step ${calls}`);
      host.step(calls);
      continue;
    }
    if (last.empty && !isFinal) continue;
    if (last.empty) return [...asked, `done empty ${calls}`].join(", ");
    if (host.start.second_look && !checked && last.valid !== false) {
      checked = true;
      if (model("check").refuted) {
        last = undefined;
        continue;
      }
    }
    if (last.valid === false && host.start.max_repairs) model("repair");
    return [
      ...asked,
      `done ${atTurnLimit ? "turn_limit" : "answer"} ${calls}`,
    ].join(", ");
  }
}

for (const [name, count, second_look] of [
  ["2,000 random runs ask for what the Python loop asks for", 2000, false],
  ["1,500 random runs with the second look add one check at most", 1500, true],
]) {
  test(name, async () => {
    const seen = new Set();
    let next = 0;
    // 20 at once, so that what one run keeps would show in another.
    const worker = async () => {
      while (next < count) {
        const seed = (next += 1);
        const { reply, ...limits } = script(seed);
        const start = { ...limits, second_look };
        const expected = pythonLoop(start, reply);
        assert.deepEqual(
          await play(engine, start, reply),
          frames(expected),
          `seed ${seed}`,
        );
        for (const word of expected.match(/[a-z_]+/g)) seen.add(word);
        assert.ok(expected.split("check").length <= 2, `seed ${seed}`);
      }
    };
    await Promise.all(Array.from({ length: 20 }, worker));
    // The scripts must reach everything, or equal lists would prove little.
    const words = [
      "answer",
      "step",
      "final",
      "repair",
      "done",
      "empty",
      "turn_limit",
    ];
    assert.deepEqual(
      [...seen].sort(),
      [...words, ...(second_look ? ["check"] : [])].sort(),
    );
    assert.equal(engine.output, "ready\n");
  });
}
