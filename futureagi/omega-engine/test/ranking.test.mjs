// How good the ranking is, measured, so that a new version of Omega cannot make it worse
// without anybody seeing it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { greeted, startEngine } from "./support/engine.mjs";
import { MEMORIES, QUESTIONS } from "./support/memories.mjs";

const DAY = 24 * 60 * 60 * 1000;
const PLACES = 20; // what a prompt has room for

/** The same memories, newest first, in another order for each seed. */
function shuffled(seed) {
  let state = seed;
  const list = [...MEMORIES];
  for (let index = list.length - 1; index > 0; index -= 1) {
    state = (state * 1664525 + 1013904223) >>> 0;
    const other = Math.floor((state / 2 ** 32) * (index + 1));
    [list[index], list[other]] = [list[other], list[index]];
  }
  return list.map(({ key, text }, index) => ({
    id: key,
    text,
    updated_at: new Date(Date.now() - (0.1 + 1.5 * index) * DAY).toISOString(),
  }));
}

test("questions in other words find the needed memory more often than the newest ones do", async (t) => {
  assert.ok(MEMORIES.length >= 100 && QUESTIONS.length === 30);
  const engine = await startEngine("memory");
  const found = { ranked: 0, newest: 0, never: 0 };
  for (const seed of [1, 2, 3, 4, 5]) {
    const records = shuffled(seed);
    for (const [query, needed] of QUESTIONS) {
      assert.ok(
        records.some(({ id }) => id === needed),
        needed,
      );
      const peer = await greeted(engine);
      const request = {
        type: "memory.rank",
        protocol: 1,
        query,
        limit: records.length,
        records,
      };
      const { ids } = await peer.ask(request);
      peer.close();
      if (ids.slice(0, PLACES).includes(needed)) found.ranked += 1;
      if (!ids.includes(needed)) found.never += 1;
      if (records.slice(0, PLACES).some(({ id }) => id === needed))
        found.newest += 1;
    }
  }
  t.diagnostic(`of 150, among ${PLACES}: ${JSON.stringify(found)}`);
  // Omega 1.17.2 matches words, not meaning: 60 of 150 (40%), and 75 are not returned at
  // all. That is weak, but the newest 20 hold only 16 (11%).
  assert.equal(found.newest, 16);
  assert.ok(found.ranked >= 60, `${found.ranked} of 150`);
});
