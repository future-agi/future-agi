import { Buffer } from "node:buffer";
import { expect, it } from "vitest";
import {
  execute,
  expectOneFailedTry,
  expectRefusal,
  IDS,
  recordRefusal,
  resultsRefusal,
  ROWS,
  RUNNERS,
  TS_AGENT,
  uploadedItems,
} from "./runnerUploadFixture";

const runOutput = (makeOutput) =>
  execute("TypeScript", {
    agent: `const makeOutput = ${makeOutput};
export const target = (row) =>
  row.id === "${ROWS[0]}" ? makeOutput() : { answer: row.question };`,
  });

it.each([
  [
    "toJSON sees the wire key",
    '() => ({ toJSON(key) { return key === "output" ? NaN : 1; } })',
  ],
  [
    "a boxed Number has another tag",
    '() => Object.assign(new Number(NaN), { [Symbol.toStringTag]: "Answer" })',
  ],
  [
    "a Map subclass has another tag",
    '() => new (class extends Map { get [Symbol.toStringTag]() { return "Answer"; } })([["answer", NaN]])',
  ],
  [
    "a Set subclass has another tag",
    '() => new (class extends Set { get [Symbol.toStringTag]() { return "Answer"; } })([Infinity])',
  ],
])("TypeScript checks the uploaded output when %s", async (_, makeOutput) => {
  const done = await runOutput(makeOutput);
  expectOneFailedTry(done, "output contains a non-finite number");
  expect(uploadedItems(done)[0].output).toBeNull();
});

it.each([
  [
    "stateful toJSON",
    "() => { let calls = 0; return { toJSON() { return ++calls < 3 ? calls : NaN; } }; }",
    1,
  ],
  [
    "stateful getter",
    "() => { let calls = 0; return { get answer() { return ++calls < 3 ? calls : NaN; } }; }",
    { answer: 1 },
  ],
  [
    "a finite object with a Number tag",
    '() => ({ a: 1, [Symbol.toStringTag]: "Number" })',
    { a: 1 },
  ],
])(
  "TypeScript uploads the checked value for %s",
  async (_, makeOutput, output) => {
    const done = await runOutput(makeOutput);
    expect(done.code, done.stderr).toBe(0);
    expect(done.receipt).toBe(`${IDS.runId}\n`);
    expect(uploadedItems(done)[0]).toMatchObject({
      example_id: ROWS[0],
      status: "completed",
      output,
      error: null,
    });
  },
);

it("TypeScript checks a score under its metric name", async () => {
  const done = await execute("TypeScript", {
    agent: `${TS_AGENT}
export const SCORES = { relevant: "numeric" };
export const score = (row) => ({
  relevant: row.id === "${ROWS[0]}"
    ? { toJSON: (key) => key === "relevant" ? NaN : 1, valueOf: () => 1 }
    : 1,
});`,
  });
  const explanation = "score relevant is not a finite number";
  expectOneFailedTry(done, explanation);
  expect(uploadedItems(done)[0].score_refs).toEqual([
    expect.objectContaining({ status: "error", explanation }),
  ]);
});

async function expectSelectedRows(labelIndex, label, selector, rowIndexes) {
  const done = await execute("TypeScript", {
    args: ["--rows", selector],
    override({ name }, ok) {
      if (name === "table")
        ok.json.result.table[labelIndex].c2.cell_value = label;
      if (name === "version")
        ok.json.result.items[labelIndex].input.values.c2 = label;
    },
  });
  expect(done.code, done.stderr).toBe(0);
  expect(done.stderr).toBe("");
  expect(uploadedItems(done).map(({ example_id }) => example_id)).toEqual(
    rowIndexes.map((index) => ROWS[index]),
  );
  expect(done.receipt).toBe(`${IDS.runId}\n`);
}

it.each([
  ["0", [0]],
  ["0,Third", [0, 2]],
  ["Third,0", [0, 2]],
])("TypeScript matches a zero label with --rows %s", async (selector, rows) => {
  await expectSelectedRows(0, 0, selector, rows);
});

it.each([
  ["before", 0],
  ["after", 2],
])(
  "TypeScript selects by id with a non-stringifiable label %s it",
  async (_, index) => {
    await expectSelectedRows(index, { toString: "First" }, ROWS[1], [1]);
  },
);

const invalidAcks = [
  [
    "invalid UTF-8",
    (json) => ({
      headers: { "Content-Type": "application/json" },
      raw: Buffer.concat([
        Buffer.from(`${JSON.stringify(json).slice(0, -1)},"extra":"`),
        Buffer.from([0xff]),
        Buffer.from('"}'),
      ]),
    }),
  ],
  [
    "an invalid gzip body",
    (json) => ({
      headers: {
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
      },
      raw: JSON.stringify(json),
    }),
  ],
];

for (const kind of RUNNERS) {
  for (const [route, refusal] of [
    ["results", resultsRefusal],
    ["record", recordRefusal],
  ]) {
    it.each(invalidAcks)(
      `${kind} rejects %s on ${route}`,
      async (_, corrupt) => {
        const done = await execute(kind, {
          override({ name }, ok) {
            if (name === route) return { status: 200, ...corrupt(ok.json) };
          },
        });
        expectRefusal(done, refusal("the reply is not JSON"));
        const writes = ["results", ...(route === "record" ? ["record"] : [])];
        if (kind !== "Harness") writes.unshift("create");
        expect(done.writes.map(({ name }) => name)).toEqual(writes);
      },
    );
  }
}
