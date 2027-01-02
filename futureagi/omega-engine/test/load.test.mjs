// The record of one child of each role: start time, and memory while many runs are open.
import assert from "node:assert/strict";
import { test } from "node:test";
import { greeted, startEngine } from "./support/engine.mjs";
import { frames, Run, tools, usable } from "./support/host.mjs";

const TURNS = 15;
// The heap may have 256 MB. A child that needs much more than that next to it is a finding.
const MOST_MB = 450;

test("run child: 20, 50 and 100 runs of 15 turns, all open at the same time", async (t) => {
  const engine = await startEngine("run");
  t.diagnostic(
    `run child: ready after ${engine.startMs} ms, ${engine.residentMb()} MB`,
  );
  const reply = (call) => (call < TURNS ? tools(3) : usable);
  const steps = Array.from(
    { length: TURNS - 1 },
    (_, i) => `answer ${i + 1}, step ${i + 1}`,
  );
  const expected = frames(
    `${steps.join(", ")}, answer ${TURNS}, done answer ${TURNS}`,
  );
  for (const count of [20, 50, 100]) {
    const runs = await Promise.all(
      Array.from({ length: count }, () =>
        Run.open(engine, { max_turns: TURNS }, reply),
      ),
    );
    let most = 0;
    const begin = performance.now();
    // All runs take each step together, so all are open whenever the memory is read.
    while (runs[0].asked.length < expected.length - 1) {
      await Promise.all(runs.map((run) => run.advance()));
      most = Math.max(most, engine.residentMb());
    }
    for (const run of runs) assert.deepEqual(await run.toEnd(), expected);
    const ms = Math.round(performance.now() - begin);
    t.diagnostic(
      `run child: ${count} open runs, at most ${most} MB, ${ms} ms in total`,
    );
    assert.ok(most > 0 && most < MOST_MB, `${most} MB`);
  }
  assert.equal(await engine.stop(), 0);
  assert.equal(engine.output, "ready\n");
});

test("memory child: the largest ranking", async (t) => {
  const engine = await startEngine("memory");
  t.diagnostic(
    `memory child: ready after ${engine.startMs} ms, ${engine.residentMb()} MB`,
  );
  // Many different words, as in real notes: 1,000 records in almost 512 KiB.
  let state = 7;
  const words = (characters) => {
    let text = "";
    while (text.length < characters) {
      state = (state * 1664525 + 1013904223) >>> 0;
      text += `w${(state % 5000).toString(36)} `;
    }
    return text.slice(0, characters);
  };
  const records = Array.from({ length: 1000 }, (_, index) => ({
    id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    text: words(415),
    updated_at: "2026-12-01T00:00:00+00:00",
  }));
  const request = {
    type: "memory.rank",
    protocol: 1,
    query: words(4000),
    limit: 1000,
    records,
  };
  const bytes = Buffer.byteLength(JSON.stringify(request));
  assert.ok(bytes > 490 * 1024 && bytes <= 512 * 1024, `${bytes} bytes`);
  for (const round of [1, 2, 3]) {
    const peer = await greeted(engine);
    const begin = performance.now();
    const { ids } = await peer.ask(request);
    const ms = Math.round(performance.now() - begin);
    assert.equal(ids.length, 1000);
    t.diagnostic(
      `memory child: ranking ${round} took ${ms} ms, ${engine.residentMb()} MB`,
    );
    peer.close();
  }
  assert.ok(engine.residentMb() < MOST_MB);
  assert.equal(await engine.stop(), 0);
  assert.equal(engine.output, "ready\n");
});
