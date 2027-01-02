/* eslint-env node */
// CI Vitest shards. As a Vitest reporter it records what one shard ran: every
// file and every test with its state, and each file's time. As a script,
// `check` proves the shards together ran each discovered test file exactly
// once and every test passed or was skipped, and prints the per-shard test
// counts, times and their sum; `durations` writes the recorded file times.
// `partition` is the duration split the Vitest sequencer in vitest.config.js
// uses. Node built-ins only: vitest-count runs this without `yarn install`.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const read = (file) => JSON.parse(readFileSync(file, "utf8"));
const write = (file, value) => writeFileSync(file, JSON.stringify(value));

// Seconds per test file, keyed by its path relative to frontend/. Refresh it
// from the `vitest-durations` artifact of a recent merge-group run (coverage
// off, as on pull requests; see the vitest-count job).
export const DURATIONS_FILE = fileURLToPath(
  new URL("../.vitest-durations.json", import.meta.url),
);

// Where the sequencer records the digest it split by, for the reporter: the
// config is bundled apart from this module, so they share only globals.
export const SPLIT_BY = Symbol.for("ci-vitest-shards.split-by");

// The recorded file times and their digest, or null when the file is missing
// or not a map of file to seconds: then every shard splits by count.
export function readDurations(file = DURATIONS_FILE) {
  let text;
  try {
    text = readFileSync(file, "utf8");
  } catch {
    return null;
  }
  let times;
  try {
    times = JSON.parse(text);
  } catch {
    return null;
  }
  if (
    !times ||
    typeof times !== "object" ||
    Array.isArray(times) ||
    !Object.values(times).every((s) => Number.isFinite(s) && s >= 0)
  ) {
    return null;
  }
  return {
    times,
    digest: createHash("sha256").update(text).digest("hex").slice(0, 16),
  };
}

// Longest first, each file to the least loaded shard (ties: the lower shard).
// A file with no recorded time counts as the median recorded one; with no
// times at all every file weighs the same, which splits by count. Every shard
// computes the same answer from the same file list and times. Returns the
// 1-based shard of each file, in the order given.
export function partition(files, times, count) {
  const known = files
    .map((file) => times[file])
    .filter((s) => s !== undefined)
    .sort((a, b) => a - b);
  const fallback = known.length ? known[Math.floor(known.length / 2)] : 1;
  const order = files
    .map((file, at) => ({ file, at, weight: times[file] ?? fallback }))
    .sort(
      (a, b) =>
        b.weight - a.weight || (a.file < b.file ? -1 : a.file > b.file ? 1 : 0),
    );
  const load = new Array(count).fill(0);
  const shard = new Array(files.length);
  for (const { at, weight } of order) {
    let least = 0;
    for (let i = 1; i < count; i++) if (load[i] < load[least]) least = i;
    load[least] += weight;
    shard[at] = least + 1;
  }
  return shard;
}

// A file's time on its worker: environment, prepare, collect, setup, tests.
function seconds(module) {
  const d = module.diagnostic();
  const ms =
    d.environmentSetupDuration +
    d.prepareDuration +
    d.collectDuration +
    d.setupDuration +
    d.duration;
  return Math.round(ms / 100) / 10;
}

// Vitest 3's reporter API gives stable test IDs, also for parameterized or
// identically named cases. The report does not set the exit code.
function measure(module) {
  return {
    file: path.relative(process.cwd(), module.moduleId),
    seconds: seconds(module),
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
      // The times the sequencer split by (null: by count), as it recorded
      // them; check requires every shard to agree.
      durations: globalThis[SPLIT_BY] ?? null,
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
    assert.equal(
      inventory.durations,
      legs[0].inventory.durations,
      `shard ${index} split by other file times than shard ${legs[0].inventory.shard?.[0]}`,
    );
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
  const times = [];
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
    let time = 0;
    for (const { file, state, cases, seconds = 0 } of inventory.modules) {
      time += seconds;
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
    times.push(time);
    lines.push(
      `- Shard ${index}/${count}: ${inventory.modules.length} files, ${tests} tests, ${Math.round(time)} s of file time` +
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
  const mean = times.reduce((a, b) => a + b, 0) / times.length;
  lines.push(
    `- File time per shard: max ${Math.round(Math.max(...times))} s, mean ${Math.round(mean)} s; split by ` +
      (legs[0].inventory.durations
        ? `recorded file times ${legs[0].inventory.durations}`
        : "file count (no recorded file times)"),
  );
  return lines;
}

const ATTEMPT_DIR = /^vitest-inventory-(\d+)-a(\d+)$/;

// When failed shards are re-run in a later workflow attempt, download-artifact
// fetches both the earlier failed attempt's inventory and the new attempt's
// inventory. Keep only the highest run_attempt per shard while leaving
// non-attempt-qualified or same-attempt duplicates intact so check() fails closed.
export function selectLatestAttempts(dirs) {
  const best = new Map();
  const parsed = dirs.map((dir) => {
    const m = ATTEMPT_DIR.exec(path.basename(dir));
    if (!m) return { dir, shard: null, attempt: null };
    const shard = Number(m[1]);
    const attempt = Number(m[2]);
    const prev = best.get(shard);
    if (prev === undefined || attempt > prev) best.set(shard, attempt);
    return { dir, shard, attempt };
  });
  return parsed
    .filter(({ shard, attempt }) => shard === null || attempt === best.get(shard))
    .map(({ dir }) => dir);
}

// The recorded time of every file the shards ran, keyed and sorted by path.
export function durations(legs) {
  const times = {};
  for (const { inventory } of legs) {
    for (const { file, seconds } of inventory.modules) {
      assert(Number.isFinite(seconds), `${file}: no recorded time`);
      times[file] = seconds;
    }
  }
  return Object.fromEntries(
    Object.keys(times)
      .sort()
      .map((file) => [file, times[file]]),
  );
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
    lines.at(-2),
    /3 of 3 discovered files ran once; 4 tests \(2 \+ 2\)$/,
  );
  assert.match(lines.at(-1), /max 0 s, mean 0 s; split by file count/);

  // Recorded times: per-shard sums, the digest in the summary, and the
  // durations map. Every shard must have split by the same times.
  const timed = (leg, seconds) => ({
    ...leg,
    inventory: {
      ...leg.inventory,
      durations: "abc",
      modules: leg.inventory.modules.map((m) => ({ ...m, seconds })),
    },
  });
  const [t1, t2] = [timed(good()[0], 6), timed(good()[1], 1.5)];
  const timedLines = check([t1, t2]);
  assert.match(timedLines[0], /1 files, 2 tests, 6 s of file time$/);
  assert.match(timedLines[1], /2 files, 2 tests, 3 s of file time$/);
  assert.match(
    timedLines.at(-1),
    /max 6 s, mean 5 s; split by recorded file times abc$/,
  );
  assert.deepEqual(Object.entries(durations([t2, t1])), [
    ["a.test.js", 6],
    ["b.test.js", 1.5],
    ["c.test.js", 1.5],
  ]);
  assert.throws(() => check([t1, good()[1]]), /other file times/);
  assert.throws(() => durations(good()), /a.test.js: no recorded time/);

  // The split: longest first onto the least loaded shard, path then lower
  // shard on ties, the median for an unknown file, count with no times.
  assert.deepEqual(
    partition(["a", "b", "c", "d"], { a: 10, b: 1, c: 4, d: 5 }, 2),
    [1, 2, 2, 2],
  );
  assert.deepEqual(partition(["d", "c", "b", "a"], {}, 2), [2, 1, 2, 1]);
  assert.deepEqual(partition(["a", "b", "new"], { a: 3, b: 1 }, 2), [1, 1, 2]);
  const many = Array.from({ length: 23 }, (_, i) => `f${i}`);
  const split = partition(many, {}, 6);
  for (let s = 1; s <= 6; s++) {
    const n = split.filter((x) => x === s).length;
    assert(n === 3 || n === 4, `count split gives shard ${s} ${n} files`);
  }

  // A missing or malformed file means no times; a good one has a digest.
  const dir = mkdtempSync(path.join(tmpdir(), "vitest-durations-"));
  try {
    const at = (name, text) => {
      const file = path.join(dir, name);
      writeFileSync(file, text);
      return file;
    };
    assert.equal(readDurations(path.join(dir, "missing.json")), null);
    assert.equal(readDurations(at("bad.json", "{")), null);
    assert.equal(readDurations(at("list.json", "[1]")), null);
    assert.equal(readDurations(at("neg.json", '{"a": -1}')), null);
    const parsed = readDurations(at("good.json", '{"a": 1.5}'));
    assert.deepEqual(parsed.times, { a: 1.5 });
    assert.match(parsed.digest, /^[0-9a-f]{16}$/);
  } finally {
    rmSync(dir, { recursive: true });
  }
  // The committed file, when present, must be readable.
  if (existsSync(DURATIONS_FILE)) assert(readDurations(), DURATIONS_FILE);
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

  // Re-run attempt selection: higher numeric attempt wins per shard while
  // earlier passing shards are preserved and same-attempt duplicates remain.
  assert.deepEqual(
    selectLatestAttempts([
      "/tmp/vitest/vitest-inventory-1-a1",
      "/tmp/vitest/vitest-inventory-2-a1",
      "/tmp/vitest/vitest-inventory-2-a2",
      "/tmp/vitest/vitest-inventory-2-a10",
    ]),
    [
      "/tmp/vitest/vitest-inventory-1-a1",
      "/tmp/vitest/vitest-inventory-2-a10",
    ],
  );
  assert.deepEqual(
    selectLatestAttempts([
      "/tmp/vitest/vitest-inventory-1-a1",
      "/tmp/other/vitest-inventory-1-a1",
    ]),
    [
      "/tmp/vitest/vitest-inventory-1-a1",
      "/tmp/other/vitest-inventory-1-a1",
    ],
  );
}

if (
  import.meta.url === (process.argv[1] && pathToFileURL(process.argv[1]).href)
) {
  const [, , command, ...args] = process.argv;
  const legsOf = (dirs) =>
    selectLatestAttempts(dirs).map((dir) => ({
      discovery: read(path.join(dir, "discovery.json")),
      inventory: read(path.join(dir, "inventory.json")),
    }));
  if (command === "self-test" && args.length === 0) selfTest();
  else if (command === "check" && args.length > 0) {
    process.stdout.write(`${check(legsOf(args)).join("\n")}\n`);
  } else if (command === "durations" && args.length > 1) {
    const [out, ...dirs] = args;
    writeFileSync(out, `${JSON.stringify(durations(legsOf(dirs)), null, 1)}\n`);
  } else {
    throw new Error(
      "Expected self-test | check SHARD_DIR... | durations OUT SHARD_DIR...",
    );
  }
}
