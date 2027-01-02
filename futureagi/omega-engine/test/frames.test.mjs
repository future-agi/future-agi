// The wire: sizes at the exact edge, broken frames, wrong openings and wrong answers.
import assert from "node:assert/strict";
import { before, test } from "node:test";
import { setTimeout as pause } from "node:timers/promises";
import { encode, greeted, startEngine } from "./support/engine.mjs";
import { frames, play, START, tools, usable } from "./support/host.mjs";

const RANK = {
  type: "memory.rank",
  protocol: 1,
  query: "parcel",
  limit: 5,
  records: [],
};
const record = (id, text = "a parcel") => ({
  id,
  text,
  updated_at: "2026-01-01T00:00:00+00:00",
});
const [FIRST_CALL] = frames("answer 1");
const refusal = (code) => ({ type: "run.error", code });
const without = (frame, key) => {
  const { [key]: _, ...rest } = frame;
  return rest;
};

let run;
let memory;
before(async () => {
  [run, memory] = await Promise.all([
    startEngine("run"),
    startEngine("memory"),
  ]);
});

/** Send bytes as they are; returns every frame until the engine closes. */
async function closes(engine, ...writes) {
  const peer = await greeted(engine);
  for (const bytes of writes) peer.socket.write(bytes);
  return peer.rest();
}

/** `frame` with `key` filled up until its JSON has exactly `bytes` bytes. */
function filled(frame, key, bytes) {
  const size = Buffer.byteLength(JSON.stringify({ ...frame, [key]: "" }));
  return { ...frame, [key]: "x".repeat(bytes - size) };
}

test("run child: 65,536 bytes are a frame, one more closes the connection", async () => {
  const peer = await greeted(run);
  assert.deepEqual(await peer.ask(filled(START, "run_id", 65_536)), FIRST_CALL);
  peer.close();
  assert.deepEqual(
    await closes(run, encode(filled(START, "run_id", 65_537))),
    [],
  );
});

test("memory child: 1,048,576 bytes are read, one more closes the connection", async () => {
  // The larger limit of the two is for the frame. A ranking may have half of it.
  const size = (bytes) => encode(filled(RANK, "note", bytes));
  assert.deepEqual(await closes(memory, size(1_048_576)), [
    refusal("bad_frame"),
  ]);
  assert.deepEqual(await closes(memory, size(1_048_577)), []);
});

test("a length alone closes the connection when it is too large", async () => {
  assert.deepEqual(
    await closes(run, Buffer.from([0xff, 0xff, 0xff, 0xff])),
    [],
  );
  assert.deepEqual(
    await closes(memory, Buffer.from([0x00, 0x10, 0x00, 0x01])),
    [],
  );
});

test("a broken frame closes the connection without an answer", async () => {
  const broken = {
    "no JSON": Buffer.from('{"type": "run.start", '),
    "no UTF-8": Buffer.from([
      0x7b, 0x22, 0x61, 0x22, 0x3a, 0x22, 0xff, 0x22, 0x7d,
    ]),
    "a list": Buffer.from("[1]"),
    null: Buffer.from("null"),
    "a number": Buffer.from("7"),
    nothing: Buffer.alloc(0),
  };
  for (const [name, body] of Object.entries(broken)) {
    assert.deepEqual(await closes(run, encode(body)), [], name);
    assert.deepEqual(await closes(memory, encode(body)), [], name);
  }
});

test("a broken frame in the middle of a run closes the connection too", async () => {
  const peer = await greeted(run);
  assert.deepEqual(await peer.ask(START), FIRST_CALL);
  peer.send(Buffer.from("no JSON"));
  assert.deepEqual(await peer.rest(), []);
});

test("another protocol or the opening frame of the other role is refused", async () => {
  const no = [refusal("unsupported_protocol")];
  for (const [engine, opening, other] of [
    [run, START, RANK],
    [memory, RANK, START],
  ]) {
    assert.deepEqual(await closes(engine, encode(other)), no);
    for (const protocol of [0, 2, "1", null]) {
      assert.deepEqual(
        await closes(engine, encode({ ...opening, protocol })),
        no,
      );
    }
    assert.deepEqual(
      await closes(engine, encode(without(opening, "protocol"))),
      no,
    );
    assert.deepEqual(
      await closes(engine, encode(without(opening, "type"))),
      no,
    );
  }
});

test("a run.start with a wrong field is refused", async () => {
  const wrong = {
    max_turns: [undefined, null, 0, -1, 2.5, "15", 1001],
    max_repairs: [undefined, null, -1, 2, true, "1"],
    second_look: [undefined, null, 0, 1, "false"],
  };
  for (const [field, values] of Object.entries(wrong)) {
    for (const value of values) {
      const got = await closes(run, encode({ ...START, [field]: value }));
      assert.deepEqual(got, [refusal("bad_frame")], `${field}: ${value}`);
    }
  }
});

test("a wrong answer ends the run with bad_frame, in every phase", async () => {
  const reply = {
    type: "model.result",
    call: 1,
    tool_calls: 0,
    empty: false,
    valid: true,
  };
  const asksForStep = [START, { ...reply, tool_calls: 2 }];
  const asksForCheck = [{ ...START, second_look: true }, reply];
  const asksForFinal = [START, { ...reply, empty: true }];
  const asksForRepair = [START, { ...reply, valid: false }];
  const step = { type: "step.result", call: 1, finish: false };
  const second = { ...reply, call: 2 };
  const phases = {
    answer: [
      [START],
      { ...reply, call: 7 },
      { ...reply, call: "1" },
      { ...reply, type: "step.result" },
      { ...reply, tool_calls: "3" },
      { ...reply, tool_calls: -1 },
      { ...reply, tool_calls: 2.5 },
      { ...reply, tool_calls: 1001 },
      { ...reply, valid: "yes" },
      { ...reply, valid: null },
      without(reply, "empty"),
      without(reply, "tool_calls"),
      {},
    ],
    step: [
      asksForStep,
      { ...step, call: 8, finish: true },
      { ...step, type: "nonsense" },
      { ...step, finish: 1 },
      without(step, "finish"),
      second,
    ],
    check: [
      asksForCheck,
      { ...second, call: 9, refuted: true },
      { ...second, type: "step.result", refuted: true },
      { ...second, refuted: "no" },
      second,
    ],
    final: [asksForFinal, { ...second, call: 1 }, { ...second, tool_calls: 1 }],
    repair: [
      asksForRepair,
      { ...second, call: 1 },
      { ...second, tool_calls: 1 },
    ],
  };
  for (const [phase, [before, ...answers]] of Object.entries(phases)) {
    for (const answer of answers) {
      const peer = await greeted(run);
      let asked;
      for (const frame of before) asked = await peer.ask(frame);
      assert.equal(asked.purpose ?? "step", phase);
      peer.send(answer);
      const label = `${phase}: ${JSON.stringify(answer)}`;
      assert.deepEqual(await peer.rest(), [refusal("bad_frame")], label);
    }
  }
});

test("what else a check reply says does not replace the answer", async () => {
  const peer = await greeted(run);
  await peer.ask({ ...START, second_look: true });
  const answer = {
    type: "model.result",
    call: 1,
    tool_calls: 0,
    empty: false,
    valid: true,
  };
  assert.deepEqual([await peer.ask(answer)], frames("check 2"));
  peer.send({ ...answer, call: 2, refuted: false, valid: false, empty: true });
  assert.deepEqual(await peer.rest(), frames("done answer 2"));
});

test("1,000 turns and 1,000 tool calls are still accepted", async () => {
  const asked = await play(run, { max_turns: 1000 }, [tools(1000), usable]);
  assert.deepEqual(asked, frames("answer 1, step 1, answer 2, done answer 2"));
});

test("unknown fields are ignored", async () => {
  const peer = await greeted(run);
  assert.deepEqual(await peer.ask({ ...START, later: { a: 1 } }), FIRST_CALL);
  peer.send({
    type: "model.result",
    call: 1,
    tool_calls: 0,
    empty: false,
    valid: true,
    later: 1,
  });
  assert.deepEqual(await peer.rest(), frames("done answer 1"));
});

test("a frame may come byte by byte", async () => {
  const peer = await greeted(run);
  peer.socket.setNoDelay(true);
  for (const byte of encode(START)) {
    peer.socket.write(Buffer.from([byte]));
    await pause(1);
  }
  assert.deepEqual(await peer.receive(), FIRST_CALL);
  peer.close();
});

test("a frame may come in pieces of any size, and with the next one behind it", async () => {
  const result = {
    type: "model.result",
    call: 1,
    tool_calls: 0,
    empty: false,
    valid: true,
  };
  const bytes = Buffer.concat([encode(START), encode(result)]);
  for (const cut of [
    1,
    3,
    4,
    5,
    encode(START).length,
    encode(START).length + 2,
    bytes.length,
  ]) {
    const peer = await greeted(run);
    peer.socket.write(bytes.subarray(0, cut));
    await pause(5);
    peer.socket.write(bytes.subarray(cut));
    assert.deepEqual(
      await peer.rest(),
      [FIRST_CALL, ...frames("done answer 1")],
      `cut ${cut}`,
    );
  }
});

test("a host that does not wait for its turn loses the connection", async () => {
  const flood = Buffer.concat([encode(START), encode(START), encode(START)]);
  assert.deepEqual(await closes(run, flood), []);
});

test("both children still work after all of this, and have printed nothing", async () => {
  assert.deepEqual(
    await play(run, {}, [usable]),
    frames("answer 1, done answer 1"),
  );
  const peer = await greeted(memory);
  const ranked = await peer.ask({ ...RANK, records: [record("a")] });
  assert.deepEqual(ranked, { type: "memory.ranked", ids: ["a"] });
  assert.deepEqual(await peer.rest(), []);
  assert.equal(run.output, "ready\n");
  assert.equal(memory.output, "ready\n");
});
