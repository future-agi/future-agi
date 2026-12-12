import { describe, expect, it } from "vitest";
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
  RUNNERS,
  TS_AGENT,
  uploadedItems,
  uuid,
} from "./runnerUploadFixture";

for (const kind of RUNNERS) {
  describe(`${kind} upload acknowledgements`, () => {
    it.each([
      [
        "an empty body object",
        () => ({ status: 200, json: {} }),
        "the reply is missing result",
      ],
      [
        "an empty result object",
        () => reply({}),
        "the reply is missing result.run",
      ],
      ["a bodyless 204", () => ({ status: 204 }), "HTTP 204"],
      [
        "non-JSON",
        () => ({ status: 200, raw: "not JSON" }),
        "the reply is not JSON",
      ],
      [
        "another run id",
        (_, ok) => reply({ ...ok.json.result, run: { id: uuid("09") } }),
        "the reply names another run",
      ],
      [
        "a partial set of tries",
        (_, ok) =>
          reply({ ...ok.json.result, items: ok.json.result.items.slice(1) }),
        "the reply acknowledges 2 of 3 tries",
      ],
      [
        "a duplicate instead of a sent try",
        (_, ok) => {
          const { items, run } = ok.json.result;
          return reply({ run, items: [items[0], ...items.slice(0, 2)] });
        },
        "the reply acknowledges 2 of 3 tries",
      ],
      [
        "a boolean trial number",
        (_, ok) => {
          const { items, run } = ok.json.result;
          return reply({
            run,
            items: [{ ...items[0], trial_number: true }, ...items.slice(1)],
          });
        },
        "the reply is missing result.items[].trial_number",
      ],
    ])("refuses %s on results", async (_, fault, why) => {
      const done = await execute(kind, {
        override: (call, ok) =>
          call.name === "results" ? fault(call, ok) : ok,
      });
      expectRefusal(done, resultsRefusal(why));
      expect(done.writes.map(({ name }) => name)).toEqual(
        kind === "Harness" ? ["results"] : ["create", "results"],
      );
      expect(done.writes.at(-1).body.items).toHaveLength(3);
    });

    it("does not send another batch after a refusal", async () => {
      const done = await execute(kind, {
        trials: 34,
        override: ({ name }) => (name === "results" ? reply({}) : undefined),
      });
      expectRefusal(done, resultsRefusal("the reply is missing result.run", 2));
      expect(done.writes.filter(({ name }) => name === "results")).toHaveLength(
        1,
      );
      expect(done.writes.some(({ name }) => name === "record")).toBe(false);
    });

    it.each([
      [
        "an empty body object",
        { status: 200, json: {} },
        "the reply is missing result",
      ],
      [
        "a false recorded flag",
        reply({ run_id: IDS.runId, recorded: false }),
        "the reply is missing result.recorded",
      ],
    ])("refuses %s on record", async (_, fault, why) => {
      const done = await execute(kind, {
        override: ({ name }) => (name === "record" ? fault : undefined),
      });
      expectRefusal(done, recordRefusal(why));
      expect(done.writes.slice(-2).map(({ name }) => name)).toEqual([
        "results",
        "record",
      ]);
    });

    it("writes the receipt after all tries and recording are confirmed", async () => {
      const done = await execute(kind);
      expect({
        code: done.code,
        stderr: done.stderr,
        receipt: done.receipt,
      }).toEqual({ code: 0, stderr: "", receipt: `${IDS.runId}\n` });
      expect(done.writes.slice(-2).map(({ name }) => name)).toEqual([
        "results",
        "record",
      ]);
    });
  });
}

const ITEMS_PATH = `/model-hub/experiment-runs/${IDS.runId}/items/`;
const invalidPage = `GET ${ITEMS_PATH}: invalid response (expected result.items array and result.has_more boolean)`;
const missingRun = `run ${IDS.runId} was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`;

for (const kind of RUNNERS) {
  describe(`${kind} run-items pages`, () => {
    it.each([
      [
        "failed",
        "missing items",
        reply({ has_more: false }),
        false,
        invalidPage,
      ],
      ["new", "missing items", reply({ has_more: false }), false, invalidPage],
      [
        "new",
        "missing has_more",
        reply({ items: history }),
        false,
        invalidPage,
      ],
      [
        "new",
        "a string has_more",
        reply({ items: history, has_more: "false" }),
        false,
        invalidPage,
      ],
      [
        "failed",
        "a later malformed page",
        reply({ has_more: false }),
        true,
        invalidPage,
      ],
      [
        "new",
        "HTTP 500 on a later page",
        { status: 500, raw: "Items unavailable" },
        true,
        `GET ${ITEMS_PATH}: 500 Items unavailable`,
      ],
      ["failed", "HTTP 404", { status: 404 }, false, missingRun],
    ])(
      "refuses --rows %s on %s before any write",
      async (mode, _, fault, later, stderr) => {
        const done = await execute(kind, {
          args: ["--rows", mode],
          override({ name, url }) {
            if (name !== "history") return;
            if (!later && url.searchParams.get("offset") !== "0") return;
            if (later && url.searchParams.get("offset") === "0")
              return reply({
                run_id: IDS.runId,
                items: history,
                has_more: true,
              });
            return fault;
          },
        });
        expectRefusal(done, stderr);
        expect(done.writes).toEqual([]);
        expect(
          done.calls
            .filter(({ name }) => name === "history")
            .map(({ url }) => url.searchParams.get("offset")),
        ).toEqual(later ? ["0", "500"] : ["0"]);
      },
    );
  });
}

describe("TypeScript non-finite try values", () => {
  it.each([
    ["an array", "[1, NaN, Infinity, -Infinity]"],
    ["a nested object", "{ a: { b: NaN } }"],
    ["a scalar", "-Infinity"],
  ])("sends a failed try for non-finite output in %s", async (_, value) => {
    const done = await execute("TypeScript", {
      agent: `export const target = (row) => row.id === "${ROWS[0]}" ? ${value} : { answer: row.question };`,
    });
    expectOneFailedTry(done, "output contains a non-finite number");
    expect(uploadedItems(done)[0].output).toBeNull();
  });

  it.each([
    ["numeric", "NaN"],
    ["pass_fail", "{ a: [0, -Infinity] }"],
  ])("sends a failed try for a non-finite %s score", async (kind, value) => {
    const done = await execute("TypeScript", {
      agent: `${TS_AGENT}
export const SCORES = { relevant: "${kind}" };
export const score = (row) => ({ relevant: row.id === "${ROWS[0]}" ? ${value} : 1 });`,
    });
    expectOneFailedTry(done, "score relevant is not a finite number");
    expect(uploadedItems(done)[0].score_refs).toEqual([
      expect.objectContaining({
        status: "error",
        explanation: "score relevant is not a finite number",
      }),
    ]);
  });
});

for (const kind of ["Python", "Harness"]) {
  describe(`${kind} non-finite output`, () => {
    it.each([
      ["array", '[1, float("nan"), float("inf"), -float("inf")]'],
      ["nested object", '{"a": {"b": float("nan")}}'],
    ])(
      "uploads a failed try instead of a non-finite %s",
      async (shape, value) => {
        const done = await execute(kind, {
          nonFinite: shape,
          agent: `def target(row):\n    return ${value}\n`,
        });
        expect(done.code, done.stderr).toBe(0);
        expect(done.stderr).toBe("");
        expect(done.receipt).toBe(`${IDS.runId}\n`);
        expect(done.writes.map(({ name }) => name)).toEqual(
          kind === "Harness"
            ? ["results", "record"]
            : ["create", "results", "record"],
        );
        expect(uploadedItems(done)).toEqual(
          ROWS.map((example_id) =>
            expect.objectContaining({
              example_id,
              status: "failed",
              output: null,
              error: "output contains a non-finite number",
            }),
          ),
        );
      },
    );
  });
}

const ROWS_USAGE =
  "--rows needs a value: all, failed, new, or a comma-separated list of row ids or labels";

for (const kind of RUNNERS) {
  describe(`${kind} row selection grammar`, () => {
    it.each([
      ["missing value", ["--rows"]],
      ["another flag in place of the value", ["--rows", "--dry-run"]],
      ["empty value", ["--rows", ""]],
      ["whitespace-only value", ["--rows", "  "]],
      ["list of empty entries", ["--rows", ","]],
    ])("refuses %s before agent setup or any request", async (_, args) => {
      const done = await execute(kind, { args });
      expectRefusal(done, ROWS_USAGE);
      expect(done.loaded).toBe(false);
      expect(done.calls).toEqual([]);
    });

    it.each([
      ["all", `all,${ROWS[1].toUpperCase()}`],
      ["failed", `failed,${ROWS[1].toUpperCase()}`],
      ["new", `new,${ROWS[1].toUpperCase()}`],
    ])("treats %s as a name inside a row list", async (word, value) => {
      const done = await execute(kind, {
        args: ["--rows", value],
        override({ name }, ok) {
          if (kind !== "Harness") return ok;
          // The harness requires every explicit entry to name a planned row.
          if (name === "table") ok.json.result.table[1].c2.cell_value = word;
          if (name === "version")
            ok.json.result.items[1].input.values.c2 = word;
          return ok;
        },
      });
      expect(done.code, done.stderr).toBe(0);
      expect(done.calls.some(({ name }) => name === "history")).toBe(false);
      expect(uploadedItems(done).map((item) => item.example_id)).toEqual([
        ROWS[1],
      ]);
      expect(done.receipt).toBe(`${IDS.runId}\n`);
    });

    it("uses a whole trimmed value as the failed mode", async () => {
      const done = await execute(kind, { args: ["--rows", "  failed  "] });
      expect(done.code, done.stderr).toBe(0);
      expect(done.calls.some(({ name }) => name === "history")).toBe(true);
      expect(uploadedItems(done).map((item) => item.example_id)).toEqual([
        ROWS[0],
      ]);
    });

    it("selects case-insensitive labels and positions, ignoring empty entries", async () => {
      const done = await execute(kind, {
        args: ["--rows", " third , , t2 , 1 "],
      });
      expect(done.code, done.stderr).toBe(0);
      expect(uploadedItems(done).map((item) => item.example_id)).toEqual(ROWS);
    });
  });
}
