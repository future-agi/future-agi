// The memory child: which IDs come back, in which order, and what one request may hold.
import assert from "node:assert/strict";
import { before, test } from "node:test";
import { rankRequest } from "../src/memory.mjs";
import { greeted, startEngine, within } from "./support/engine.mjs";

const NEW = "2026-12-01T00:00:00+00:00";
const OLD = "2026-06-01T00:00:00.123456+00:00";
const record = (id, text, updated_at = NEW) => ({ id, text, updated_at });
const REFUSED = { type: "run.error", code: "bad_frame" };

let engine;
before(async () => {
  engine = await startEngine("memory");
});

async function ask(request) {
  const peer = await greeted(engine);
  const answer = await peer.ask({
    type: "memory.rank",
    protocol: 1,
    limit: 20,
    ...request,
  });
  assert.deepEqual(await peer.rest(), []);
  return answer;
}

/** The IDs, after the two promises of the contract: only what was sent, each once. */
async function rank(query, records, limit = records.length) {
  const { type, ids } = await ask({ query, records, limit });
  assert.equal(type, "memory.ranked");
  assert.equal(new Set(ids).size, ids.length);
  assert.ok(ids.every((id) => records.some((sent) => sent.id === id)));
  assert.ok(ids.length <= limit);
  return ids;
}

const TEAM = [
  record("backup", "The postgres backup runs at night"),
  record(
    "both",
    "A postgres schedule is on the wall next to the coffee machine",
    OLD,
  ),
  record("coffee", "The coffee machine takes beans"),
  record("cat", "Mira has a cat"),
];

test("the order depends on the question, not on the date or the order sent", async () => {
  assert.deepEqual(await rank("postgres backup", TEAM), ["backup", "both"]);
  assert.deepEqual(await rank("coffee machine beans", TEAM), [
    "coffee",
    "both",
  ]);
  assert.deepEqual(await rank("postgres schedule", TEAM), ["both", "backup"]);
  assert.deepEqual(await rank("coffee machine beans", TEAM.toReversed()), [
    "coffee",
    "both",
  ]);
});

test("limit cuts the end off", async () => {
  assert.deepEqual(await rank("postgres backup", TEAM, 1), ["backup"]);
  assert.deepEqual(await rank("postgres backup", TEAM, 0), []);
});

test("equal records have the same order however they are sent", async () => {
  const equal = ["c", "a", "d", "b"].map((id) => record(id, "postgres backup"));
  const first = await rank("postgres", equal);
  assert.equal(first.length, 4);
  assert.deepEqual(await rank("postgres", equal.toReversed()), first);
  assert.deepEqual(
    await rank(
      "postgres",
      equal.toSorted((a, b) => (a.id < b.id ? -1 : 1)),
    ),
    first,
  );
});

test("nothing is kept from one request to the next", async () => {
  assert.deepEqual(
    await rank("parcel", [record("theirs", "the parcel depot")]),
    ["theirs"],
  );
  assert.deepEqual(await rank("parcel", [record("ours", "the parcel tax")]), [
    "ours",
  ]);
  assert.deepEqual(await rank("depot", [record("ours", "the parcel tax")]), []);
});

test("no question, no match and no records give an empty ranking", async () => {
  assert.deepEqual(await rank("", TEAM), []);
  assert.deepEqual(await rank(" \n\t ", TEAM), []);
  assert.deepEqual(await rank("zebra", TEAM), []);
  assert.deepEqual(await rank("zebra", []), []);
  assert.deepEqual(await rank("", []), []);
});

test("the words of a key are found, with and without its underscores", async () => {
  const keys = [
    record("cost", "cost_per_chat: 4 cents"),
    record("model", "judge: turing_large"),
  ];
  assert.deepEqual(await rank("cost per chat", keys), ["cost"]);
  assert.deepEqual(await rank("cost_per_chat", keys), ["cost"]);
  assert.deepEqual(await rank("turing large", keys), ["model"]);
  assert.deepEqual(await rank("what is turing_large?", keys), ["model"]);
});

test("questions in Hindi and Chinese are ranked", async () => {
  const notes = [
    record("zh", "模型 发布 时间 是 三月"),
    record("hi", "मॉडल की समीक्षा सोमवार को होती है"),
    record("en", "The review is on Monday"),
  ];
  assert.deepEqual(await rank("发布", notes), ["zh"]);
  assert.deepEqual(await rank("समीक्षा", notes), ["hi"]);
});

test("a memory that looks like a secret does not stop the ranking", async () => {
  // Put together here, so that no scanner takes this file for a leak.
  const secrets = [
    `aws ${"AK"}${"IA"}${"ABCDEFGHIJKLMNOP"}`,
    `sk-${"ant"}-api03-${"a".repeat(40)}`,
    `${"gh"}p_${"a".repeat(36)}`,
    `api${"_key"}=${"9f8e7d6c5b4a"}${"39281706"}`,
    `Authorization: ${"Bear"}er ${"abcdefghijklmnop"}${"123456"}`,
    `postgres://${"app"}:${"s3cretpass"}@db.internal/app`,
    `-----BEGIN RSA ${"PRIVATE"} KEY-----\nMIIEowIBAAKCAQEA7\n-----END RSA ${"PRIVATE"} KEY-----`,
  ];
  for (const text of secrets) {
    const records = [
      record("secret", text),
      record("good", "the parcel depot is in Leipzig"),
    ];
    assert.deepEqual(await rank("parcel depot", records), ["good"]);
  }
});

test("a date that cannot be read does not spoil the order of the others", async () => {
  const dated = [
    record("none", "postgres postgres", ""),
    record("words", "postgres", "last week"),
    ...TEAM,
  ];
  const ids = await rank("postgres backup", dated);
  assert.equal(ids[0], "backup");
  assert.deepEqual(ids.toSorted(), ["backup", "both", "none", "words"]);
});

test("a question may have 4,000 characters in any language, and not one more", async () => {
  // Python counts code points: one for क and one for an emoji, which are 3 and 4 bytes.
  for (const letter of ["a", "क", "模", "🙂"]) {
    const question = (length) => `parcel ${letter.repeat(length - 7)}`;
    const records = [record("hit", "the parcel depot")];
    assert.deepEqual(await rank(question(4_000), records), ["hit"], letter);
    assert.deepEqual(
      await ask({ query: question(4_001), records }),
      REFUSED,
      letter,
    );
  }
});

test("a request may have 1,000 records, and not one more", async () => {
  const records = (count) =>
    Array.from({ length: count }, (_, index) =>
      record(`m${index}`, `parcel x${index}`),
    );
  assert.equal((await rank("parcel", records(1_000))).length, 1_000);
  assert.deepEqual(await rank("x999", records(1_000)), ["m999"]);
  assert.deepEqual(
    await ask({ query: "parcel", records: records(1_001) }),
    REFUSED,
  );
});

test("a request may have 524,288 bytes, and not one more", async () => {
  const request = (bytes) => {
    const frame = {
      type: "memory.rank",
      protocol: 1,
      limit: 1,
      query: "parcel",
    };
    const records = [record("hit", "parcel ")];
    const size = Buffer.byteLength(JSON.stringify({ ...frame, records }));
    records[0].text += "x".repeat(bytes - size);
    assert.equal(
      Buffer.byteLength(JSON.stringify({ ...frame, records })),
      bytes,
    );
    return { ...frame, records };
  };
  assert.deepEqual(await ask(request(524_288)), {
    type: "memory.ranked",
    ids: ["hit"],
  });
  assert.deepEqual(await ask(request(524_289)), REFUSED);
});

test("a wrong request is refused", async () => {
  const good = record("a", "the parcel depot");
  const { id, text, updated_at } = good;
  const wrong = {
    "no question": { query: undefined },
    "a question that is no text": { query: 7 },
    "no limit": { limit: undefined },
    "a negative limit": { limit: -1 },
    "half a limit": { limit: 2.5 },
    "a limit as text": { limit: "5" },
    "no records": { records: undefined },
    "records that are no list": { records: { a: good } },
    "a record that is nothing": { records: [good, null] },
    "a record without an ID": { records: [good, { text, updated_at }] },
    "a record without text": { records: [good, { id: "b", updated_at }] },
    "a record without a date": { records: [good, { id: "b", text }] },
    "a number as an ID": { records: [good, { id: 7, text, updated_at }] },
    "the same ID twice": {
      records: [good, { ...good, text: "another parcel" }],
    },
  };
  for (const [name, change] of Object.entries(wrong)) {
    assert.deepEqual(
      await ask({ query: "parcel", records: [good], ...change }),
      REFUSED,
      name,
    );
  }
  assert.deepEqual(await rank("parcel", [good]), [id]);
});

test("a client that is connected and silent holds nobody up", async () => {
  const silent = await greeted(engine);
  assert.deepEqual(await rank("parcel", [record("a", "the parcel depot")]), [
    "a",
  ]);
  silent.close();
});

test("a ranking runs to its end before the next one begins", async () => {
  // The contract allows one at a time. That holds without a queue as long as Omega ranks
  // in one go, so this fails when a new version gives the event loop back in between.
  const records = Array.from({ length: 300 }, (_, index) =>
    record(`m${index}`, "a parcel"),
  );
  let turns = 0;
  const ranking = rankRequest({ query: "parcel", limit: 5, records }, 1);
  const turn = setImmediate(() => {
    turns += 1;
  });
  await within(ranking, "ranking");
  clearImmediate(turn);
  assert.equal(turns, 0);
});

test("the child has printed nothing", () => {
  assert.equal(engine.output, "ready\n");
});
