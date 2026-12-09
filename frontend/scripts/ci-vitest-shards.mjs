/* eslint-env node */
// CI Vitest shards. As a Vitest reporter it records what one shard ran: every
// file and every test with its state. As a script, `check` proves the shards
// together ran each discovered test file exactly once and every test passed
// or was skipped, and prints the per-shard test counts and their sum.
import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const read = (file) => JSON.parse(readFileSync(file, "utf8"));
const write = (file, value) => writeFileSync(file, JSON.stringify(value));

// Vitest 3's reporter API gives stable test IDs, also for parameterized or
// identically named cases. The report does not set the exit code.
function measure(module) {
  return {
    file: path.relative(process.cwd(), module.moduleId),
    state: module.state(),
    cases: [...module.children.allTests()].map((test) => [
      test.id,
      test.fullName,
      test.options.mode,
      test.result().state,
    ]),
  };
}

export default class InventoryReporter {
  onInit(ctx) {
    this.shard = ctx.config.shard;
  }

  onTestRunEnd(modules, errors, reason) {
    write(process.env.CI_VITEST_INVENTORY, {
      shard: this.shard ? [this.shard.index, this.shard.count] : [1, 1],
      root: process.cwd(),
      reason,
      errors: errors.map((error) => String(error?.message ?? error)),
      modules: modules.map(measure),
    });
  }
}

// `vitest list --filesOnly --json` lists absolute paths; the inventory keeps
// paths relative to the directory vitest ran in (its root).
function discovered(list, root) {
  assert(Array.isArray(list) && list.length > 0, "empty test file discovery");
  return list.map((item) => {
    const file = typeof item === "string" ? item : item?.file;
    assert(
      typeof file === "string" && file,
      `invalid discovery entry: ${JSON.stringify(item)}`,
    );
    const name = path.isAbsolute(file) ? path.relative(root, file) : file;
    assert(
      !name.startsWith("../"),
      `discovered file outside the root: ${file}`,
    );
    return name;
  });
}

// The one error outside a test a shard may end with: with coverage on, vitest
// converts the coverage on its main thread after the last test, and a worker
// call that waits past 60 seconds times out although every test passed.
const RPC_TIMEOUT = /^\[vitest-worker\]: Timeout calling "[A-Za-z]+"$/;

// Each leg is { discovery, inventory }: one shard's unsharded file list and
// the report of what it ran. Returns the summary lines.
export function check(legs) {
  assert(legs.length > 0, "no shard reports");
  const count = legs[0].inventory.shard?.[1];
  assert(
    Number.isInteger(count) && count >= 1,
    "shard report has no shard count",
  );
  const seen = new Map();
  for (const { inventory } of legs) {
    const [index, total] = inventory.shard ?? [];
    assert.equal(
      total,
      count,
      `shard ${index} reports ${total} shards, expected ${count}`,
    );
    assert(
      Number.isInteger(index) && index >= 1 && index <= count,
      `invalid shard index: ${index}`,
    );
    assert(!seen.has(index), `shard ${index} reported twice`);
    seen.set(index, inventory);
  }
  const missing = Array.from({ length: count }, (_, i) => i + 1).filter(
    (i) => !seen.has(i),
  );
  assert.deepEqual(missing, [], `missing shard reports: ${missing.join(", ")}`);

  const expected = discovered(legs[0].discovery, legs[0].inventory.root).sort();
  for (const { discovery, inventory } of legs) {
    assert.deepEqual(
      discovered(discovery, inventory.root).sort(),
      expected,
      `shard ${inventory.shard[0]} discovered a different file list`,
    );
  }

  const owner = new Map();
  const lines = [];
  const counts = [];
  for (const index of [...seen.keys()].sort((a, b) => a - b)) {
    const inventory = seen.get(index);
    assert.equal(
      inventory.reason,
      "passed",
      `shard ${index} ended ${inventory.reason}`,
    );
    assert(Array.isArray(inventory.errors), `shard ${index} has no error list`);
    const unexpected = inventory.errors.filter((m) => !RPC_TIMEOUT.test(m));
    assert.deepEqual(
      unexpected,
      [],
      `shard ${index} ended with errors outside a test`,
    );
    let tests = 0;
    for (const { file, state, cases } of inventory.modules) {
      assert(
        !owner.has(file),
        `${file} ran in shards ${owner.get(file)} and ${index}`,
      );
      owner.set(file, index);
      assert(
        ["passed", "skipped"].includes(state),
        `${file}: ${state} in shard ${index}`,
      );
      const ids = new Set();
      for (const [id, title, , result] of cases) {
        assert(
          typeof id === "string" &&
            id &&
            !ids.has(id) &&
            typeof title === "string",
          `invalid or duplicate test ID: ${file}: ${id}`,
        );
        ids.add(id);
        assert(
          ["passed", "skipped"].includes(result),
          `${file} > ${title}: ${result} in shard ${index}`,
        );
      }
      tests += cases.length;
    }
    assert(tests > 0, `shard ${index} ran no tests`);
    counts.push(tests);
    lines.push(
      `- Shard ${index}/${count}: ${inventory.modules.length} files, ${tests} tests` +
        (inventory.errors.length
          ? ` (${inventory.errors.length} worker RPC timeouts after the tests)`
          : ""),
    );
  }
  const listed = new Set(expected);
  assert.deepEqual(
    expected.filter((file) => !owner.has(file)),
    [],
    "discovered test files that no shard ran",
  );
  assert.deepEqual(
    [...owner.keys()].filter((file) => !listed.has(file)),
    [],
    "shards ran files the discovery did not list",
  );
  const sum = counts.reduce((a, b) => a + b, 0);
  lines.push(
    `- Total: ${expected.length} of ${expected.length} discovered files ran once; ${sum} tests (${counts.join(" + ")})`,
  );
  return lines;
}

function selfTest() {
  const root = "/runner/frontend";
  const file = (name) => path.join(root, name);
  const ok = (name, ...results) => ({
    file: name,
    state: "passed",
    cases: results.map((r, i) => [`${name}_${i}`, `case ${i}`, "run", r]),
  });
  const leg = (index, count, modules, overrides = {}) => ({
    discovery: [
      { file: file("a.test.js") },
      { file: file("b.test.js") },
      { file: file("c.test.js") },
    ],
    inventory: {
      shard: [index, count],
      root,
      reason: "passed",
      errors: [],
      modules,
      ...overrides,
    },
  });
  const good = () => [
    leg(1, 2, [ok("a.test.js", "passed", "skipped")]),
    leg(2, 2, [ok("b.test.js", "passed"), ok("c.test.js", "passed")]),
  ];

  const lines = check(good());
  assert.match(
    lines.at(-1),
    /3 of 3 discovered files ran once; 4 tests \(2 \+ 2\)$/,
  );
  // The coverage RPC timeout is reported, not fatal; any other error fails.
  const timeout = '[vitest-worker]: Timeout calling "onTaskUpdate"';
  assert.match(
    check([
      leg(1, 2, good()[0].inventory.modules, { errors: [timeout, timeout] }),
      good()[1],
    ])[0],
    /2 worker RPC timeouts/,
  );
  assert.throws(
    () =>
      check([
        leg(1, 2, good()[0].inventory.modules, {
          errors: [timeout, "Unhandled Rejection: boom"],
        }),
        good()[1],
      ]),
    /errors outside a test/,
  );

  const [one, two] = good();
  assert.throws(() => check([one]), /missing shard reports: 2/);
  assert.throws(() => check([one, one]), /shard 1 reported twice/);
  assert.throws(
    () => check([one, leg(2, 3, two.inventory.modules)]),
    /expected 2/,
  );
  assert.throws(
    () => check([one, leg(2, 2, [ok("b.test.js", "passed")])]),
    /no shard ran/,
  );
  assert.throws(
    () =>
      check([
        one,
        leg(2, 2, [...two.inventory.modules, ok("a.test.js", "passed")]),
      ]),
    /ran in shards 1 and 2/,
  );
  assert.throws(
    () =>
      check([
        one,
        leg(2, 2, [...two.inventory.modules, ok("d.test.js", "passed")]),
      ]),
    /did not list/,
  );
  assert.throws(
    () => check([one, { ...two, discovery: two.discovery.slice(1) }]),
    /different file list/,
  );
  assert.throws(
    () =>
      check([
        one,
        leg(2, 2, [ok("b.test.js", "failed"), ok("c.test.js", "passed")]),
      ]),
    /failed in shard 2/,
  );
  assert.throws(
    () =>
      check([
        one,
        leg(2, 2, [
          { ...ok("b.test.js"), state: "failed" },
          ok("c.test.js", "passed"),
        ]),
      ]),
    /b.test.js: failed/,
  );
  assert.throws(
    () =>
      check([one, leg(2, 2, two.inventory.modules, { reason: "interrupted" })]),
    /ended interrupted/,
  );
  assert.throws(
    () => check([leg(1, 2, [ok("a.test.js")]), two]),
    /shard 1 ran no tests/,
  );
  assert.throws(
    () =>
      check([
        one,
        leg(
          2,
          2,
          [ok("b.test.js", "passed", "passed"), ok("c.test.js", "passed")].map(
            (m) => ({ ...m, cases: [m.cases[0], m.cases[0]] }),
          ),
        ),
      ]),
    /duplicate test ID/,
  );
  assert.throws(
    () => check([{ ...one, discovery: [] }, two]),
    /empty test file discovery/,
  );
  assert.throws(
    () => check([{ ...one, discovery: ["/elsewhere/a.test.js"] }, two]),
    /outside the root/,
  );
}

if (
  import.meta.url === (process.argv[1] && pathToFileURL(process.argv[1]).href)
) {
  const [, , command, ...dirs] = process.argv;
  if (command === "self-test" && dirs.length === 0) selfTest();
  else if (command === "check" && dirs.length > 0) {
    const legs = dirs.map((dir) => ({
      discovery: read(path.join(dir, "discovery.json")),
      inventory: read(path.join(dir, "inventory.json")),
    }));
    process.stdout.write(`${check(legs).join("\n")}\n`);
  } else throw new Error("Expected self-test | check SHARD_DIR...");
}
