// The host's half of a run, as Django plays it: it owns the state, the engine only asks.
import assert from "node:assert/strict";
import { greeted } from "./engine.mjs";

export const START = {
  type: "run.start",
  protocol: 1,
  run_id: "a run",
  max_turns: 15,
  max_repairs: 1,
  second_look: false,
};

// Replies of a model, and what the host finds in them.
export const tools = (count = 1, more) => ({ tool_calls: count, ...more });
export const usable = { valid: true };
export const invalid = { valid: false };
export const empty = { empty: true };
export const holds = { refuted: false };
export const refutes = { refuted: true };

/** `reply(call, purpose)` is what the model says. A list gives one reply per call, and the
 * last one for every call after it. */
export class Host {
  constructor(start, reply) {
    this.start = { ...START, ...start };
    this.reply = Array.isArray(reply)
      ? (call) => reply[call - 1] ?? reply.at(-1)
      : reply;
    this.turns = 0;
    this.finish = false;
    this.done = false; // the final call has been made
  }

  /** Answers `model.call`. The rules are those of the design contract, section 8. */
  model(call, purpose) {
    const reply = this.reply(call, purpose);
    const frame = {
      type: "model.result",
      call,
      tool_calls: 0,
      empty: reply.empty === true,
    };
    if (purpose === "check") {
      // It cannot be refuted when no further answer could follow.
      const turnsLeft =
        !this.done && !this.finish && this.turns < this.start.max_turns;
      return { ...frame, refuted: reply.refuted === true && turnsLeft };
    }
    if (purpose === "answer") {
      this.turns += 1;
      this.stepFinishes = reply.finish === true;
      if (reply.tool_calls)
        return { ...frame, tool_calls: reply.tool_calls, empty: false };
    }
    if (purpose === "final") this.done = true;
    if (!frame.empty && reply.valid !== undefined) frame.valid = reply.valid;
    return frame;
  }

  /** Answers `step.call`. */
  step(call) {
    this.finish ||= this.stepFinishes;
    return { type: "step.result", call, finish: this.finish };
  }

  answer(frame) {
    if (frame.type === "model.call")
      return this.model(frame.call, frame.purpose);
    if (frame.type === "step.call") return this.step(frame.call);
    return undefined;
  }
}

/** "answer 1, step 1, final 2, done answer 2" as the frames of the engine. */
export function frames(text) {
  return text.split(", ").map((words) => {
    const [word, ...rest] = words.split(" ");
    if (word === "done")
      return { type: "run.done", stop: rest[0], model_calls: Number(rest[1]) };
    if (word === "step") return { type: "step.call", call: Number(rest[0]) };
    return { type: "model.call", call: Number(rest[0]), purpose: word };
  });
}

/** One run in progress. `asked` holds every frame of the engine after its hello, and the last
 * one is still without an answer, so a test decides which run goes on when. */
export class Run {
  static async open(engine, start, reply) {
    const run = new Run();
    run.peer = await greeted(engine);
    run.host = new Host(start, reply);
    run.asked = [await run.peer.ask(run.host.start)];
    return run;
  }

  /** Answer the engine and wait for what it asks next; false when it asks no more. */
  async advance() {
    const answer = this.host.answer(this.asked.at(-1));
    if (answer) this.asked.push(await this.peer.ask(answer));
    return answer !== undefined;
  }

  /** Go on until the engine has said how it ended; returns all its frames. */
  async toEnd() {
    while (await this.advance());
    assert.deepEqual(await this.peer.rest(), [], "a frame after the end");
    return this.asked;
  }
}

export const play = async (engine, start, reply) =>
  (await Run.open(engine, start, reply)).toEnd();
