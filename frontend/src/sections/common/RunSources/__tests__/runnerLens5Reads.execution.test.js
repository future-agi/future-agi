import { Buffer } from "node:buffer";
import { describe, expect, it } from "vitest";
import {
  execute,
  expectRefusal,
  history,
  IDS,
  reply,
  ROWS,
  RUNNERS,
  uploadedItems,
  uuid,
} from "./runnerUploadFixture";

const VERSION_PATH = `/model-hub/datasets/${IDS.datasetId}/versions/${uuid("04")}/`;
const HISTORY_PATH = `/model-hub/experiment-runs/${IDS.runId}/items/`;
const pageShape = "expected result.items array and result.has_more boolean";
const exampleShape = "expected string result.items[].example_id";
const trialShape = "expected integer result.items[].trial_number";
const statusShape = "expected known result.items[].status";
const runBinding = "expected result.run_id matching the requested run";
const versionBinding =
  "expected result.version.id matching the requested version";
const uuidShape = "expected UUID result.items[].example_id";
const trialRange = "expected result.items[].trial_number in 1..2147483647";
const invalidJson = "expected a result object";

function withInvalidUtf8(response, value) {
  const raw = Buffer.from(JSON.stringify(response.json));
  const bytes = Buffer.from(`"${value}"`);
  const start = raw.indexOf(bytes);
  expect(start).toBeGreaterThanOrEqual(0);
  raw[start + bytes.length - 2] = 0xff;
  return { status: response.status, raw };
}

const historyPage = (items, hasMore = false, runId = IDS.runId) =>
  reply({ run_id: runId, items, has_more: hasMore });
const item = (row, status) => ({
  example_id: ROWS[row],
  trial_number: 1,
  status,
});
const onFirstPage = ({ url }) => url.searchParams.get("offset") === "0";
const offsets = (done, route) =>
  done.calls
    .filter(({ name }) => name === route)
    .map(({ url }) => url.searchParams.get("offset"));

function expectReadRefusal(done, path, why) {
  expectRefusal(done, `GET ${path}: invalid response (${why})`);
  expect(done.writes).toEqual([]);
  expect(
    done.calls.every(
      ({ name, body }) =>
        ["table", "run", "version", "history"].includes(name) && body === null,
    ),
  ).toBe(true);
}

function expectOnlyRow(done, row) {
  expect(done.code, done.stderr).toBe(0);
  expect(done.stderr).toBe("");
  expect(uploadedItems(done)).toEqual([
    expect.objectContaining({ example_id: ROWS[row], trial_number: 1 }),
  ]);
  expect(done.writes.at(-1).name).toBe("record");
  expect(done.receipt).toBe(
    `${done.writes.at(-1).url.pathname.split("/").at(-3)}\n`,
  );
}

describe("L5-MJ-6: checked version and history pages", () => {
  for (const kind of RUNNERS) {
    describe(kind, () => {
      it.each([
        ["no items", (page) => ({ ...page, items: undefined }), pageShape],
        [
          "neither the failed row nor has_more",
          (page) => ({
            ...page,
            items: page.items.slice(1),
            has_more: undefined,
          }),
          pageShape,
        ],
        [
          'has_more set to "false"',
          (page) => ({ ...page, has_more: "false" }),
          pageShape,
        ],
        ["has_more set to 0", (page) => ({ ...page, has_more: 0 }), pageShape],
        [
          "has_more set to null",
          (page) => ({ ...page, has_more: null }),
          pageShape,
        ],
        ["an object as items", (page) => ({ ...page, items: {} }), pageShape],
        [
          "an entry without an example id",
          (page) => ({
            ...page,
            items: [
              { ...page.items[0], example_id: undefined },
              ...page.items.slice(1),
            ],
          }),
          exampleShape,
        ],
      ])(
        "refuses a pinned version page with %s",
        async (_, fault, why) => {
          const done = await execute(kind, {
            args: ["--rows", "failed", "--run", IDS.runId],
            override(call, ok) {
              // If asked for later offsets, this fake repeats the same bad page.
              if (call.name === "version") return reply(fault(ok.json.result));
              if (call.name === "history") return historyPage(history);
            },
          });
          expectReadRefusal(done, VERSION_PATH, why);
          expect(offsets(done, "version")).toEqual(["0"]);
        },
        10_000,
      );

      it("refuses a completed history entry with no example id on page 2 (--rows new)", async () => {
        const done = await execute(kind, {
          args: ["--rows", "new", "--run", IDS.runId],
          override(call) {
            if (call.name !== "history") return;
            return onFirstPage(call)
              ? historyPage([item(1, "completed"), item(2, "completed")], true)
              : historyPage([
                  { ...item(0, "completed"), example_id: undefined },
                ]);
          },
        });
        expectReadRefusal(done, HISTORY_PATH, exampleShape);
        expect(offsets(done, "history")).toEqual(["0", "500"]);
      });

      it.each([
        [
          "an empty example id",
          () => historyPage([{ ...item(0, "completed"), example_id: "" }]),
          uuidShape,
        ],
        [
          "invalid UTF-8 in the completed example id",
          () => withInvalidUtf8(historyPage([item(0, "completed")]), ROWS[0]),
          invalidJson,
        ],
      ])("refuses page 2 with %s (--rows new)", async (_, fault, why) => {
        const done = await execute(kind, {
          args: ["--rows", "new", "--run", IDS.runId],
          override(call) {
            if (call.name !== "history") return;
            return onFirstPage(call)
              ? historyPage([item(1, "completed"), item(2, "completed")], true)
              : fault();
          },
        });
        expectReadRefusal(done, HISTORY_PATH, why);
        expect(offsets(done, "history")).toEqual(["0", "500"]);
      });

      it.each([-1, 0, 2147483648])(
        "refuses history trial number %s",
        async (trial) => {
          const done = await execute(kind, {
            args: ["--rows", "failed", "--run", IDS.runId],
            override({ name }) {
              if (name === "history")
                return historyPage([{ ...history[0], trial_number: trial }]);
            },
          });
          expectReadRefusal(done, HISTORY_PATH, trialRange);
        },
      );

      it.each([
        ["the first page", false],
        ["a later page", true],
      ])("refuses the wrong pinned version on %s", async (_, later) => {
        const done = await execute(kind, {
          args: ["--rows", "failed", "--run", IDS.runId],
          override(call, ok) {
            if (call.name !== "version") return;
            const page = ok.json.result;
            if (later && onFirstPage(call))
              return reply({
                ...page,
                items: page.items.slice(1),
                has_more: true,
              });
            const changed = { ...page.items[0], example_id: uuid("21") };
            return reply({
              ...page,
              version: { ...page.version, id: uuid("09") },
              items: later ? [changed] : [changed, ...page.items.slice(1)],
            });
          },
        });
        expectReadRefusal(done, VERSION_PATH, versionBinding);
        expect(offsets(done, "version")).toEqual(later ? ["0", "500"] : ["0"]);
      });

      it.each([
        [
          "no version id",
          (page) =>
            reply({ ...page, version: { ...page.version, id: undefined } }),
          versionBinding,
        ],
        [
          "a non-UUID example id",
          (page) =>
            reply({
              ...page,
              items: [{ ...page.items[0], example_id: "bad-id" }],
            }),
          uuidShape,
        ],
        [
          "invalid UTF-8 in an unused field",
          (page) =>
            withInvalidUtf8(
              reply({ ...page, unused: "unused-value" }),
              "unused-value",
            ),
          invalidJson,
        ],
      ])("refuses a version page with %s", async (_, fault, why) => {
        const done = await execute(kind, {
          args: ["--rows", "failed", "--run", IDS.runId],
          override({ name }, ok) {
            if (name === "version") return fault(ok.json.result);
          },
        });
        expectReadRefusal(done, VERSION_PATH, why);
      });

      it("accepts an uppercase version id and the maximum allowed history trial", async () => {
        const done = await execute(kind, {
          args: ["--rows", "failed", "--run", IDS.runId],
          override({ name }, ok) {
            if (name === "version") {
              const page = ok.json.result;
              return reply({
                ...page,
                version: { ...page.version, id: uuid("04").toUpperCase() },
              });
            }
            if (name === "history")
              return historyPage([
                ...history,
                { ...item(1, "completed"), trial_number: 2147483647 },
              ]);
          },
        });
        expectOnlyRow(done, 0);
      });

      it.each([
        ["another run's id", uuid("09")],
        ["no run id", undefined],
      ])(
        "refuses failed history with %s on the right URL",
        async (_, runId) => {
          const done = await execute(kind, {
            args: ["--rows", "failed", "--run", IDS.runId],
            override({ name }) {
              if (name === "history")
                return reply({
                  run_id: runId,
                  items: history,
                  has_more: false,
                });
            },
          });
          expectReadRefusal(done, HISTORY_PATH, runBinding);
        },
      );

      it.each([
        ["a boolean trial", { trial_number: true }, trialShape],
        ["a fractional trial", { trial_number: 1.5 }, trialShape],
        ["a missing trial", { trial_number: undefined }, trialShape],
        ["an unknown status", { status: "unknown" }, statusShape],
      ])("refuses a history entry with %s", async (_, patch, why) => {
        const done = await execute(kind, {
          args: ["--rows", "failed", "--run", IDS.runId],
          override({ name }) {
            if (name === "history")
              return historyPage([{ ...history[0], ...patch }]);
          },
        });
        expectReadRefusal(done, HISTORY_PATH, why);
      });

      it("refuses a decimal trial token rounded to an integer", async () => {
        const done = await execute(kind, {
          args: ["--rows", "failed", "--run", IDS.runId],
          override({ name }) {
            if (name === "history") {
              return {
                status: 200,
                raw: JSON.stringify(historyPage(history).json).replace(
                  '"trial_number":1',
                  '"trial_number":1.0000000000000001',
                ),
              };
            }
          },
        });
        expectReadRefusal(done, HISTORY_PATH, trialShape);
      });

      it("retries only the failed row found on later valid pages", async () => {
        const done = await execute(kind, {
          args: ["--rows", "failed", "--run", IDS.runId],
          override(call, ok) {
            const first = onFirstPage(call);
            if (call.name === "version") {
              const page = ok.json.result;
              return reply({
                ...page,
                items: first ? page.items.slice(1) : page.items.slice(0, 1),
                has_more: first,
              });
            }
            if (call.name === "history")
              return first
                ? historyPage([item(1, "completed"), item(2, "skipped")], true)
                : historyPage(history, false, IDS.runId.toUpperCase());
          },
        });
        expectOnlyRow(done, 0);
        expect(offsets(done, "version")).toEqual(["0", "500"]);
        expect(offsets(done, "history")).toEqual(["0", "500"]);
      });

      it("runs only the new row when pending and running history are valid", async () => {
        const done = await execute(kind, {
          args: ["--rows", "new", "--run", IDS.runId],
          override({ name }) {
            if (name === "history")
              return historyPage([item(0, "pending"), item(1, "running")]);
          },
        });
        expectOnlyRow(done, 2);
      });
    });
  }
});
