import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { duplicateFlowIds, flowIdsAndAreas } from "./flow-ids.mjs";

test("reads flow ids and areas from annotation literals", () => {
  const text = `test('OBS-E2E-001: x', { annotation: flowAnnotation({ id: 'OBS-E2E-001', area: "observe" }) });`;
  assert.deepEqual(flowIdsAndAreas([text]), {
    ids: ["OBS-E2E-001"],
    areas: ["observe"],
  });
});

test("reads ids from a table that builds several flows", () => {
  const text = `for (const [entry, id] of [['dataset', 'DATA-E2E-003'], ['experiment', 'DATA-E2E-004']] as const) {}`;
  assert.deepEqual(flowIdsAndAreas([text]).ids, [
    "DATA-E2E-003",
    "DATA-E2E-004",
  ]);
});

test("ignores an id mentioned in prose or a comment", () => {
  assert.deepEqual(
    flowIdsAndAreas(["// same setup as OBS-E2E-007, see its spec"]).ids,
    [],
  );
});

const annotated = (id) =>
  `test('${id}: x', { annotation: flowAnnotation({ id: '${id}', area: "simulate" }) });`;

test("two spec files claiming one flow id are a duplicate", () => {
  assert.deepEqual(
    duplicateFlowIds([
      ["flows/simulate/agent-connections-tab.spec.ts", annotated("SIM-E2E-068")],
      ["flows/simulate/run-all-but-unticked.spec.ts", annotated("SIM-E2E-068")],
      ["flows/simulate/public-benchmarks.spec.ts", annotated("SIM-E2E-067")],
    ]),
    [
      [
        "SIM-E2E-068",
        [
          "flows/simulate/agent-connections-tab.spec.ts",
          "flows/simulate/run-all-but-unticked.spec.ts",
        ],
      ],
    ],
  );
});

test("a flow id mentioned elsewhere, or repeated in its own spec, claims nothing new", () => {
  assert.deepEqual(
    duplicateFlowIds([
      ["flows/a.spec.ts", `${annotated("OBS-E2E-001")}\n// id: 'OBS-E2E-001' again`],
      ["flows/b.spec.ts", `const same = ['OBS-E2E-001'];\n${annotated("OBS-E2E-002")}`],
      ["flows/c.spec.ts", `for (const [entry, id] of [['dataset', 'DATA-E2E-003']]) {}`],
    ]),
    [],
  );
});

test("the --duplicates mode exits 1 on a clash and 0 without one", () => {
  const script = fileURLToPath(new URL("./flow-ids.mjs", import.meta.url));
  const root = mkdtempSync(path.join(os.tmpdir(), "flow-ids-"));
  try {
    mkdirSync(path.join(root, "flows/simulate"), { recursive: true });
    const spec = (name, id) =>
      writeFileSync(path.join(root, "flows/simulate", name), annotated(id));
    spec("one.spec.ts", "SIM-E2E-068");
    spec("two.spec.ts", "SIM-E2E-069");
    const run = () =>
      execFileSync(process.execPath, [script, "--duplicates", root], {
        encoding: "utf8",
      });
    assert.match(run(), /one spec file/);
    spec("two.spec.ts", "SIM-E2E-068");
    assert.throws(run, (err) => {
      assert.equal(err.status, 1);
      assert.match(
        err.stdout,
        /SIM-E2E-068 is claimed by flows\/simulate\/one\.spec\.ts and flows\/simulate\/two\.spec\.ts/,
      );
      return true;
    });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("no two specs in this tree claim one flow id", () => {
  // The fixture tests above are the red control; this is the green one, over
  // the real specs, so the planning-job check cannot fail every run once live.
  const script = fileURLToPath(new URL("./flow-ids.mjs", import.meta.url));
  const e2e = fileURLToPath(new URL("..", import.meta.url));
  const out = execFileSync(process.execPath, [script, "--duplicates", e2e], {
    encoding: "utf8",
  });
  assert.match(out, /Every flow id is claimed by one spec file\./);
});
