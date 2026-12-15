import { describe, expect, it } from "vitest";
import {
  execute,
  expectRefusal,
  IDS,
  ROWS,
  RUNNERS,
  uploadedItems,
} from "./runnerUploadFixture";

const numberColumn = { id: "c3", name: "n" };

function runSelection(kind, args, numbers, plannedRows = ROWS) {
  return execute(kind, {
    args,
    override({ name }, ok) {
      const result = ok.json?.result;
      if (name === "run") {
        result.expected_items = result.expected_items.filter(({ example_id }) =>
          plannedRows.includes(example_id),
        );
        if ("plan_size" in result)
          result.plan_size = result.expected_items.length;
      }
      if (name === "history") result.run_id = IDS.runId;
      if (!numbers) return;
      if (name === "table") {
        result.column_config = [...result.column_config, numberColumn];
        result.table.forEach((row, i) => {
          row.c3 = { cell_value: numbers[i] };
        });
      }
      if (name === "version") {
        const { metadata } = result.version;
        metadata.columns = [...metadata.columns, numberColumn];
        result.items.forEach((item, i) => {
          item.input.values.c3 = numbers[i];
        });
      }
    },
  });
}

function expectRows(done, indexes) {
  expect(done.code, done.stderr).toBe(0);
  expect(done.stderr).toBe("");
  expect(uploadedItems(done).map(({ example_id }) => example_id)).toEqual(
    indexes.map((i) => ROWS[i]),
  );
}

function expectNumberRefusal(done, number) {
  const message = `Two dataset rows have number ${number}; fix or rename the column n.`;
  expect(done.stderr.length, "complete diagnostic including its newline").toBe(
    message.length + 1,
  );
  expectRefusal(done, message);
  expect(done.stdout).toBe("");
  expect(done.loaded).toBe(false);
  expect(done.calls.filter(({ body }) => body !== null)).toEqual([]);
}

describe("L5-MJ-5: live table row numbers", () => {
  for (const kind of RUNNERS) {
    describe(kind, () => {
      it.each([
        ["zero numeric cell", "1", [0, 1, 2], 1],
        ["zero numeric cell", "T0", [0, 1, 2], 1],
        ["blank text cell", "1", ["", "1", "2"], 1],
        ["numeric and text cells", ROWS[2], [7, "7", "8"], 7],
      ])(
        "refuses duplicate numbers (%s, --rows %s)",
        async (_, selector, n, number) => {
          const done = await runSelection(kind, ["--rows", selector], n);
          expectRefusal(
            done,
            `Two dataset rows have number ${number}; fix or rename the column n.`,
          );
          expect(done.stdout).toBe("");
          expect(done.loaded).toBe(false);
          expect(done.calls.length).toBeGreaterThan(0);
          expect(
            done.calls.every(
              ({ name, body }) =>
                body === null &&
                ["table", "run", "resolve", "version"].includes(name),
            ),
          ).toBe(true);
        },
      );

      it.each([
        ["ignores non-numeric n cells", ["", "x1", "x2"], "T1,Third", [0, 2]],
        ["does not assign T0", [0, "4", "5"], "T0", []],
        [
          "accepts positive integers, not booleans",
          ["9", 7, true],
          "t9,7,t3",
          [0, 1, 2],
        ],
        [
          "rejects leading zeroes, line breaks and non-ASCII digits",
          ["01", "2\n", "３"],
          "1,2,3",
          [0, 1, 2],
        ],
        [
          "rejects signs and whitespace",
          ["+6", "-7", " 8 "],
          "1,2,3",
          [0, 1, 2],
        ],
        [
          "uses positions when there is no n column",
          undefined,
          "T1,Third",
          [0, 2],
        ],
      ])("%s", async (_, n, selector, indexes) => {
        const done = await runSelection(kind, ["--rows", selector], n);
        if (kind === "Harness" && !indexes.length) {
          // The harness names an explicit entry that matches no planned row.
          expectRefusal(
            done,
            `--rows did not match planned live rows: "${selector}"`,
          );
          expect(done.writes).toEqual([]);
          return;
        }
        expectRows(done, indexes);
        expect(done.receipt).toBe(indexes.length ? `${IDS.runId}\n` : null);
        if (!indexes.length) expect(done.writes).toEqual([]);
      });

      it("uses exact integer wire tokens, not floats that round to integers", async () => {
        const done = await runSelection(
          kind,
          ["--rows", "T1,T2,9007199254740993"],
          [
            JSON.rawJSON("7.0"),
            JSON.rawJSON("8.0000000000000001"),
            JSON.rawJSON("9007199254740993"),
          ],
        );
        expectRows(done, [0, 1, 2]);
        expect(done.receipt).toBe(`${IDS.runId}\n`);
      });

      it("refuses a duplicate between an oversized integer token and text", async () => {
        const n = "7".repeat(4301);
        const done = await runSelection(
          kind,
          ["--rows", ROWS[2]],
          [JSON.rawJSON(n), n, "9"],
        );
        expectNumberRefusal(done, n);
      });

      it("selects an unrelated row beside an oversized integer token", async () => {
        const done = await runSelection(
          kind,
          ["--rows", "T2"],
          [JSON.rawJSON("7".repeat(4301)), null, "9"],
        );
        expectRows(done, [1]);
        expect(done.receipt).toBe(`${IDS.runId}\n`);
      });

      it.each([300_000, 600_000])(
        "prints a complete duplicate diagnostic for a %i-digit text cell on piped stderr",
        async (digits) => {
          const n = "7".repeat(digits);
          const done = await runSelection(
            kind,
            ["--rows", ROWS[2]],
            [n, n, "9"],
          );
          expectNumberRefusal(done, n);
        },
      );

      it.each([
        ["default", [], [0, 1, 2]],
        ["all", ["--rows", "all"], [0, 1, 2]],
        ["failed", ["--rows", "failed"], [0]],
        ["new", ["--rows", "new"], [1, 2]],
      ])("ignores unused row numbers in %s mode", async (_, args, indexes) => {
        const done = await runSelection(kind, args, [0, 1, 2]);
        expectRows(done, indexes);
      });
    });
  }

  it("keeps the harness position in the live table even when the plan skips a row", async () => {
    const done = await runSelection(
      "Harness",
      ["--rows", "T2"],
      undefined,
      ROWS.slice(1),
    );
    expectRows(done, [1]);
  });
});
