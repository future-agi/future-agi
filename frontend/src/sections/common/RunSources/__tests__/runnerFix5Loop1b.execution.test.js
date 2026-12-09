import { expect, it } from "vitest";
import {
  execute,
  expectOneFailedTry,
  expectRefusal,
  history,
  IDS,
  recordRefusal,
  reply,
  resultsRefusal,
  ROWS,
  TS_AGENT,
  uploadedItems,
} from "./runnerUploadFixture";

it("TypeScript refuses a trial number that only rounds to an integer", async () => {
  const done = await execute("TypeScript", {
    override({ name }, ok) {
      if (name !== "results") return;
      return {
        status: 200,
        raw: JSON.stringify(ok.json).replace(
          '"trial_number":1',
          '"trial_number":1.0000000000000001',
        ),
      };
    },
  });
  expectRefusal(
    done,
    resultsRefusal("the reply is missing result.items[].trial_number"),
  );
  expect(done.writes.map(({ name }) => name)).toEqual(["create", "results"]);
  expect(done.writes.at(-1).body.items).toHaveLength(3);
});

it.each([
  ["results", resultsRefusal, ["create", "results"]],
  ["record", recordRefusal, ["create", "results", "record"]],
])(
  "TypeScript refuses an unreadable upgrade reply on %s",
  async (route, refusal, writes) => {
    const done = await execute("TypeScript", {
      override: ({ name }) =>
        name === route
          ? {
              status: 101,
              headers: { Connection: "Upgrade", Upgrade: "sample" },
            }
          : undefined,
    });
    expect(done.writes.map(({ name }) => name)).toEqual(writes);
    expectRefusal(done, refusal("no readable reply"));
  },
);

it.each(["Python", "Harness"])(
  "%s keeps the run-not-found hint for an unreadable history page",
  async (kind) => {
    const done = await execute(kind, {
      args: ["--rows", "failed"],
      override({ name, url }) {
        if (name !== "history") return;
        if (url.searchParams.get("offset") === "0")
          return reply({ run_id: IDS.runId, items: history, has_more: true });
        return {
          status: 404,
          headers: { "Content-Encoding": "gzip" },
          raw: "Gone",
        };
      },
    });
    expect(done.writes).toEqual([]);
    expect(
      done.calls
        .filter(({ name }) => name === "history")
        .map(({ url }) => url.searchParams.get("offset")),
    ).toEqual(["0", "500"]);
    expectRefusal(
      done,
      `run ${IDS.runId} was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`,
    );
  },
);

it.each([
  ["a scalar returned by toJSON", "({ toJSON: () => NaN })"],
  ["an array returned by toJSON", "({ toJSON: () => [Infinity] })"],
  [
    "a non-enumerable array slot",
    'Object.defineProperty([0], "0", { value: NaN, enumerable: false })',
  ],
  [
    "an inherited array slot",
    "Object.setPrototypeOf(Array(1), { 0: -Infinity })",
  ],
  [
    "a boxed Number from a different realm",
    'runInNewContext("new Number(NaN)")',
  ],
  ["a Map entry", 'new Map([["answer", NaN]])'],
  ["a Set entry", "new Set([-Infinity])"],
])(
  "TypeScript fails a try with a non-finite output in %s",
  async (_, value) => {
    const done = await execute("TypeScript", {
      agent: `import { runInNewContext } from "node:vm";
export const target = (row) => row.id === "${ROWS[0]}" ? ${value} : { answer: row.question };`,
    });
    expectOneFailedTry(done, "output contains a non-finite number");
    expect(uploadedItems(done)[0].output).toBeNull();
  },
);

it.each([
  ["pass_fail", "new Set([-Infinity])"],
  ["numeric", "({ valueOf: () => 1, toJSON: () => [Infinity] })"],
])("TypeScript fails a try with a non-finite %s score", async (kind, value) => {
  const done = await execute("TypeScript", {
    agent: `${TS_AGENT}
export const SCORES = { relevant: "${kind}" };
export const score = (row) => ({ relevant: row.id === "${ROWS[0]}" ? ${value} : 1 });`,
  });
  const explanation = "score relevant is not a finite number";
  expectOneFailedTry(done, explanation);
  expect(uploadedItems(done)[0].score_refs).toEqual([
    expect.objectContaining({ status: "error", explanation }),
  ]);
});

it.each([
  ["Python", "object", { display: "First" }],
  ["Python", "array", ["First"]],
  ["Harness", "object", { display: "First" }],
  ["Harness", "array", ["First"]],
])(
  "%s selects a row by id past a row with an %s label",
  async (kind, _, label) => {
    const done = await execute(kind, {
      args: ["--rows", ROWS[1]],
      override({ name }, ok) {
        if (name !== "table") return;
        ok.json.result.table[0].c2.cell_value = label;
        return ok;
      },
    });
    expect(done.code, done.stderr).toBe(0);
    expect(done.stderr).toBe("");
    expect(uploadedItems(done).map(({ example_id }) => example_id)).toEqual([
      ROWS[1],
    ]);
    expect(done.receipt).toBe(`${IDS.runId}\n`);
  },
);
