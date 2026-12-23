import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
  writeSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";
import { parse as parseYaml } from "yaml";
import {
  DB_REUSE_LOADS,
  LAST_SHARD_LOADS,
  SPEC_GLOBS,
  listEntitledErrorFeedSpecs,
  listSkillsCohortOnlySpecs,
  listSpecFiles,
  listStandaloneSkippedSpecs,
  parseShard,
  planShards,
  readDurations,
  shardTestMatch,
  startingLoads,
} from "../lib/shard.ts";
import { grepInvertPattern } from "../lib/quarantine.ts";
import {
  API_ATTEMPT_TIMEOUT_SECONDS,
  API_BACKOFF_CAP_SECONDS,
  API_RETRY_BUDGET_SECONDS,
  API_RETRY_CUTOFF_SECONDS,
  annotation,
  apiBackoff,
  checkParity,
  fileDurations,
  checkStackImages,
  ghDownload,
  ghDownloadAsync,
  ghJson,
  JOBS_PAGE_SIZE,
  mapConcurrent,
  RECEIPT_DOWNLOAD_CONCURRENCY,
  readRuntimeSkips,
  receiptArtifact,
  runAttempt,
  runDate,
  settledListings,
  SETTLE_PAUSES,
  shardAttempts,
  unsettled,
} from "./shard-report.mjs";

const flat = (groups) => groups.flat().sort();

// A suite shaped like the real one: a few long flows, many near-instant harness files.
function suite() {
  const durations = {};
  const files = [];
  for (let i = 0; i < 40; i += 1) {
    files.push(`flows/area/flow-${i}.spec.ts`);
    durations[files.at(-1)] = 20 + ((i * 37) % 400);
  }
  for (let i = 0; i < 90; i += 1) {
    files.push(`harness/unit-${i}.spec.ts`);
    durations[files.at(-1)] = 0.2;
  }
  return { files, durations };
}

test("every spec file lands in exactly one shard, for any shard count", () => {
  const { files, durations } = suite();
  for (const total of [1, 2, 3, 4, 6, 8, 16]) {
    const groups = planShards(files, durations, total);
    assert.equal(groups.length, total);
    assert.deepEqual(flat(groups), [...files].sort(), `${total} shards`);
  }
});

test("the split balances time, not test or file count", () => {
  const { files, durations } = suite();
  const groups = planShards(files, durations, 4);
  const load = groups.map((group) =>
    group.reduce((sum, file) => sum + durations[file], 0),
  );
  const longest = Math.max(...Object.values(durations));
  // Longest-first to the least loaded group never leaves a gap above one file.
  assert.ok(
    Math.max(...load) - Math.min(...load) <= longest,
    JSON.stringify(load),
  );
  // Playwright's count-based --shard would put all 40 flows, and all the time, in the first of 4 shards.
  assert.ok(
    Math.max(...load) < 0.3 * load.reduce((a, b) => a + b, 0),
    JSON.stringify(load),
  );
});

test("the last shard always carries once-per-stack load; restoring runs add shards 2 and 3", () => {
  // Shard 2 still boots from zero; shard 3 compares the dump after its suite;
  // the last shard runs the flow catalog check and Python/TS SDK live suites.
  assert.deepEqual(startingLoads(8, "distributed", "true"), [
    0,
    140,
    195,
    0,
    0,
    0,
    0,
    LAST_SHARD_LOADS.distributed,
  ]);
  for (const restores of ["", "false", "TRUE"])
    assert.deepEqual(startingLoads(8, "distributed", restores), [
      0,
      0,
      0,
      0,
      0,
      0,
      0,
      LAST_SHARD_LOADS.distributed,
    ]);
  // Two shards carry only the last-shard load; DB reuse requires shards 2 and 3.
  assert.deepEqual(startingLoads(2, "distributed", "true"), [
    0,
    LAST_SHARD_LOADS.distributed,
  ]);
  assert.deepEqual(startingLoads(1, "distributed", "true"), [0]);
  assert.deepEqual(startingLoads(6, "standalone", "true"), [
    0,
    165,
    270,
    0,
    0,
    LAST_SHARD_LOADS.standalone,
  ]);
  // A stack without measured loads splits evenly.
  assert.deepEqual(startingLoads(6, "other", "true"), new Array(6).fill(0));
  assert.deepEqual(Object.keys(DB_REUSE_LOADS), ["distributed", "standalone"]);
  assert.deepEqual(Object.keys(LAST_SHARD_LOADS), [
    "distributed",
    "standalone",
  ]);
});

test("whether a run restores is read from the environment unless it is given", () => {
  // Set and cleared here: a leg of a restoring run has it set when these tests run.
  const { E2E_DB_RESTORES } = process.env;
  const nonRestore = [0, 0, 0, 0, 0, 0, 0, LAST_SHARD_LOADS.distributed];
  try {
    process.env.E2E_DB_RESTORES = "true";
    assert.deepEqual(
      startingLoads(8, "distributed"),
      startingLoads(8, "distributed", "true"),
    );
    assert.deepEqual(startingLoads(8, "distributed", "false"), nonRestore);
    process.env.E2E_DB_RESTORES = "false";
    assert.deepEqual(startingLoads(8, "distributed"), nonRestore);
    delete process.env.E2E_DB_RESTORES;
    assert.deepEqual(startingLoads(8, "distributed"), nonRestore);
  } finally {
    if (E2E_DB_RESTORES === undefined) delete process.env.E2E_DB_RESTORES;
    else process.env.E2E_DB_RESTORES = E2E_DB_RESTORES;
  }
});

test("a starting load takes tests off that shard and keeps every file once", () => {
  const { files, durations } = suite();
  const even = planShards(files, durations, 4);
  const starting = [0, 400, 300, 0];
  const loaded = planShards(files, durations, 4, starting);
  assert.deepEqual(flat(loaded), [...files].sort());
  const time = (group) => group.reduce((sum, file) => sum + durations[file], 0);
  assert.ok(time(loaded[1]) < time(even[1]), "shard 2 runs less");
  assert.ok(time(loaded[2]) < time(even[2]), "shard 3 runs less");
  // The legs still end together: load plus tests, within one file.
  const ends = loaded.map((group, index) => time(group) + starting[index]);
  const longest = Math.max(...Object.values(durations));
  assert.ok(
    Math.max(...ends) - Math.min(...ends) <= longest,
    JSON.stringify(ends),
  );
  // No starting load is the even split.
  assert.deepEqual(planShards(files, durations, 4, [0, 0, 0, 0]), even);
});

test("a starting load never leaves a leg of a small suite without a file", () => {
  for (const [stack, total] of [
    ["distributed", 8],
    ["standalone", 6],
  ]) {
    const loads = startingLoads(total, stack, "true");
    for (const count of [total, total + 1, 20, 40]) {
      const files = Array.from(
        { length: count },
        (_, i) => `flows/${String(i).padStart(2, "0")}.spec.ts`,
      );
      const durations = Object.fromEntries(files.map((file) => [file, 10]));
      const groups = planShards(files, durations, total, loads);
      assert.ok(
        groups.every((group) => group.length),
        `${stack} ${count}`,
      );
      assert.deepEqual(flat(groups), files);
      // The same for every leg, whatever the order the files are listed in.
      assert.deepEqual(
        planShards([...files].reverse(), durations, total, loads),
        groups,
      );
    }
    // Fewer files than legs: some leg has none, as without a load.
    assert.ok(
      planShards(["flows/a.spec.ts"], {}, total, loads).some(
        (group) => !group.length,
      ),
    );
  }
});

test("a leg's share carries DB reuse loads only in a run that restores, and always carries the last-shard load", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "shard-"));
  const { E2E_STACK, E2E_DB_RESTORES } = process.env;
  try {
    const { files, durations } = suite();
    for (const file of files) {
      mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
      writeFileSync(path.join(dir, file), "");
    }
    const recorded = path.join(dir, "durations.json");
    writeFileSync(recorded, JSON.stringify(durations));
    const share = (index) => shardTestMatch(`${index}/4`, dir, recorded);
    const legs = [1, 2, 3, 4];
    process.env.E2E_STACK = "distributed";
    process.env.E2E_DB_RESTORES = "true";
    const restoreLoads = startingLoads(4, "distributed", "true");
    assert.deepEqual(
      legs.map(share),
      planShards([...files].sort(), durations, 4, restoreLoads),
    );
    assert.notDeepEqual(
      legs.map(share),
      planShards([...files].sort(), durations, 4),
    );
    process.env.E2E_DB_RESTORES = "false";
    const baseLoads = startingLoads(4, "distributed", "false");
    assert.deepEqual(
      legs.map(share),
      planShards([...files].sort(), durations, 4, baseLoads),
    );
  } finally {
    for (const [name, value] of Object.entries({
      E2E_STACK,
      E2E_DB_RESTORES,
    })) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
    rmSync(dir, { recursive: true, force: true });
  }
});

test("entitled Error Feed specs are excluded and skipped/cohort-only specs carry zero weight", (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "shard-weights-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const {
    E2E_STACK,
    E2E_DB_RESTORES,
    SKILLS_COHORT,
    E2E_INCLUDE_ERROR_FEED_STACK,
  } = process.env;
  t.after(() => {
    for (const [name, value] of Object.entries({
      E2E_STACK,
      E2E_DB_RESTORES,
      SKILLS_COHORT,
      E2E_INCLUDE_ERROR_FEED_STACK,
    })) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });
  const write = (rel, body) => {
    mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
    writeFileSync(path.join(dir, rel), body);
  };
  write("flows/a.spec.ts", "test('ordinary a', () => {});");
  write("flows/b.spec.ts", "test('ordinary b', () => {});");
  write("flows/c.spec.ts", "test('ordinary c', () => {});");
  write(
    "flows/error-feed/entitled.spec.ts",
    "import { test } from '../../lib/error-feed-fixtures';",
  );
  write(
    "flows/error-feed/dist-only.spec.ts",
    "test.skip(process.env.E2E_STACK === 'standalone', 'dist only');",
  );
  write("flows/skills/cohort.spec.ts", "test('SKILLS-E2E-001: x', () => {});");
  write("harness/unit.spec.ts", "test('harness', () => {});");
  write(
    "scripts/skills-coverage.json",
    JSON.stringify({ host: ["SKILLS-E2E-001"] }),
  );
  const recorded = path.join(dir, ".test-durations.json");
  writeFileSync(
    recorded,
    JSON.stringify({
      "flows/a.spec.ts": 100,
      "flows/b.spec.ts": 100,
      "flows/c.spec.ts": 100,
      "flows/error-feed/dist-only.spec.ts": 500,
      "harness/unit.spec.ts": 1,
    }),
  );
  assert.deepEqual(listEntitledErrorFeedSpecs(dir), [
    "flows/error-feed/entitled.spec.ts",
  ]);
  assert.deepEqual(listStandaloneSkippedSpecs(dir), [
    "flows/error-feed/dist-only.spec.ts",
  ]);
  assert.deepEqual(listSkillsCohortOnlySpecs(dir), [
    "flows/skills/cohort.spec.ts",
  ]);

  process.env.E2E_STACK = "standalone";
  process.env.E2E_DB_RESTORES = "false";
  process.env.SKILLS_COHORT = "ordinary";
  delete process.env.E2E_INCLUDE_ERROR_FEED_STACK;
  const shares = [1, 2].map((i) =>
    shardTestMatch(`${i}/2`, dir, recorded, [0, 0]),
  );
  assert.ok(!flat(shares).includes("flows/error-feed/entitled.spec.ts"));
  assert.ok(flat(shares).includes("flows/error-feed/dist-only.spec.ts"));
  assert.ok(flat(shares).includes("flows/skills/cohort.spec.ts"));
  // Because dist-only (500s on dist) and cohort (unrecorded) both weigh 0 here,
  // the three 100s ordinary specs split 2-vs-1 across the two shards rather than
  // dumping all three onto one shard opposite dist-only.
  const ordinaryCounts = shares.map(
    (g) => g.filter((f) => /^flows\/[abc]\.spec\.ts$/.test(f)).length,
  );
  assert.deepEqual(ordinaryCounts.sort(), [1, 2]);
});

test("the plan does not depend on the order the files are listed in", () => {
  const { files, durations } = suite();
  assert.deepEqual(
    planShards([...files].reverse(), durations, 4),
    planShards(files, durations, 4),
  );
});

test("a spec without a recorded duration still runs, weighted as the median file", () => {
  const durations = {
    "flows/a.spec.ts": 100,
    "flows/b.spec.ts": 100,
    "flows/c.spec.ts": 100,
  };
  const groups = planShards(
    [
      "flows/a.spec.ts",
      "flows/b.spec.ts",
      "flows/c.spec.ts",
      "flows/new.spec.ts",
    ],
    durations,
    2,
  );
  assert.deepEqual(
    groups.map((group) => group.length),
    [2, 2],
  );
  assert.deepEqual(
    flat(groups).filter((file) => file === "flows/new.spec.ts"),
    ["flows/new.spec.ts"],
  );
  // No durations at all: still a full partition.
  assert.deepEqual(
    flat(planShards(["flows/a.spec.ts", "flows/b.spec.ts"], {}, 2)),
    ["flows/a.spec.ts", "flows/b.spec.ts"],
  );
});

test("invalid plans and shard specs are refused", () => {
  assert.throws(
    () => planShards(["flows/a.spec.ts", "flows/a.spec.ts"], {}, 2),
    /duplicate/,
  );
  for (const total of [0, -1, 1.5, Number.NaN])
    assert.throws(
      () => planShards(["flows/a.spec.ts"], {}, total),
      /invalid shard count/,
    );
  for (const value of [
    "0/4",
    "5/4",
    "1",
    "1/0",
    "a/b",
    "1/4/2",
    " 1/4",
    "-1/4",
  ])
    assert.throws(() => parseShard(value), /E2E_SHARD/, value);
  assert.deepEqual(parseShard("2/4"), { index: 2, total: 4 });
  assert.equal(parseShard(undefined), undefined);
  assert.equal(parseShard(""), undefined);
});

function checkout(specs, durations) {
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-shard-test-"));
  for (const root of ["flows", "harness"])
    mkdirSync(path.join(dir, root), { recursive: true });
  for (const spec of specs) {
    mkdirSync(path.dirname(path.join(dir, spec)), { recursive: true });
    writeFileSync(path.join(dir, spec), "");
  }
  const durationsFile = path.join(dir, ".test-durations.json");
  if (durations !== undefined)
    writeFileSync(
      durationsFile,
      typeof durations === "string" ? durations : JSON.stringify(durations),
    );
  return { dir, durationsFile };
}

test("E2E_SHARD selects one share of the files on disk and the shares cover all of them", (t) => {
  const specs = [
    "flows/a/one.spec.ts",
    "flows/a/two.spec.ts",
    "flows/b/three.spec.ts",
    "harness/four.spec.ts",
    "harness/deep/five.spec.ts",
  ];
  const { dir, durationsFile } = checkout(
    [
      ...specs,
      "flows/a/helper.ts",
      "harness/notes.md",
      "lib/not-a-root.spec.ts",
    ],
    {
      "flows/a/one.spec.ts": 300,
      "flows/a/two.spec.ts": 5,
      "flows/b/three.spec.ts": 5,
      "harness/four.spec.ts": 5,
    },
  );
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  assert.deepEqual(listSpecFiles(dir), [...specs].sort());
  const shares = [1, 2, 3].map((index) =>
    shardTestMatch(`${index}/3`, dir, durationsFile),
  );
  assert.deepEqual(flat(shares), [...specs].sort());
  assert.deepEqual(
    shares[0],
    ["flows/a/one.spec.ts"],
    "the long file fills a shard by itself",
  );
  // Not sharded: Playwright keeps its own globs.
  assert.equal(shardTestMatch(undefined, dir, durationsFile), undefined);
  assert.equal(shardTestMatch("1/1", dir, durationsFile), undefined);
});

test("a shard that cannot be planned fails instead of running nothing", (t) => {
  const { dir, durationsFile } = checkout(
    ["flows/a.spec.ts", "harness/b.spec.ts"],
    {},
  );
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  assert.throws(
    () => shardTestMatch("3/3", dir, durationsFile),
    /has no spec files/,
  );
  assert.throws(
    () => shardTestMatch("1/2", dir, path.join(dir, "missing.json")),
    /ENOENT/,
  );
  const broken = checkout(["flows/a.spec.ts", "harness/b.spec.ts"], "[1, 2]");
  t.after(() => rmSync(broken.dir, { recursive: true, force: true }));
  assert.throws(
    () => shardTestMatch("1/2", broken.dir, broken.durationsFile),
    /must be an object/,
  );
  const glob = checkout(["flows/a[1].spec.ts", "harness/b.spec.ts"], {});
  t.after(() => rmSync(glob.dir, { recursive: true, force: true }));
  assert.throws(
    () => shardTestMatch("1/2", glob.dir, glob.durationsFile),
    /glob character/,
  );
});

test("the committed durations split the real spec files into CI shards of similar time", () => {
  const files = listSpecFiles();
  const durations = readDurations();
  const workflow = parseYaml(
    readFileSync(
      new URL("../../.github/workflows/e2e-ci.yml", import.meta.url),
      "utf8",
    ),
  );
  for (const name of ["E2E_SHARDS", "E2E_STANDALONE_SHARDS"]) {
    const total = Number(workflow.env[name]);
    assert.ok(
      Number.isInteger(total) && total >= 2,
      `${name}=${workflow.env[name]}`,
    );
    const groups = planShards(files, durations, total);
    assert.deepEqual(flat(groups), files);
    assert.ok(groups.every((group) => group.length > 0));
  }
  for (const [file, seconds] of Object.entries(durations))
    assert.ok(Number.isFinite(seconds) && seconds >= 0, file);
  assert.deepEqual(SPEC_GLOBS, ["flows/**/*.spec.ts", "harness/**/*.spec.ts"]);
});

test("the README states the shard counts the workflow sets", () => {
  const workflow = parseYaml(
    readFileSync(
      new URL("../../.github/workflows/e2e-ci.yml", import.meta.url),
      "utf8",
    ),
  );
  const readme = readFileSync(
    new URL("../README.md", import.meta.url),
    "utf8",
  ).replace(/\s+/g, " ");
  for (const name of ["E2E_SHARDS", "E2E_STANDALONE_SHARDS"]) {
    const stated = readme.match(
      new RegExp("`" + name + "`[^,;]*?, currently (\\d+)"),
    );
    assert.ok(stated, `README names ${name} with its current count`);
    assert.equal(stated[1], workflow.env[name], name);
  }
});

// --- parity ---------------------------------------------------------------

const spec = (file, line, title, results) => ({
  title,
  file,
  line,
  column: 1,
  tests: [
    { results: results.map((duration) => ({ status: "passed", duration })) },
  ],
});
const report = (...specs) => ({
  suites: [
    {
      title: "root",
      specs: specs.slice(0, 1),
      suites: [{ title: "nested", specs: specs.slice(1) }],
    },
  ],
});
const FILES = ["flows/a.spec.ts", "flows/b.spec.ts"];
const listed = report(
  spec("flows/a.spec.ts", 3, "one", []),
  spec("flows/a.spec.ts", 9, "two", []),
  spec("flows/b.spec.ts", 3, "one", []),
);

test("parity passes only when every listed test has exactly one result", () => {
  const merged = report(
    spec("flows/a.spec.ts", 3, "one", [1500]),
    spec("flows/a.spec.ts", 9, "two", [0]),
    spec("flows/b.spec.ts", 3, "one", [2500]),
  );
  const result = checkParity(listed, merged, FILES);
  assert.equal(result.ok, true);
  assert.deepEqual([result.listed, result.reported, result.files], [3, 3, 2]);
  assert.deepEqual(fileDurations(merged), {
    "flows/a.spec.ts": 1.5,
    "flows/b.spec.ts": 2.5,
  });
});

test("each shard's receipts come from the attempt that ran it", () => {
  // A copy of an unre-run shard keeps the original start and end times.
  const job = (i, attempt, ran = attempt) => ({
    name: `e2e (distributed, ${i}/3)`,
    run_attempt: attempt,
    started_at: `2026-11-22T0${ran}:00:00Z`,
    completed_at: `2026-11-22T0${ran}:30:00Z`,
  });
  const first = [job(1, 1), job(2, 1), job(3, 1)];
  assert.deepEqual(shardAttempts("distributed", 3, first), [1, 1, 1]);
  // Re-run failed jobs re-ran only shard 2: its receipts are from attempt 2,
  // the others' from attempt 1 (as on run 45013774687).
  const rerun = [...first, job(1, 2, 1), job(2, 2), job(3, 2, 1)];
  assert.deepEqual(shardAttempts("distributed", 3, rerun), [1, 2, 1]);
  // A third attempt that re-ran only the report job copies all of them.
  const again = [...rerun, job(1, 3, 1), job(2, 3, 2), job(3, 3, 1)];
  assert.deepEqual(shardAttempts("distributed", 3, again), [1, 2, 1]);
  // Re-run all jobs: every shard ran at attempt 2.
  const all = [...first, job(1, 2), job(2, 2), job(3, 2)];
  assert.deepEqual(shardAttempts("distributed", 3, all), [2, 2, 2]);
  // Fails closed.
  assert.throws(
    () => shardAttempts("distributed", 3, first.slice(0, 2)),
    /missing/,
  );
  const unfinished = { ...job(2, 2), completed_at: null };
  assert.throws(
    () => shardAttempts("distributed", 3, [...first, unfinished]),
    /missing/,
  );
  assert.throws(
    () => shardAttempts("distributed", 3, [...first, job(2, 1)]),
    /repeated/,
  );
  // A copy at attempt 3 of a job last run at attempt 1, with no attempt-2 copy.
  assert.throws(
    () => shardAttempts("distributed", 3, [...first, job(2, 3, 1)]),
    /inconsistent/,
  );
});

test("a caller's prefix names the shard jobs; without one today's names hold", () => {
  const job = (name, attempt = 1) => ({
    name,
    run_attempt: attempt,
    started_at: "2026-11-23T01:00:00Z",
    completed_at: "2026-11-23T01:30:00Z",
  });
  const called = [1, 2].map((i) =>
    job(`retarget-e2e / e2e (distributed, ${i}/2)`),
  );
  assert.deepEqual(
    shardAttempts("distributed", 2, called, "retarget-e2e / "),
    [1, 1],
  );
  // Unprefixed lookups do not see a caller's jobs, and the reverse.
  assert.throws(
    () => shardAttempts("distributed", 2, called),
    /missing producer/,
  );
  const direct = [1, 2].map((i) => job(`e2e (distributed, ${i}/2)`));
  assert.deepEqual(shardAttempts("distributed", 2, direct), [1, 1]);
  assert.throws(
    () => shardAttempts("distributed", 2, direct, "retarget-e2e / "),
    /missing producer/,
  );
  for (const bad of ["retarget-e2e", " / ", "a / b / ", "x/ "])
    assert.throws(
      () => shardAttempts("distributed", 2, called, bad),
      /invalid job prefix/,
      bad,
    );
  // The report job passes the input through; empty unless a caller set it.
  const report = workflow().jobs.report;
  assert.equal(report.env.E2E_JOB_PREFIX, "${{ inputs.job_prefix }}");
  assert.equal(workflow().on.workflow_call.inputs.job_prefix.default, "");
});

// Run 45334240608: a paginated read came back cut short ("unexpected end of
// JSON input") and the verdict failed with every shard green.
const CUT = "unexpected end of JSON input";
const BAD_GATEWAY = [1, "", "gh: HTTP 502: Bad Gateway"];
// gh hung past the attempt timeout: spawnSync killed it.
const HANG = "hang";
// Every pause of one read whose tries all fail at once: 300 s in all.
const FULL = [2, 4, 8, 16, ...Array(9).fill(30)].map((s) => s * 1000);
// A monotonic clock that moves only when slept on, or when a try runs.
const fakeClock = () => {
  const clock = { at: 0, sleeps: [], warnings: [] };
  clock.now = () => clock.at;
  clock.sleep = (ms) => {
    clock.sleeps.push(ms);
    clock.at += ms;
  };
  clock.log = (line) => clock.warnings.push(line);
  return clock;
};
// A try past the results throws a TypeError: the retries must have ended.
const fakeGh = (...results) => {
  let clock = null;
  let took = 0;
  if (results.at(-1)?.clock) ({ clock, took = 0 } = results.pop());
  const calls = [];
  const run = (command, args, options) => {
    calls.push([command, ...args]);
    assert.equal(options.timeout, 60_000);
    const next = results.shift();
    if (next === HANG) {
      if (clock) clock.at += options.timeout;
      const error = Object.assign(new Error("spawnSync gh ETIMEDOUT"), {
        code: "ETIMEDOUT",
      });
      return {
        status: null,
        signal: "SIGTERM",
        error,
        stdout: null,
        stderr: "",
      };
    }
    if (clock) clock.at += took;
    const [status, out, err] = next;
    if (options.stdio && out) writeSync(options.stdio[1], out);
    return { status, stdout: options.stdio ? null : out, stderr: err };
  };
  return { run, calls };
};
const quiet = (clock) => ({
  sleep: clock.sleep,
  now: clock.now,
  log: clock.log,
});

test("an API read cut short or failing for a moment is read again from scratch", () => {
  const clock = fakeClock();
  const { run, calls } = fakeGh(
    [1, "", CUT],
    [0, '[{"jobs": [1,', ""],
    [0, '[{"jobs": [1]}]', ""],
  );
  assert.deepEqual(
    ghJson(["--paginate", "--slurp", "x"], { run, ...quiet(clock) }),
    [{ jobs: [1] }],
  );
  assert.equal(calls.length, 3);
  assert.deepEqual(calls[0], ["gh", "api", "--paginate", "--slurp", "x"]);
  assert.deepEqual(clock.sleeps, [2000, 4000]);
  // Each retry is announced, naming the read, the error and the pause.
  assert.equal(clock.warnings.length, 2);
  assert.equal(
    clock.warnings[0],
    `::warning title=GitHub API read retried::gh api --paginate --slurp x failed (exit 1): ${CUT}; try 2 in 2 s`,
  );
  assert.match(
    clock.warnings[1],
    /^::warning title=GitHub API read retried::gh api --paginate --slurp x returned cut-short JSON \(.+\); try 3 in 4 s$/,
  );
});

test("gh's deadline, stream and connection errors are read again", () => {
  for (const error of [
    'Get "https://api.github.com/x": context deadline exceeded',
    "stream error: stream ID 1; CANCEL; received from peer",
    "stream error: stream ID 5; INTERNAL_ERROR; received from peer",
    "error connecting to api.github.com",
  ]) {
    const clock = fakeClock();
    const { run, calls } = fakeGh([1, "", error], [0, "[]", ""]);
    assert.deepEqual(ghJson(["x"], { run, ...quiet(clock) }), [], error);
    assert.equal(calls.length, 2, error);
    assert.deepEqual(clock.sleeps, [2000], error);
  }
});

test("other API errors fail at once", () => {
  for (const error of [
    "gh: Not Found (HTTP 404)",
    "gh: Bad credentials (HTTP 401)",
    "gh: Resource not accessible by integration (HTTP 403)",
  ]) {
    const clock = fakeClock();
    const { run, calls } = fakeGh([1, "", error]);
    assert.throws(
      () => ghJson(["x"], { run, ...quiet(clock) }),
      /\(HTTP 40[134]\), after 1 tries in 0 s$/,
    );
    assert.equal(calls.length, 1);
    assert.deepEqual(clock.sleeps, []);
  }
  // Output over maxBuffer would be over it again: not retried.
  const clock = fakeClock();
  const buffer = Object.assign(new Error("spawnSync gh ENOBUFS"), {
    code: "ENOBUFS",
  });
  let tries = 0;
  const run = () => {
    tries++;
    return { status: null, error: buffer, stdout: "", stderr: "" };
  };
  assert.throws(
    () => ghJson(["x"], { run, ...quiet(clock) }),
    /ENOBUFS, after 1 tries/,
  );
  assert.equal(tries, 1);
});

test("a 5xx streak shorter than the budget is read out", () => {
  // The jobs listing answered HTTP 502 for minutes on 4 Dec 2026; four tries
  // (14 s) ejected the merge group. A 300 s streak is now read out.
  const clock = fakeClock();
  const { run, calls } = fakeGh(...Array(13).fill(BAD_GATEWAY), [
    0,
    "[{}]",
    "",
  ]);
  assert.deepEqual(ghJson(["x"], { run, ...quiet(clock) }), [{}]);
  assert.equal(calls.length, 14);
  assert.deepEqual(clock.sleeps, FULL);
  assert.equal(clock.warnings.length, 13);
  assert.match(clock.warnings.at(-1), /HTTP 502: Bad Gateway; try 14 in 30 s$/);
});

test("a streak longer than the budget fails closed with its tries and time", () => {
  for (const bad of [
    [1, "", CUT],
    BAD_GATEWAY,
    [1, "", "stream error: stream ID 3; REFUSED_STREAM; received from peer"],
    [0, "[{", ""],
  ]) {
    const clock = fakeClock();
    const always = fakeGh(...Array(14).fill(bad));
    assert.throws(
      () => ghJson(["x"], { run: always.run, ...quiet(clock) }),
      /, after 14 tries in 300 s$/,
    );
    assert.equal(always.calls.length, 14);
    assert.deepEqual(clock.sleeps, FULL);
  }
});

test("the backoff doubles up to its cap, and slow or hung tries count against the budget", () => {
  assert.deepEqual(
    [1, 2, 3, 4, 5, 6, 7, 8, 9].map(apiBackoff),
    [2, 4, 8, 16, 30, 30, 30, 30, 30],
  );
  assert.equal(API_BACKOFF_CAP_SECONDS, 30);
  assert.equal(
    FULL.reduce((sum, ms) => sum + ms, 0),
    API_RETRY_BUDGET_SECONDS * 1000,
  );
  assert.equal(API_ATTEMPT_TIMEOUT_SECONDS, 60);
  // Tries of 50 s: 50, +2, 50, +4, 50, +8, 50, +16, 50 = 280 s, and the next
  // pause would end past 300 s.
  let clock = fakeClock();
  const slow = fakeGh(
    ...Array(5).fill([1, "", "HTTP 503: Service Unavailable"]),
    {
      clock,
      took: 50_000,
    },
  );
  assert.throws(
    () => ghJson(["x"], { run: slow.run, ...quiet(clock) }),
    /after 5 tries in 280 s$/,
  );
  assert.deepEqual(clock.sleeps, [2000, 4000, 8000, 16000]);
  // A hung gh is killed after 60 s and read again.
  clock = fakeClock();
  const once = fakeGh(HANG, [0, "[]", ""], { clock });
  assert.deepEqual(ghJson(["x"], { run: once.run, ...quiet(clock) }), []);
  assert.deepEqual(clock.sleeps, [2000]);
  clock = fakeClock();
  const hung = fakeGh(...Array(5).fill(HANG), { clock });
  assert.throws(
    () => ghJson(["x"], { run: hung.run, ...quiet(clock) }),
    /ETIMEDOUT, after 5 tries in 330 s$/,
  );
  assert.deepEqual(clock.sleeps, [2000, 4000, 8000, 16000]);
});

test("the receipts cutoff ends every read's retries", () => {
  assert.equal(API_RETRY_CUTOFF_SECONDS, 180 + 300 + 60);
  // Only `receipts` sets it, from its own start.
  assert.match(
    readFileSync(
      fileURLToPath(new URL("./shard-report.mjs", import.meta.url)),
      "utf8",
    ),
    /if \(command === "receipts"\) \{\n    retryDeadline = monotonic\(\) \+ API_RETRY_CUTOFF_SECONDS \* 1000;\n/,
  );
  let clock = fakeClock();
  const cut = fakeGh(...Array(4).fill(BAD_GATEWAY));
  assert.throws(
    () => ghJson(["x"], { run: cut.run, ...quiet(clock), deadline: 20_000 }),
    /after 4 tries in 14 s$/,
  );
  assert.deepEqual(clock.sleeps, [2000, 4000, 8000]);
  // Past the cutoff a transient failure fails at once.
  clock = fakeClock();
  clock.at = 25_000;
  const late = fakeGh(BAD_GATEWAY);
  assert.throws(
    () => ghJson(["x"], { run: late.run, ...quiet(clock), deadline: 20_000 }),
    /after 1 tries in 0 s$/,
  );
  assert.deepEqual(clock.sleeps, []);
});

test("a download cut short is fetched again until it matches its digest, in one budget", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "gh-download-"));
  try {
    const file = path.join(dir, "artifact.zip");
    const whole = "whole archive";
    const sha = (data) => createHash("sha256").update(data).digest("hex");
    const digest = `sha256:${sha(whole)}`;
    const hash = (target) => sha(readFileSync(target));
    let clock = fakeClock();
    const { run, calls } = fakeGh(
      [1, "", CUT],
      [0, "whole arch", ""],
      [0, whole, ""],
    );
    ghDownload(["a/zip"], file, digest, { run, hash, ...quiet(clock) });
    assert.equal(readFileSync(file, "utf8"), whole);
    assert.equal(calls.length, 3);
    assert.deepEqual(clock.sleeps, [2000, 4000]);
    // Mismatches and failures share the one budget (never a loop in a loop);
    // then it fails closed and leaves no mismatching file.
    clock = fakeClock();
    const short = fakeGh(
      ...Array(7)
        .fill([[0, "whole arch", ""], BAD_GATEWAY])
        .flat(),
    );
    assert.throws(
      () =>
        ghDownload(["a/zip"], file, digest, {
          run: short.run,
          hash,
          ...quiet(clock),
        }),
      /HTTP 502: Bad Gateway, after 14 tries in 300 s$/,
    );
    assert.equal(short.calls.length, 14);
    assert.deepEqual(clock.sleeps, FULL);
    assert.equal(existsSync(file), false);
    clock = fakeClock();
    const mismatch = fakeGh(...Array(14).fill([0, "whole arch", ""]));
    assert.throws(
      () =>
        ghDownload(["a/zip"], file, digest, {
          run: mismatch.run,
          hash,
          ...quiet(clock),
        }),
      new RegExp(`does not match ${digest}, after 14 tries in 300 s$`),
    );
    assert.equal(existsSync(file), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("mapConcurrent caps in-flight work, keeps result order, and waits for in-flight workers on error", async () => {
  assert.ok(RECEIPT_DOWNLOAD_CONCURRENCY >= 2);
  let active = 0;
  let peak = 0;
  const items = [10, 20, 30, 40, 50, 60, 70, 80];
  const out = await mapConcurrent(items, 3, async (value, index) => {
    active += 1;
    peak = Math.max(peak, active);
    await new Promise((resolve) =>
      setTimeout(resolve, (items.length - index) * 2),
    );
    active -= 1;
    return value * 2;
  });
  assert.equal(peak, 3);
  assert.deepEqual(
    out,
    items.map((v) => v * 2),
  );

  // On failure: no new items are claimed after the error, and in-flight work
  // finishes before mapConcurrent rejects so temp-dir cleanup cannot race.
  const started = [];
  let inflightFinished = false;
  await assert.rejects(
    () =>
      mapConcurrent([0, 1, 2, 3, 4], 2, async (item) => {
        started.push(item);
        if (item === 0) {
          await new Promise((resolve) => setTimeout(resolve, 15));
          inflightFinished = true;
          return item;
        }
        if (item === 1) throw new Error("boom");
        return item;
      }),
    /boom/,
  );
  assert.equal(inflightFinished, true);
  assert.deepEqual(started, [0, 1]);
  await assert.rejects(
    () => mapConcurrent([1], 0, async (x) => x),
    /positive integer/,
  );
});

test("ghDownloadAsync retries transient failures and digest mismatches within one budget and cleans up on error", async () => {
  const dir = mkdtempSync(path.join(tmpdir(), "gh-download-async-"));
  try {
    const file = path.join(dir, "artifact.zip");
    const whole = "whole async archive";
    const sha = (data) => createHash("sha256").update(data).digest("hex");
    const digest = `sha256:${sha(whole)}`;
    const hash = async (target) => sha(readFileSync(target));
    const asyncClock = () => {
      const clock = fakeClock();
      return {
        ...clock,
        sleep: async (ms) => {
          clock.sleep(ms);
        },
      };
    };
    let clock = asyncClock();
    const { run, calls } = fakeGh(
      [1, "", CUT],
      [0, "cut short", ""],
      [0, whole, ""],
    );
    await ghDownloadAsync(["a/zip"], file, digest, {
      run: async (...args) => run(...args),
      hash,
      ...quiet(clock),
    });
    assert.equal(readFileSync(file, "utf8"), whole);
    assert.equal(calls.length, 3);
    assert.deepEqual(clock.sleeps, [2000, 4000]);

    clock = asyncClock();
    const mismatch = fakeGh(...Array(14).fill([0, "bad bytes", ""]));
    await assert.rejects(
      () =>
        ghDownloadAsync(["a/zip"], file, digest, {
          run: async (...args) => mismatch.run(...args),
          hash,
          ...quiet(clock),
        }),
      new RegExp(`does not match ${digest}, after 14 tries in 300 s$`),
    );
    assert.equal(existsSync(file), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the report reads both listings again until they show every shard and receipt", () => {
  // As in merge group run 45343675711: a shard had finished, but neither
  // listing showed it yet.
  const job = (i) => ({
    name: `e2e (distributed, ${i}/2)`,
    run_attempt: 1,
    started_at: "2026-11-24T07:20:00Z",
    completed_at: "2026-11-24T07:30:04Z",
  });
  const receipts = (i) => [
    { name: `blob-report-distributed-${i}-attempt-1`, expired: false },
    { name: `stack-images-distributed-${i}-attempt-1`, expired: false },
  ];
  const record = {
    name: "once-per-stack-distributed-attempt-1",
    expired: false,
  };
  const full = {
    jobs: [job(1), job(2)],
    artifacts: [...receipts(1), ...receipts(2), record],
  };
  const lagging = { jobs: [job(1)], artifacts: receipts(1) };
  const settle = (...rounds) => {
    const reads = [];
    const sleeps = [];
    const logs = [];
    const read = (what) => {
      const round =
        rounds[Math.min(Math.floor(reads.length / 2), rounds.length - 1)];
      reads.push(what);
      return structuredClone(round[what]);
    };
    try {
      const result = settledListings(
        read,
        { stack: "distributed", total: 2, attempt: 1 },
        { sleep: (ms) => sleeps.push(ms), log: (line) => logs.push(line) },
      );
      return { result, reads, sleeps, logs };
    } catch (error) {
      return { error, reads, sleeps, logs };
    }
  };
  // Listed in full: one read of each, and no wait.
  let s = settle(full);
  assert.deepEqual(
    [s.reads, s.sleeps, s.logs],
    [["jobs", "artifacts"], [], []],
  );
  assert.deepEqual(s.result, full);
  // Behind twice, then caught up: both read again, in full, after each pause.
  s = settle(lagging, lagging, full);
  assert.deepEqual(s.sleeps, [5000, 10000]);
  assert.deepEqual(s.reads, [
    "jobs",
    "artifacts",
    "jobs",
    "artifacts",
    "jobs",
    "artifacts",
  ]);
  assert.deepEqual(s.result, full);
  assert.match(
    s.logs[0],
    /do not show job e2e \(distributed, 2\/2\) yet; reading them again in 5 s$/,
  );
  // Never caught up: after the pauses it fails closed, naming what is missing.
  s = settle(lagging);
  assert.deepEqual(
    s.sleeps,
    SETTLE_PAUSES.map((pause) => pause * 1000),
  );
  assert.equal(
    SETTLE_PAUSES.reduce((sum, pause) => sum + pause, 0),
    180,
  );
  assert.equal(s.reads.length, 2 * (SETTLE_PAUSES.length + 1));
  assert.match(
    s.error.message,
    /^after 180 s of reading, the run's listings still do not show job e2e \(distributed, 2\/2\)$/,
  );
  // Every job listed, one receipt not yet: it waits for that receipt too.
  s = settle({
    jobs: full.jobs,
    artifacts: [...receipts(1), receipts(2)[0], record],
  });
  assert.match(
    s.error.message,
    /still do not show artifact stack-images-distributed-2-attempt-1$/,
  );
  // A plan or caller prefix that cannot name the shards fails before any read.
  for (const [plan, cause] of [
    [
      { stack: "distributed", total: 2, prefix: "retarget-e2e" },
      /invalid job prefix/,
    ],
    [{ stack: "both", total: 2 }, /invalid stack plan/],
    [{ stack: "distributed", total: 0 }, /invalid stack plan/],
  ]) {
    const reads = [];
    assert.throws(
      () =>
        settledListings((what) => reads.push(what) && [], plan, {
          sleep: () => assert.fail("slept"),
        }),
      cause,
    );
    assert.deepEqual(reads, []);
  }
});

test("a shard shows once its job in this attempt has finished; its receipts are the producing attempt's", () => {
  const job = (i, attempt, ran = attempt, finished = true) => ({
    name: `e2e (distributed, ${i}/2)`,
    run_attempt: attempt,
    started_at: `2026-11-24T0${ran}:00:00Z`,
    completed_at: finished ? `2026-11-24T0${ran}:30:00Z` : null,
  });
  const listed = (...names) => names.map((name) => ({ name, expired: false }));
  // Attempt 2 re-ran shard 2; shard 1 appears again as a copy of attempt 1.
  const jobs = [job(1, 1), job(2, 1), job(1, 2, 1), job(2, 2)];
  const artifacts = listed(
    "blob-report-distributed-1-attempt-1",
    "stack-images-distributed-1-attempt-1",
    "blob-report-distributed-2-attempt-2",
    "stack-images-distributed-2-attempt-2",
    "once-per-stack-distributed-attempt-2",
  );
  assert.deepEqual(unsettled("distributed", 2, jobs, artifacts, "", 2), []);
  // Attempt 2 lists only attempt 1's job for shard 2 so far, or not finished.
  for (const shown of [
    jobs.slice(0, 3),
    [...jobs.slice(0, 3), job(2, 2, 2, false)],
  ])
    assert.deepEqual(unsettled("distributed", 2, shown, artifacts, "", 2), [
      "job e2e (distributed, 2/2)",
    ]);
  // The re-run shard's receipts are attempt 2's; the record is the last shard's.
  assert.deepEqual(
    unsettled("distributed", 2, jobs, artifacts.slice(0, 2), "", 2),
    [
      "artifact blob-report-distributed-2-attempt-2",
      "artifact stack-images-distributed-2-attempt-2",
      "artifact once-per-stack-distributed-attempt-2",
    ],
  );
  // An expired receipt counts as listed: waiting cannot bring it back, and
  // the report rejects it at once.
  const expired = artifacts.map((row, i) =>
    i === 0 ? { ...row, expired: true } : row,
  );
  assert.deepEqual(unsettled("distributed", 2, jobs, expired, "", 2), []);
  assert.throws(
    () => receiptArtifact(expired, "blob-report-distributed-1-attempt-1"),
    /missing or repeated receipt/,
  );
  // A caller's prefix names the jobs.
  const called = jobs.map((row) => ({
    ...row,
    name: `retarget-e2e / ${row.name}`,
  }));
  assert.deepEqual(
    unsettled("distributed", 2, called, artifacts, "retarget-e2e / ", 2),
    [],
  );
  assert.deepEqual(unsettled("distributed", 2, called, artifacts, "", 2), [
    "job e2e (distributed, 1/2)",
    "job e2e (distributed, 2/2)",
  ]);
  // Outside Actions the attempt is unknown: a shard's latest job counts.
  assert.deepEqual(unsettled("distributed", 2, jobs, artifacts), []);
  // Copies with a gap are not a listing delay: nothing to wait for, and the
  // report fails on them as before.
  const gap = [job(1, 1), job(2, 1), job(1, 3, 1), job(2, 3)];
  assert.deepEqual(unsettled("distributed", 2, gap, artifacts, "", 3), []);
  assert.throws(() => shardAttempts("distributed", 2, gap), /inconsistent/);
  assert.equal(runAttempt({ GITHUB_RUN_ATTEMPT: "3" }), 3);
  for (const env of [
    {},
    { GITHUB_RUN_ATTEMPT: "" },
    { GITHUB_RUN_ATTEMPT: "0" },
    { GITHUB_RUN_ATTEMPT: "x" },
  ])
    assert.equal(runAttempt(env), 0);
});

test("a receipt is exactly one unexpired artifact", () => {
  const name = "blob-report-distributed-2-attempt-2";
  const row = { name, id: 1, digest: "sha256:x", expired: false };
  assert.equal(receiptArtifact([row], name), row);
  assert.throws(() => receiptArtifact([], name), /missing or repeated/);
  assert.throws(
    () => receiptArtifact([row, { ...row, id: 2 }], name),
    /missing or repeated/,
  );
  assert.throws(
    () => receiptArtifact([{ ...row, expired: true }], name),
    /missing or repeated/,
  );
  // A receipt of another attempt does not stand in for this one.
  assert.throws(
    () =>
      receiptArtifact(
        [{ ...row, name: "blob-report-distributed-2-attempt-1" }],
        name,
      ),
    /missing or repeated/,
  );
});

test("parity checks the listed project and declared outcome, not just result count", () => {
  const plan = spec("flows/a.spec.ts", 1, "one", []);
  const actual = spec("flows/a.spec.ts", 1, "one", [1]);
  plan.tests[0].projectId = actual.tests[0].projectId = "chromium";
  actual.tests[0].results[0].status = "skipped";
  actual.tests[0].expectedStatus = "skipped";
  for (const enforce of [false, true]) {
    const result = checkParity(report(plan), report(actual), FILES, enforce);
    assert.equal(result.ok, !enforce);
    assert.deepEqual(result.problems.runtimeSkipped, [
      JSON.stringify([FILES[0], 1, 1, "one", "chromium"]),
    ]);
    assert.deepEqual(result.problems.wrongOutcome, []);
  }
  // Other outcomes remain blocking, even with the runtime-skip gate off.
  for (const status of ["failed", "timedOut", "interrupted"]) {
    actual.tests[0].results[0].status = status;
    assert.equal(
      checkParity(report(plan), report(actual), FILES, false).ok,
      false,
    );
  }
  actual.tests[0].results[0].status = "skipped";
  plan.tests[0].annotations = [{ type: "fail" }];
  assert.equal(
    checkParity(report(plan), report(actual), FILES, false).ok,
    false,
  );
  plan.tests[0].annotations = [
    { type: "skip", description: "not in this topology" },
  ];
  const declared = checkParity(report(plan), report(actual), FILES);
  assert.equal(declared.ok, true);
  assert.deepEqual(declared.problems.runtimeSkipped, []);
  actual.tests[0].projectId = "different";
  assert.equal(
    checkParity(report(plan), report(actual), FILES, false).ok,
    false,
  );
});

test("with enforcement on, only a run-time skip listed for the stack passes", () => {
  // The catalogue id comes from the listing's flow annotation.
  const flow = (entry, id) => {
    entry.tests[0].annotations = [
      { type: "flow", description: JSON.stringify({ id }) },
    ];
    return entry;
  };
  // A test listed to pass whose one result is a skip: it skipped itself.
  const selfSkip = (title) => {
    const entry = spec("flows/a.spec.ts", 9, title, [0]);
    entry.tests[0].results[0].status = "skipped";
    return entry;
  };
  const listedTwo = report(
    spec("flows/a.spec.ts", 3, "one", []),
    flow(spec("flows/a.spec.ts", 9, "OBS-E2E-031: churn", []), "OBS-E2E-031"),
  );
  const merged = report(
    spec("flows/a.spec.ts", 3, "one", [1]),
    selfSkip("OBS-E2E-031: churn"),
  );
  const unlisted = checkParity(listedTwo, merged, FILES, true, []);
  assert.equal(unlisted.ok, false);
  assert.equal(unlisted.problems.runtimeSkipped.length, 1);
  const allowed = checkParity(listedTwo, merged, FILES, true, ["OBS-E2E-031"]);
  assert.equal(allowed.ok, true);
  assert.deepEqual(allowed.problems.runtimeSkipped, []);
  assert.equal(allowed.allowedRuntimeSkips.length, 1);
  assert.deepEqual(allowed.staleAllowances, []);
  // An allowance for another test does not cover this one, nor does a
  // prefix of the id or an id that only appears in the title.
  for (const other of ["OBS-E2E-032", "OBS-E2E-03", "E2E-031"])
    assert.equal(
      checkParity(listedTwo, merged, FILES, true, [other]).ok,
      false,
      other,
    );
  const titleOnly = report(
    spec("flows/a.spec.ts", 3, "one", []),
    spec("flows/a.spec.ts", 9, "OBS-E2E-031: churn", []),
  );
  assert.equal(
    checkParity(titleOnly, merged, FILES, true, ["OBS-E2E-031"]).ok,
    false,
  );
  // An allowance for a test that ran its body is reported as out of date.
  const ran = report(
    spec("flows/a.spec.ts", 3, "one", [1]),
    spec("flows/a.spec.ts", 9, "OBS-E2E-031: churn", [1]),
  );
  const stale = checkParity(listedTwo, ran, FILES, true, ["OBS-E2E-031"]);
  assert.equal(stale.ok, true);
  assert.deepEqual(stale.staleAllowances, ["OBS-E2E-031"]);
  // A test that failed, or never ran, does not make its entry stale.
  const failed = spec("flows/a.spec.ts", 9, "OBS-E2E-031: churn", [1]);
  failed.tests[0].results[0].status = "failed";
  const broken = checkParity(
    listedTwo,
    report(spec("flows/a.spec.ts", 3, "one", [1]), failed),
    FILES,
    true,
    ["OBS-E2E-031"],
  );
  assert.equal(broken.ok, false);
  assert.deepEqual(broken.staleAllowances, []);
  const absent = checkParity(
    listedTwo,
    report(spec("flows/a.spec.ts", 3, "one", [1])),
    FILES,
    true,
    ["OBS-E2E-031"],
  );
  assert.deepEqual(absent.staleAllowances, []);
});

test("annotation text escapes percent signs and line breaks", () => {
  assert.equal(annotation("100% a\r\nb"), "100%25 a%0D%0Ab");
});

test("the run-time skip list is strict, and the committed one is what CI measured", (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-skip-list-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "skips.json");
  const good = {
    id: "X-E2E-001",
    stack: "standalone",
    reason: "Distributed-only by design: no bind",
  };
  const today = new Date("2026-11-22T12:00:00Z");
  const temporary = {
    ...good,
    reason: "flaky guard",
    issue: "TH-1",
    owner: "observe flows",
    expires: "2027-01-06",
  };
  for (const bad of [
    "{",
    "{}",
    JSON.stringify([{ ...good, reason: " " }]),
    JSON.stringify([{ ...good, stack: "both" }]),
    JSON.stringify([{ stack: "standalone", reason: "why" }]),
    // Not by design, so it must name the ticket that removes it.
    JSON.stringify([{ ...good, reason: "flaky guard" }]),
    // A title, not a flow id.
    JSON.stringify([{ ...good, id: "managed background routing" }]),
    JSON.stringify([{ ...temporary, issue: " " }]),
    // A temporary entry names an owner and an expiry at most 45 days ahead.
    JSON.stringify([{ ...temporary, owner: undefined }]),
    JSON.stringify([{ ...temporary, expires: undefined }]),
    JSON.stringify([{ ...temporary, expires: "2027-01-07" }]),
    JSON.stringify([{ ...temporary, expires: "6 Jan" }]),
  ]) {
    writeFileSync(file, bad);
    assert.throws(() => readRuntimeSkips(file, today), bad);
  }
  writeFileSync(file, JSON.stringify([good, temporary]));
  const read = readRuntimeSkips(file, today);
  assert.equal(read.length, 2);
  assert.equal(read[1].expired, false);
  // After its expiry the entry is read but no longer allows a skip.
  assert.equal(
    readRuntimeSkips(file, new Date("2027-01-07T00:00:00Z"))[1].expired,
    true,
  );
  // No listed flow may skip itself at run time today. The pager tests
  // (TH-10597) ran and passed on Distributed (E2E CI run 45072697985) and on
  // Standalone (E2E CI run 45329428602), so their entries are gone. The two
  // Distributed-only tests are discovery-time skips on Standalone, so they
  // need no entry. A new entry has to change this line too.
  // AUTH-E2E-026 checks the AWS Marketplace onboarding exchange, a Cloud-only
  // route that the self-hosted build on both E2E stacks does not mount (E2E
  // CI run 50605521164 skipped it on both), so it skips by design on each.
  assert.deepEqual(
    readRuntimeSkips().map(({ id, stack }) => `${id} ${stack}`),
    ["AUTH-E2E-026 distributed", "AUTH-E2E-026 standalone"],
  );
});

test("skip expiry is judged on the run date, not wall time", () => {
  assert.equal(
    runDate({ E2E_QUARANTINE_TODAY: "2027-01-06" }).toISOString(),
    "2027-01-06T00:00:00.000Z",
  );
  for (const bad of [undefined, "", "tomorrow", "2027-1-6"])
    assert.throws(() => runDate({ E2E_QUARANTINE_TODAY: bad }), /run date/);
  // The same entry, read on its last day and the day after.
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-run-date-"));
  try {
    const file = path.join(dir, "skips.json");
    writeFileSync(
      file,
      JSON.stringify([
        {
          id: "OBS-E2E-031",
          stack: "distributed",
          issue: "TH-1",
          reason: "r",
          owner: "o",
          expires: "2027-01-06",
        },
      ]),
    );
    const on = (day) =>
      readRuntimeSkips(file, runDate({ E2E_QUARANTINE_TODAY: day }))[0].expired;
    assert.equal(on("2027-01-06"), false);
    assert.equal(on("2027-01-07"), true);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the phased parity CLI reports the same runtime skips in warning and enforced modes", (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-runtime-skips-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = listSpecFiles()[0];
  const actual = spec(file, 1, "runtime skip", [0]);
  actual.tests[0].results[0].status = actual.tests[0].expectedStatus =
    "skipped";
  writeFileSync(
    path.join(dir, "listed.json"),
    JSON.stringify(report(spec(file, 1, "runtime skip", []))),
  );
  writeFileSync(path.join(dir, "merged.json"), JSON.stringify(report(actual)));
  for (const enforce of [false, true]) {
    const summary = path.join(dir, `summary-${enforce}`);
    const run = spawnSync(
      process.execPath,
      [
        fileURLToPath(new URL("./shard-report.mjs", import.meta.url)),
        "parity",
        "--phase-runtime-skips",
        "--listed",
        "listed.json",
        "--merged",
        "merged.json",
        "--out",
        "parity.json",
      ],
      {
        cwd: dir,
        encoding: "utf8",
        env: {
          ...process.env,
          GITHUB_STEP_SUMMARY: summary,
          E2E_QUARANTINE_TODAY: "2026-11-22",
          E2E_ENFORCE_RUNTIME_SKIPS: enforce ? "true" : "",
        },
      },
    );
    assert.equal(run.status, enforce ? 1 : 0, run.stderr);
    assert.match(
      run.stdout,
      enforce ? /::error .*runtimeSkipped/ : /::warning .*runtimeSkipped/,
    );
    const receipt = JSON.parse(
      readFileSync(path.join(dir, "parity.json"), "utf8"),
    );
    assert.equal(receipt.enforceRuntimeSkips, enforce);
    assert.equal(receipt.ok, !enforce);
    assert.deepEqual(receipt.problems.runtimeSkipped, [
      JSON.stringify([file, 1, 1, "runtime skip", ""]),
    ]);
    const text = readFileSync(summary, "utf8");
    assert.ok(text.includes(receipt.problems.runtimeSkipped[0]));
    assert.match(
      text,
      /skipped at runtime: \*\*1\*\* \(0 allowed by e2e\/\.runtime-skips\.json, 1 unexpected;/,
    );
  }
});

test("a test keeps its identity when its line moves, and loses it when its title changes", () => {
  // Playwright's test id is a hash of the file and the title path, not of the
  // position. A report without ids (the cases above) falls back to position.
  const withId = (line, title = "one") => ({
    ...spec("flows/a.spec.ts", line, title, [1]),
    id: `id-of-${title}`,
  });
  const listedWithIds = report({ ...withId(3), tests: [{ results: [] }] });
  assert.equal(checkParity(listedWithIds, report(withId(30)), FILES).ok, true);
  const renamed = checkParity(listedWithIds, report(withId(3, "ONE")), FILES);
  assert.equal(renamed.ok, false);
  assert.equal(renamed.problems.missing.length, 1);
  assert.equal(renamed.problems.extra.length, 1);
  // The id decides, not the title: the same file, line and title with
  // another Playwright id is another test.
  const sameTitle = report({ ...withId(3), id: "id-of-another-test" });
  const otherId = checkParity(listedWithIds, sameTitle, FILES);
  assert.equal(otherId.ok, false);
  assert.equal(otherId.problems.missing.length, 1);
  assert.equal(otherId.problems.extra.length, 1);
  // The key keeps the title in its fourth position for qualify-topology.mjs.
  assert.equal(JSON.parse(renamed.problems.extra[0])[3], "ONE");
});

test("parity names a test that no shard ran, ran twice, never started or was not listed", () => {
  const one = spec("flows/a.spec.ts", 3, "one", [1]);
  const two = spec("flows/a.spec.ts", 9, "two", [1]);
  const three = spec("flows/b.spec.ts", 3, "one", [1]);
  const cases = [
    ["missing", report(one, two)],
    [
      "extra",
      report(one, two, three, spec("flows/c.spec.ts", 1, "stray", [1])),
    ],
    ["notRun", report(one, two, spec("flows/b.spec.ts", 3, "one", []))],
    ["duplicated", report(one, two, three, structuredClone(three))],
    ["duplicated", report(one, two, spec("flows/b.spec.ts", 3, "one", [1, 1]))],
  ];
  for (const [kind, merged] of cases) {
    const result = checkParity(listed, merged, FILES, false);
    assert.equal(result.ok, false, kind);
    assert.equal(
      result.problems[kind].length,
      1,
      `${kind}: ${JSON.stringify(result.problems)}`,
    );
  }
  // A spec file Playwright lists but the shard plan does not divide.
  const unplanned = checkParity(listed, report(one, two, three), [
    "flows/a.spec.ts",
  ]);
  assert.equal(unplanned.ok, false);
  assert.deepEqual(unplanned.problems.unplanned, ["flows/b.spec.ts"]);
  // An empty listing proves nothing.
  assert.equal(checkParity(report(), report(), FILES).ok, false);
});

test("a test that passed on its CI retry passes parity and is listed as flaky", () => {
  const one = spec("flows/a.spec.ts", 3, "one", [1]);
  const two = spec("flows/a.spec.ts", 9, "two", [1]);
  const attempts = (status, ...results) => ({
    ...spec("flows/b.spec.ts", 3, "one", []),
    tests: [
      {
        status,
        results: results.map(([result, retry]) => ({
          status: result,
          retry,
          duration: 1,
        })),
      },
    ],
  });
  const flaky = checkParity(
    listed,
    report(one, two, attempts("flaky", ["failed", 0], ["passed", 1])),
    FILES,
  );
  assert.equal(flaky.ok, true, JSON.stringify(flaky.problems));
  assert.deepEqual(flaky.flaky, [
    JSON.stringify(["flows/b.spec.ts", 3, 1, "one", ""]),
  ]);
  // Failing the retry too is a wrong outcome.
  const failedTwice = checkParity(
    listed,
    report(one, two, attempts("unexpected", ["timedOut", 0], ["failed", 1])),
    FILES,
  );
  assert.equal(failedTwice.ok, false);
  assert.equal(failedTwice.problems.wrongOutcome.length, 1);
  assert.deepEqual(failedTwice.flaky, []);
  // A serial group retries its passed and skipped tests with the failed one.
  for (const first of ["passed", "skipped"]) {
    const serial = checkParity(
      listed,
      report(one, two, attempts("expected", [first, 0], ["passed", 1])),
      FILES,
    );
    assert.equal(
      serial.ok,
      true,
      `${first}: ${JSON.stringify(serial.problems)}`,
    );
    assert.deepEqual(serial.flaky, []);
  }
});

// --- workflow wiring ---------------------------------------------------------

const workflowText = () =>
  readFileSync(
    new URL("../../.github/workflows/e2e-ci.yml", import.meta.url),
    "utf8",
  );
const workflow = () => parseYaml(workflowText());

test("e2e-ci.yml runs each shard's share, proves parity, and gates the merge on it", () => {
  const jobs = workflow().jobs;
  const step = (job, name) => job.steps.find((entry) => entry.name === name);
  assert.equal(
    step(jobs.e2e, "Run E2E suite").env.E2E_SHARD,
    "${{ matrix.shard }}/${{ matrix.total }}",
  );
  assert.equal(
    jobs.e2e.strategy.matrix.include,
    "${{ fromJSON(needs.changes.outputs.legs) }}",
  );
  assert.equal(jobs.e2e.strategy["fail-fast"], false);
  // Once per stack: on the last shard, never on none.
  assert.equal(
    jobs.e2e.env.E2E_LAST_SHARD,
    "${{ matrix.shard == matrix.total }}",
  );
  assert.equal(
    step(jobs.e2e, "Flow catalog is current").if,
    "env.E2E_LAST_SHARD == 'true'",
  );
  assert.match(
    step(jobs.e2e, "Resolve the futureagi-sdk ref").if,
    /env\.E2E_LAST_SHARD == 'true'/,
  );
  // The parity proof cannot be skipped or softened, and the gate waits for it.
  const parity = step(jobs.report, "The shards ran every test exactly once");
  assert.equal(parity.if, undefined);
  assert.match(parity.run, /shard-report\.mjs parity/);
  assert.match(parity.run, /--phase-runtime-skips --out shard-parity\.json/);
  assert.equal(
    parity.env.E2E_ENFORCE_RUNTIME_SKIPS,
    "${{ vars.E2E_ENFORCE_RUNTIME_SKIPS }}",
  );
  assert.ok(
    jobs.report.steps.some(
      (entry) =>
        entry.uses?.startsWith("actions/upload-artifact@") &&
        entry.with.path.split("\n").includes("e2e/shard-parity.json"),
    ),
  );
  assert.ok(jobs.report.steps.every((entry) => !entry["continue-on-error"]));
  assert.equal(
    jobs.report.if,
    "${{ !cancelled() && needs.changes.outputs.any == 'true' && (github.event_name != 'pull_request' || !github.event.pull_request.draft) }}",
  );
  assert.deepEqual(jobs["e2e-tests"].needs, [
    "changes",
    "e2e",
    "report",
    "skills-receipts",
    "error-feed",
    "error-feed-db-control",
    "queue-pool",
  ]);
  // Edits and labels start no run: a run would become this workflow's newest
  // suite for the head commit and hide the required check (#4332). So the
  // check's name and condition are fixed, and no job reads such an event.
  // ready_for_review does start one: a draft's runs skip the suite, and the
  // gate runs and fails on them (e2e/scripts/draft-skip.test.mjs).
  assert.equal(jobs["e2e-tests"].name, "E2E Tests Pass");
  assert.equal(jobs["e2e-tests"].if, "${{ always() }}");
  // Only !cancelled(): queue-pool (the runner choice) is skipped on every run without the opt-in.
  assert.equal(jobs.changes.if, "${{ !cancelled() }}");
  assert.deepEqual(workflow().on.pull_request.types, [
    "opened",
    "synchronize",
    "reopened",
    "ready_for_review",
  ]);
  const text = workflowText();
  for (const expression of [
    "github.event.action",
    "github.event.changes",
    "github.event.label",
    "metadata edit",
  ])
    assert.ok(!text.includes(expression), expression);
  // One "candidate" group per pull request, except Retarget proof's calls.
  assert.match(
    workflow().concurrency.group,
    /-\$\{\{ github\.workflow == 'Retarget proof' && github\.run_id \|\| 'candidate' \}\}$/,
  );
});

test("each stack gets its own shard count, and every leg and report agree on it", (t) => {
  const { env, jobs } = workflow();
  const step = jobs.changes.steps.find((s) => s.id === "shards");
  assert.equal(jobs.changes.outputs.legs, "${{ steps.shards.outputs.legs }}");
  assert.equal(
    jobs.changes.outputs.shard_totals,
    "${{ steps.shards.outputs.totals }}",
  );
  assert.equal(
    jobs.report.steps.find(
      (s) => s.name === "Download verified shard and once-per-stack receipts",
    ).env.SHARD_TOTAL,
    "${{ fromJSON(needs.changes.outputs.shard_totals)[matrix.stack] }}",
  );
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-shards-step-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(path.join(dir, "bin"));
  writeFileSync(
    path.join(dir, "bin", "gh"),
    "#!/usr/bin/env bash\necho 2026-11-27T08:00:00Z\n",
    { mode: 0o755 },
  );
  const run = (stacks, extra = {}) => {
    const output = path.join(dir, "output");
    writeFileSync(output, "");
    const result = spawnSync("bash", ["-e", "-c", step.run], {
      encoding: "utf8",
      env: {
        PATH: `${path.join(dir, "bin")}${path.delimiter}${process.env.PATH}`,
        GITHUB_OUTPUT: output,
        GITHUB_REPOSITORY: "owner/repo",
        GITHUB_RUN_ID: "1",
        E2E_SHARDS: env.E2E_SHARDS,
        E2E_STANDALONE_SHARDS: env.E2E_STANDALONE_SHARDS,
        ANY: "true",
        STACKS: JSON.stringify(stacks),
        FALLIBILITY: "false",
        ...extra,
      },
    });
    const out = Object.fromEntries(
      readFileSync(output, "utf8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((line) => [
          line.slice(0, line.indexOf("=")),
          line.slice(line.indexOf("=") + 1),
        ]),
    );
    return { status: result.status, stderr: result.stderr, out };
  };
  const both = run(["distributed", "standalone"]);
  assert.equal(both.status, 0, both.stderr);
  const totals = {
    distributed: Number(env.E2E_SHARDS),
    standalone: Number(env.E2E_STANDALONE_SHARDS),
  };
  assert.deepEqual(JSON.parse(both.out.totals), totals);
  const legs = JSON.parse(both.out.legs);
  for (const stack of ["distributed", "standalone"]) {
    const mine = legs.filter((leg) => leg.stack === stack);
    assert.deepEqual(
      mine.map((leg) => leg.shard),
      [...Array(totals[stack]).keys()].map((i) => i + 1),
    );
    assert.ok(mine.every((leg) => leg.total === totals[stack]));
    // Exactly one leg per stack runs the once-per-stack steps: the last.
    assert.deepEqual(
      mine.filter((leg) => leg.catalog_and_sdk).map((leg) => leg.shard),
      [totals[stack]],
    );
  }
  assert.equal(both.out.today, "2026-11-27");
  // A plan without Standalone has no Standalone legs and no Standalone total.
  assert.deepEqual(JSON.parse(run(["distributed"]).out.totals), {
    distributed: totals.distributed,
  });
  // The fallibility proof runs the whole suite in one job.
  const one = run(["distributed"], { FALLIBILITY: "true" });
  assert.deepEqual(JSON.parse(one.out.legs), [
    { stack: "distributed", shard: 1, total: 1, catalog_and_sdk: true },
  ]);
  // No legs when nothing E2E covers changed; a stack with no count fails the plan.
  assert.deepEqual(
    JSON.parse(run(["distributed"], { ANY: "false" }).out.legs),
    [],
  );
  assert.notEqual(run(["unknown"]).status, 0);
  assert.notEqual(run(["distributed"], { E2E_SHARDS: "0" }).status, 0);
});

test("the run's creation date is read again while GitHub answers 5xx, then fails closed", (t) => {
  const { env, jobs } = workflow();
  const step = jobs.changes.steps.find((s) => s.id === "shards");
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-created-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(path.join(dir, "bin"));
  const calls = path.join(dir, "calls");
  const sleeps = path.join(dir, "sleeps");
  // A fake gh: fails with FAKE_ERROR (exit FAKE_EXIT) for its first
  // FAKE_FAILURES calls, then answers.
  writeFileSync(
    path.join(dir, "bin", "gh"),
    `#!/usr/bin/env bash\necho "$*" >> "${calls}"\nif [ "$(wc -l < "${calls}")" -le "$FAKE_FAILURES" ]; then echo "$FAKE_ERROR" >&2; exit "$FAKE_EXIT"; fi\necho 2026-11-27T08:00:00Z\n`,
    { mode: 0o755 },
  );
  // A fake sleep: records each pause and returns at once.
  writeFileSync(
    path.join(dir, "bin", "sleep"),
    `#!/usr/bin/env bash\necho "$1" >> "${sleeps}"\n`,
    { mode: 0o755 },
  );
  const lines = (file) =>
    existsSync(file)
      ? readFileSync(file, "utf8").split("\n").filter(Boolean)
      : [];
  const run = (failures, error, exit = 1) => {
    rmSync(calls, { force: true });
    rmSync(sleeps, { force: true });
    const output = path.join(dir, "output");
    writeFileSync(output, "");
    const result = spawnSync("bash", ["-e", "-c", step.run], {
      encoding: "utf8",
      env: {
        PATH: `${path.join(dir, "bin")}${path.delimiter}${process.env.PATH}`,
        GITHUB_OUTPUT: output,
        GITHUB_REPOSITORY: "owner/repo",
        GITHUB_RUN_ID: "1",
        E2E_SHARDS: env.E2E_SHARDS,
        E2E_STANDALONE_SHARDS: env.E2E_STANDALONE_SHARDS,
        ANY: "true",
        STACKS: '["distributed"]',
        FALLIBILITY: "false",
        FAKE_FAILURES: String(failures),
        FAKE_ERROR: error,
        FAKE_EXIT: String(exit),
      },
    });
    return {
      status: result.status,
      stderr: result.stderr,
      output: readFileSync(output, "utf8"),
      calls: lines(calls),
      sleeps: lines(sleeps).map(Number),
    };
  };
  const pauses = [2, 4, 8, 16, ...Array(9).fill(30)];
  // HTTP 502 for 300 s of pauses (as on 4 Dec 2026), then the answer.
  const streak = run(13, "gh: HTTP 502: Bad Gateway");
  assert.equal(streak.status, 0, streak.stderr);
  assert.match(streak.output, /^today=2026-11-27$/m);
  assert.deepEqual(
    streak.calls,
    Array(14).fill("api repos/owner/repo/actions/runs/1 --jq .created_at"),
  );
  assert.deepEqual(streak.sleeps, pauses);
  assert.match(
    streak.stderr,
    /::warning title=GitHub API read retried::gh api repos\/owner\/repo\/actions\/runs\/1 --jq \.created_at: gh: HTTP 502: Bad Gateway; try 2 in 2 s\n/,
  );
  // Still failing when the budget is spent: the plan fails, naming the tries
  // and the time, with gh's own error, and writes no date.
  const outage = run(99, "gh: HTTP 502: Bad Gateway");
  assert.notEqual(outage.status, 0);
  assert.equal(outage.calls.length, 14);
  assert.deepEqual(outage.sleeps, pauses);
  assert.match(outage.stderr, /failed after 14 tries in 300 s: gh: HTTP 502/);
  assert.doesNotMatch(outage.output, /^today=/m);
  // Cut short, it is read again.
  const cut = run(1, `failed to parse jq expression: ${CUT}`);
  assert.equal(cut.status, 0, cut.stderr);
  assert.deepEqual(cut.sleeps, [2]);
  // A try that timeout(1) had to kill (exit 137, nothing on stderr) hung:
  // it is read again, like one that timed out (124).
  const killed = run(1, "", 137);
  assert.equal(killed.status, 0, killed.stderr);
  assert.deepEqual(killed.sleeps, [2]);
  assert.match(killed.stderr, /: no answer within 60 s; try 2 in 2 s\n/);
  // Anything else fails at once.
  const missing = run(99, "gh: Not Found (HTTP 404)");
  assert.notEqual(missing.status, 0);
  assert.equal(missing.calls.length, 1);
  assert.deepEqual(missing.sleeps, []);
  // Bash's SECONDS is whole seconds: a boundary may fall inside the one try.
  assert.match(missing.stderr, /failed after 1 tries in [01] s: gh: Not Found/);
});

test("the jobs that retry GitHub reads have room for the retries", () => {
  const { jobs } = workflow();
  // The shards step: 300 s of pauses and a last 60 s try, the db step's
  // 2 minutes and about 2 for the rest, inside the changes job.
  assert.equal(jobs.changes["timeout-minutes"], 15);
  assert.ok(300 + 60 + 120 + 120 <= 15 * 60);
  // The receipts step: no retry pause after 540 s, one try in flight and
  // about 90 s of downloads, inside its own limit and then the job's.
  const receipts = jobs.report.steps.find(
    (s) => s.name === "Download verified shard and once-per-stack receipts",
  );
  assert.match(receipts.run, /\bnode scripts\/shard-report\.mjs receipts\b/);
  assert.equal(receipts["timeout-minutes"], 13);
  assert.ok(
    API_RETRY_CUTOFF_SECONDS + API_ATTEMPT_TIMEOUT_SECONDS + 90 <= 13 * 60,
  );
  assert.equal(jobs.report["timeout-minutes"], 25);
  assert.ok(13 * 60 + 4 * 60 <= 25 * 60);
});

test("a pull request run also reads its current labels, adds Standalone only, and keeps the event's labels when the read fails", (t) => {
  const changes = workflow().jobs.changes;
  const step = changes.steps.find((s) => s.id === "labels");
  const planner = changes.steps.find((s) => s.id === "filter");
  const stacks = changes.steps.find((s) => s.id === "stacks");
  // Both readers take the step's answer, and it runs before them.
  for (const reader of [planner, stacks])
    assert.equal(
      reader.env.STANDALONE_LABEL,
      "${{ steps.labels.outputs.standalone }}",
    );
  assert.ok(changes.steps.indexOf(step) < changes.steps.indexOf(planner));
  assert.equal(
    step.env.EVENT_LABEL,
    "${{ contains(github.event.pull_request.labels.*.name, 'e2e-standalone') }}",
  );
  assert.equal(changes.permissions.issues, "read");
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-labels-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(path.join(dir, "bin"));
  const calls = path.join(dir, "calls");
  // A fake gh: records each call, then prints FAKE_LABELS (one per line) or fails with FAKE_ERROR.
  writeFileSync(
    path.join(dir, "bin", "gh"),
    `#!/usr/bin/env bash\necho "$*" >> "${calls}"\nif [ -n "\${FAKE_ERROR:-}" ]; then echo "$FAKE_ERROR" >&2; exit 1; fi\nprintf '%s\\n' $FAKE_LABELS\n`,
    { mode: 0o755 },
  );
  const run = (event, eventLabel, env = {}) => {
    const output = path.join(dir, "output");
    writeFileSync(output, "");
    rmSync(calls, { force: true });
    const result = spawnSync("bash", ["-c", step.run], {
      encoding: "utf8",
      env: {
        PATH: `${path.join(dir, "bin")}${path.delimiter}${process.env.PATH}`,
        GITHUB_EVENT_NAME: event,
        GITHUB_REPOSITORY: "owner/repo",
        GITHUB_OUTPUT: output,
        RUNNER_TEMP: dir,
        EVENT_LABEL: String(eventLabel),
        PR: "4354",
        FAKE_LABELS: "",
        ...env,
      },
    });
    return {
      status: result.status,
      stdout: result.stdout,
      output: readFileSync(output, "utf8"),
      calls: existsSync(calls) ? readFileSync(calls, "utf8") : "",
    };
  };
  // The event carried the label: nothing to read.
  let r = run("pull_request", true, { FAKE_LABELS: "infra" });
  assert.deepEqual([r.status, r.output, r.calls], [0, "standalone=true\n", ""]);
  // Added with the pull request, after "opened" (#4354): the live labels add it.
  r = run("pull_request", false, { FAKE_LABELS: "infra e2e-standalone" });
  assert.deepEqual([r.status, r.output], [0, "standalone=true\n"]);
  assert.match(r.calls, /repos\/owner\/repo\/issues\/4354\/labels/);
  // Not on the pull request now either (an exact name only): Distributed only.
  r = run("pull_request", false, { FAKE_LABELS: "infra e2e-standalone-later" });
  assert.deepEqual([r.status, r.output], [0, "standalone=false\n"]);
  // The read fails: the event's labels stand, a warning says so, and the job goes on.
  r = run("pull_request", false, { FAKE_ERROR: "HTTP 502: Bad Gateway" });
  assert.deepEqual([r.status, r.output], [0, "standalone=false\n"]);
  assert.match(r.stdout, /::warning title=E2E stacks::.*HTTP 502: Bad Gateway/);
  // Not a pull request: no read (the stacks step runs both stacks or follows a dispatch).
  for (const event of [
    "merge_group",
    "push",
    "schedule",
    "workflow_dispatch",
  ]) {
    r = run(event, false, { FAKE_LABELS: "e2e-standalone" });
    assert.deepEqual(
      [r.status, r.output, r.calls],
      [0, "standalone=false\n", ""],
      event,
    );
  }
});

test("CI guidance asks for a push, never a close and reopen", () => {
  const files = [
    ".github/workflows/e2e-ci.yml",
    ".github/workflows/backend-ci.yml",
    ".github/workflows/python-lint.yml",
    ".github/workflows/retarget-proof.yml",
    ".github/scripts/ci_base_gate.py",
    "e2e/README.md",
  ];
  for (const file of files) {
    const text = readFileSync(
      new URL(`../../${file}`, import.meta.url),
      "utf8",
    );
    assert.doesNotMatch(
      text,
      /close and reopen|\bor reopen\b|\bor a close\b/i,
      file,
    );
  }
  // A change to any of them starts this self-test.
  const harness = parseYaml(
    readFileSync(
      new URL(
        "../../.github/workflows/e2e-harness-selftest.yml",
        import.meta.url,
      ),
      "utf8",
    ),
  );
  for (const { paths } of [harness.on.pull_request, harness.on.push])
    for (const file of files.filter((f) => !f.startsWith("e2e/")))
      assert.ok(paths.includes(file), file);
});

test("the E2E gate passes only on a green suite with its report, or when nothing was needed", () => {
  const gate = workflow().jobs["e2e-tests"].steps[0];
  assert.deepEqual(gate.env, {
    CHANGES: "${{ needs.changes.result }}",
    E2E_NEEDED: "${{ needs.changes.outputs.any }}",
    E2E: "${{ needs.e2e.result }}",
    REPORT: "${{ needs.report.result }}",
  });
  const cases = [
    // changes, e2e needed, e2e, report, passes
    ["success", "true", "success", "success", true],
    ["success", "false", "skipped", "skipped", true],
    // A skipped report job is a suite without its parity proof.
    ["success", "true", "success", "skipped", false],
    ["success", "true", "success", "failure", false],
    ["success", "true", "success", "cancelled", false],
    ["success", "true", "failure", "success", false],
    ["success", "true", "cancelled", "skipped", false],
    ["success", "true", "skipped", "skipped", false],
    ["success", "false", "success", "success", false],
    ["success", "", "skipped", "skipped", false],
    ["failure", "", "skipped", "skipped", false],
    ["cancelled", "true", "success", "success", false],
    ["skipped", "false", "skipped", "skipped", false],
  ];
  for (const [CHANGES, E2E_NEEDED, E2E, REPORT, passes] of cases) {
    // The shell that runs a step's script.
    const run = spawnSync(
      "bash",
      ["--noprofile", "--norc", "-eo", "pipefail", "-c", gate.run],
      {
        encoding: "utf8",
        env: { PATH: process.env.PATH, CHANGES, E2E_NEEDED, E2E, REPORT },
      },
    );
    assert.equal(
      run.status === 0,
      passes,
      `${CHANGES}/${E2E_NEEDED}/${E2E}/${REPORT}: ${run.stdout}`,
    );
  }
});

test("the E2E gate also requires the Skills receipts, or nothing needed to run", () => {
  const gate = workflow().jobs["e2e-tests"].steps[1];
  assert.equal(gate.if, undefined);
  assert.deepEqual(gate.env, {
    E2E_NEEDED: "${{ needs.changes.outputs.any }}",
    SKILLS: "${{ needs.skills-receipts.result }}",
  });
  const receipts = workflow().jobs["skills-receipts"];
  assert.equal(
    receipts.if,
    "${{ !cancelled() && needs.changes.outputs.any == 'true' && (github.event_name != 'pull_request' || !github.event.pull_request.draft) }}",
  );
  assert.deepEqual(receipts.needs, [
    "changes",
    "skill-packages",
    "skills",
    "campaign-executor",
    "skills-journeys",
    "queue-pool",
  ]);
  const cases = [
    // e2e needed, Skills receipts, passes
    ["true", "success", true],
    ["false", "skipped", true],
    ["true", "failure", false],
    ["true", "skipped", false],
    ["true", "cancelled", false],
    ["false", "success", false],
    ["", "skipped", false],
  ];
  for (const [E2E_NEEDED, SKILLS, passes] of cases) {
    const run = spawnSync(
      "bash",
      ["--noprofile", "--norc", "-eo", "pipefail", "-c", gate.run],
      { encoding: "utf8", env: { PATH: process.env.PATH, E2E_NEEDED, SKILLS } },
    );
    assert.equal(
      run.status === 0,
      passes,
      `${E2E_NEEDED}/${SKILLS}: ${run.stdout}`,
    );
  }
  // Every Skills job must pass; the registered journeys only when this run selected any.
  const check = receipts.steps.find(
    (step) => step.name === "Every Skills job finished as this run requires",
  );
  assert.ok(check, "missing Skills receipts gate step");
  const result = (overrides, journeys) => {
    const needs = Object.fromEntries(
      receipts.needs.map((id) => [id, { result: "success" }]),
    );
    needs["skill-packages"].outputs = { application_result: "success" };
    needs.changes.outputs = { any: "true", journeys };
    Object.assign(needs, overrides);
    return (
      spawnSync(
        "bash",
        ["--noprofile", "--norc", "-eo", "pipefail", "-c", check.run],
        {
          encoding: "utf8",
          env: { PATH: process.env.PATH, NEEDS: JSON.stringify(needs) },
        },
      ).status === 0
    );
  };
  assert.equal(result({}, '["j3"]'), true);
  assert.equal(
    result({ "skills-journeys": { result: "skipped" } }, "[]"),
    true,
  );
  assert.equal(
    result({ "skills-journeys": { result: "skipped" } }, '["j3"]'),
    false,
  );
  assert.equal(result({}, "[]"), false);
  for (const id of ["skill-packages", "skills", "campaign-executor"]) {
    for (const outcome of ["failure", "skipped", "cancelled"]) {
      assert.equal(
        result({ [id]: { result: outcome } }, '["j3"]'),
        false,
        `${id} ${outcome}`,
      );
    }
  }
  for (const outcome of ["failure", "skipped", "cancelled", ""]) {
    assert.equal(
      result(
        {
          "skill-packages": {
            result: "success",
            outputs: { application_result: outcome },
          },
        },
        '["j3"]',
      ),
      false,
      `skill-packages.outputs.application_result ${outcome}`,
    );
  }
});

test("the Error Feed suite keeps both reporter streams private, including on failure", (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "error-feed-streams-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(path.join(dir, "bin"));
  writeFileSync(
    path.join(dir, "bin/e2e"),
    `#!/bin/bash
phase=ran
for arg in "$@"; do [[ $arg != --list ]] || phase=listed; done
echo "private-out-$phase"
echo "private-err-$phase" >&2
[[ $phase != "$FAIL_PHASE" ]]
`,
    { mode: 0o755 },
  );
  const suite = workflow().jobs["error-feed"].steps.find(
    (step) => step.id === "suite",
  );
  // The step refuses to start once setup has used its 45-minute budget.
  const startBy = String(Math.floor(Date.now() / 1000) + 3600);
  const late = path.join(dir, "late");
  mkdirSync(late, { mode: 0o700 });
  const expired = spawnSync("bash", ["-ec", suite.run], {
    cwd: dir,
    encoding: "utf8",
    env: { PATH: process.env.PATH, ERROR_FEED_DIR: late, SUITE_START_BY: "1" },
  });
  assert.equal(expired.status, 1);
  assert.match(expired.stdout, /Setup exceeded 45 minutes/);
  assert.deepEqual(readdirSync(late), []);
  for (const phase of ["listed", "ran", "neither"]) {
    const privateDir = path.join(dir, phase);
    mkdirSync(privateDir, { mode: 0o700 });
    const run = spawnSync("bash", ["-ec", suite.run], {
      cwd: dir,
      encoding: "utf8",
      env: {
        PATH: process.env.PATH,
        ERROR_FEED_DIR: privateDir,
        FAIL_PHASE: phase,
        SUITE_START_BY: startBy,
      },
    });
    assert.equal(run.status, phase === "neither" ? 0 : 1);
    assert.doesNotMatch(run.stdout + run.stderr, /private-(out|err)-/);
    for (const step of phase === "listed" ? ["listed"] : ["listed", "ran"]) {
      assert.equal(
        readFileSync(path.join(privateDir, `${step}.log`), "utf8"),
        `private-out-${step}\nprivate-err-${step}\n`,
      );
    }
  }
});

test("the Error Feed legs cover 1..N, and each picks its share and keeps its own receipts", () => {
  const job = workflow().jobs["error-feed"];
  const legs = job.strategy.matrix.leg;
  assert.deepEqual(
    legs,
    Array.from({ length: legs.length }, (_, i) => i + 1),
  );
  assert.ok(legs.length > 1);
  assert.equal(job.strategy["fail-fast"], false);
  assert.equal(job.env.E2E_ERROR_FEED_LEG, `\${{ matrix.leg }}/${legs.length}`);
  assert.equal(job.name, `Error Feed E2E (\${{ matrix.leg }}/${legs.length})`);
  assert.equal(job.env.E2E_ERROR_FEED_ONLY, "1");
  // error-feed-receipt.test.mjs checks the real specs split into this many legs.
  const receiptTests = readFileSync(
    new URL("./error-feed-receipt.test.mjs", import.meta.url),
    "utf8",
  );
  assert.match(receiptTests, new RegExp(`^const LEGS = ${legs.length};$`, "m"));
  const upload = job.steps.find(
    (step) => step.name === "Upload only the case receipt",
  );
  // Upload names are unique in a run: one per leg and attempt, so a re-run keeps the failed receipt.
  assert.equal(
    upload.with.name,
    "error-feed-${{ github.run_id }}-${{ github.run_attempt }}-leg-${{ matrix.leg }}",
  );
  assert.equal(upload.with.overwrite, undefined);
  // Every leg's result, not just one, decides the gate: a matrix job succeeds only when each leg does.
  assert.equal(
    workflow().jobs["e2e-tests"].steps[2].env.ERROR_FEED,
    "${{ needs.error-feed.result }}",
  );
});

test("the Error Feed gate requires the exact selected outcome", () => {
  const gate = workflow().jobs["e2e-tests"].steps[2];
  assert.deepEqual(gate.env, {
    NEEDED: "${{ needs.changes.outputs.error_feed_needed }}",
    ERROR_FEED: "${{ needs.error-feed.result }}",
    RESTORED:
      "${{ needs.changes.outputs.error_feed_needed == 'true' && fromJSON(needs.changes.outputs.db || '{}')['error-feed'].restore == true }}",
    CONTROL: "${{ needs.error-feed-db-control.result }}",
  });
  // Legs that restored the saved dump pass only with their database control.
  for (const [RESTORED, CONTROL, passes] of [
    ["true", "success", true],
    ["false", "skipped", true],
    ["true", "skipped", false],
    ["true", "failure", false],
    ["false", "failure", false],
  ]) {
    const { status } = spawnSync("bash", ["-ec", gate.run], {
      env: {
        PATH: process.env.PATH,
        NEEDED: "true",
        ERROR_FEED: "success",
        RESTORED,
        CONTROL,
      },
    });
    assert.equal(status === 0, passes, `${RESTORED}/${CONTROL}`);
  }
  for (const NEEDED of ["true", "false", ""]) {
    for (const ERROR_FEED of [
      "success",
      "failure",
      "skipped",
      "cancelled",
      "",
    ]) {
      const { status } = spawnSync("bash", ["-ec", gate.run], {
        env: {
          PATH: process.env.PATH,
          NEEDED,
          ERROR_FEED,
          RESTORED: "false",
          CONTROL: "skipped",
        },
      });
      assert.equal(
        status === 0,
        (NEEDED === "true" && ERROR_FEED === "success") ||
          (NEEDED === "false" && ERROR_FEED === "skipped"),
        `${NEEDED}/${ERROR_FEED}`,
      );
    }
  }
});

test("the report job requires proof that the once-per-stack steps ran and passed", () => {
  const jobs = workflow().jobs;
  const step = (job, name) => job.steps.find((entry) => entry.name === name);
  // What a re-run of the report job downloads from the attempt that made it
  // must outlive the days in which a failed run is still re-run.
  for (const name of ["Upload blob report", "Upload the once-per-stack record"])
    assert.ok(step(jobs.e2e, name).with["retention-days"] >= 14, name);
  // The record names the three steps by their real outcomes.
  const record = step(jobs.e2e, "Record the once-per-stack steps");
  assert.equal(
    record.if,
    "${{ !cancelled() && env.E2E_LAST_SHARD == 'true' }}",
  );
  assert.deepEqual(record.env, {
    CATALOG: "${{ steps.catalog.outcome }}",
    SDK_PYTHON: "${{ steps.sdk-python.outcome }}",
    SDK_TYPESCRIPT: "${{ steps.sdk-typescript.outcome }}",
    SDK_SHA: "${{ steps.sdk-ref.outputs.ref }}",
    TOTAL: "${{ matrix.total }}",
  });
  assert.equal(step(jobs.e2e, "Flow catalog is current").id, "catalog");
  assert.equal(step(jobs.e2e, "Python SDK live suite").id, "sdk-python");
  assert.equal(
    step(jobs.e2e, "TypeScript SDK live suite").id,
    "sdk-typescript",
  );
  const upload = step(jobs.e2e, "Upload the once-per-stack record");
  assert.equal(
    upload.with.name,
    "once-per-stack-${{ matrix.stack }}-attempt-${{ github.run_attempt }}",
  );
  assert.equal(upload.with["if-no-files-found"], "error");
  // Report job uses sparse checkout of e2e/ only (no full monorepo checkout).
  const checkout = jobs.report.steps.find((entry) =>
    entry.uses?.startsWith("actions/checkout@"),
  );
  assert.equal(checkout.with["sparse-checkout"], "e2e");
  // A missing record fails the download; a record with a skip fails the check.
  const download = step(
    jobs.report,
    "Download verified shard and once-per-stack receipts",
  );
  assert.match(download.run, /\bnode scripts\/shard-report\.mjs receipts\b/);
  assert.match(download.run, /\bnpx playwright test --list --reporter json\b/);
  assert.match(
    download.run,
    /\bnpx playwright merge-reports --reporter html,json all-blob-reports\b/,
  );
  assert.equal(download.if, undefined);
  // Overlapped receipts + merge-reports + playwright --list must fail closed if
  // ANY of the three commands exits non-zero.
  const overlapDir = mkdtempSync(path.join(tmpdir(), "e2e-report-overlap-"));
  try {
    mkdirSync(path.join(overlapDir, "bin"));
    writeFileSync(
      path.join(overlapDir, "bin", "node"),
      '#!/usr/bin/env bash\nexit "${FAKE_RECEIPTS_RC:-0}"\n',
      { mode: 0o755 },
    );
    writeFileSync(
      path.join(overlapDir, "bin", "npx"),
      '#!/usr/bin/env bash\nif [[ "$*" == *"--list"* ]]; then exit "${FAKE_LIST_RC:-0}"; fi\nexit "${FAKE_MERGE_RC:-0}"\n',
      { mode: 0o755 },
    );
    for (const [rcReceipts, rcMerge, rcList, expected] of [
      [0, 0, 0, 0],
      [7, 0, 0, 7],
      [0, 8, 0, 8],
      [0, 0, 9, 9],
      [7, 0, 9, 7],
    ]) {
      const res = spawnSync("bash", ["-euo", "pipefail", "-c", download.run], {
        encoding: "utf8",
        env: {
          ...process.env,
          PATH: `${path.join(overlapDir, "bin")}${path.delimiter}${process.env.PATH}`,
          FAKE_RECEIPTS_RC: String(rcReceipts),
          FAKE_MERGE_RC: String(rcMerge),
          FAKE_LIST_RC: String(rcList),
        },
      });
      assert.equal(
        res.status,
        expected,
        `receipts=${rcReceipts} merge=${rcMerge} list=${rcList}: ${res.stderr}`,
      );
    }
  } finally {
    rmSync(overlapDir, { recursive: true, force: true });
  }
  const check = step(
    jobs.report,
    "The flow catalog check and the SDK suites ran and passed",
  );
  assert.equal(check.if, undefined);
  const dir = mkdtempSync(path.join(tmpdir(), "e2e-once-test-"));
  try {
    mkdirSync(path.join(dir, "once-per-stack"));
    const outcomes = (catalog, python, typescript) => ({
      flow_catalog_check: catalog,
      python_sdk_suite: python,
      typescript_sdk_suite: typescript,
    });
    for (const [content, passes] of [
      [outcomes("success", "success", "success"), true],
      [outcomes("success", "skipped", "success"), false],
      [outcomes("skipped", "skipped", "skipped"), false],
      [outcomes("success", "success", "failure"), false],
      [{ flow_catalog_check: "success" }, false],
      [{ a: "success", b: "success", c: "success" }, false],
      [{}, false],
    ]) {
      writeFileSync(
        path.join(dir, "once-per-stack", "record.json"),
        JSON.stringify({ outcomes: content }),
      );
      const run = spawnSync(
        "bash",
        ["--noprofile", "--norc", "-eo", "pipefail", "-c", check.run],
        { cwd: dir, encoding: "utf8" },
      );
      assert.equal(run.status === 0, passes, JSON.stringify(content));
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("one run uses one date for the quarantine filter", () => {
  const jobs = workflow().jobs;
  for (const job of [jobs.e2e, jobs.report]) {
    assert.equal(
      job.env.E2E_QUARANTINE_TODAY,
      "${{ needs.changes.outputs.today }}",
    );
  }
  const saved = { ...process.env };
  try {
    delete process.env.E2E_INCLUDE_QUARANTINED;
    process.env.E2E_LIVE_LLM = "1";
    process.env.E2E_QUARANTINE_TODAY = "2026-11-21";
    // The committed file decides the pattern; with no entry there is none.
    const pattern = grepInvertPattern();
    assert.ok(pattern === undefined || pattern instanceof RegExp);
    process.env.E2E_QUARANTINE_TODAY = "tomorrow";
    assert.throws(() => grepInvertPattern(), /E2E_QUARANTINE_TODAY/);
  } finally {
    process.env = saved;
  }
});

// Trimmed from run 45034667773 (one attempt, six shards): each job's own
// build has its own digest; the pulled images were the same on every shard.
const BUILT_DIGESTS = [
  "futureagi/future-agi@sha256:c6788e915a5eb6e6f7b316b00a875314224374d8118a67a65ac9cec95e16310c",
  "futureagi/future-agi@sha256:ed3f275ec2c5318327acdbab48e3ddb043daf72c325d3e99612d26b39c024021",
  "futureagi/future-agi@sha256:5ce2bddd0adf0916d07d90e3472b146e1cf94de6e7ae0abd4e24c49616d92b40",
];
const PULLED_LATEST =
  "futureagi/future-agi@sha256:5299263cf2029419b301d6fe7dd401e5d21bdc3011da832928ccb57dea9f99fe";
const PULLED_POSTGRES =
  "postgres@sha256:3950ad7c3148ca2175ef1b6c36c9efbf78957ae8fbe8b3a5d7c35af50500382f";
const stackRecord = (built, postgres = PULLED_POSTGRES) => [
  { ref: "futureagi/future-agi:e2e-ci", built: true, digests: [built] },
  {
    ref: "futureagi/future-agi:latest",
    built: false,
    digests: [PULLED_LATEST],
  },
  { ref: "postgres:16", built: false, digests: [postgres] },
];

test("shards from different attempts join one report only with the same pulled images", () => {
  const moved = "postgres@sha256:" + "b".repeat(64);
  const [a, b, c] = BUILT_DIGESTS;
  // The real one-attempt run: only the job-built images differ, and they are
  // never compared, on one attempt or across attempts.
  checkStackImages([stackRecord(a), stackRecord(b), stackRecord(c)], [1, 1, 1]);
  checkStackImages([stackRecord(a), stackRecord(b), stackRecord(c)], [2, 1, 2]);
  // The attachment byte store is built on every shard too, so a re-run shard
  // with its own build joins; not marked built, it would be drift.
  const store = (digest, built = true) => ({
    ref: "futureagi-e2e-attachments-s3:e2e-ci",
    built,
    digests: [`futureagi-e2e-attachments-s3@sha256:${digest.repeat(64)}`],
  });
  checkStackImages(
    [
      [...stackRecord(a), store("1")],
      [...stackRecord(b), store("2")],
    ],
    [1, 2],
  );
  assert.throws(
    () =>
      checkStackImages(
        [
          [...stackRecord(a), store("1", false)],
          [...stackRecord(b), store("2", false)],
        ],
        [1, 2],
      ),
    /\(futureagi-e2e-attachments-s3:e2e-ci\)/,
  );
  // Shards of one attempt ran together: a mutable tag that moved between two
  // of them does not fail the run (as before re-run shards could join).
  checkStackImages(
    [stackRecord(a), stackRecord(b, moved), stackRecord(c)],
    [1, 1, 1],
  );
  assert.throws(
    () =>
      checkStackImages(
        [stackRecord(a), stackRecord(b, moved), stackRecord(c)],
        [1, 2, 1],
      ),
    /shards ran different pulled images \(postgres:16\); rerun all jobs/,
  );
  // A pulled image only one shard ran is drift too.
  const redis = { ref: "redis:7", built: false, digests: ["redis@sha256:c"] };
  assert.throws(
    () =>
      checkStackImages([stackRecord(a), [...stackRecord(b), redis]], [2, 1]),
    /\(redis:7\)/,
  );
  // Every record is validated on every run, including the built marker.
  for (const bad of [
    [],
    [{ ref: 1, built: false, digests: [] }],
    [{ ref: "x", built: false }],
    [{ ref: "x", built: false, digests: [1] }],
    [{ ref: "x", digests: [] }],
    [{ ref: "x", built: "true", digests: [] }],
  ])
    assert.throws(
      () => checkStackImages([bad], [1]),
      /invalid stack image record/,
    );
  for (const attempts of [[], [0], [1, 1], ["1"]])
    assert.throws(
      () => checkStackImages([stackRecord(a)], attempts),
      /invalid shard attempts/,
    );
});

test("receipts take each shard from the attempt that ran it and the stack record from the last shard's", () => {
  // Drives `shard-report.mjs receipts` against fake gh, unzip and sha256sum.
  const root = mkdtempSync(path.join(tmpdir(), "e2e-receipts-test-"));
  const tool = (name, body) =>
    writeFileSync(
      path.join(root, "bin", name),
      `#!/usr/bin/env node\n${body}\n`,
      { mode: 0o755 },
    );
  mkdirSync(path.join(root, "bin"));
  tool(
    "gh",
    `const fs = require("node:fs");
const url = process.argv[process.argv.length - 1];
const store = process.env.FAKE_STORE;
const zip = /\\/artifacts\\/(\\d+)\\/zip$/.exec(url);
if (zip) process.stdout.write(fs.readFileSync(store + "/" + zip[1]));
else if (url.includes("/jobs?")) process.stdout.write(fs.readFileSync(store + "/jobs.json"));
else if (url.includes("/artifacts?")) process.stdout.write(fs.readFileSync(store + "/artifacts.json"));
else process.exit(3);`,
  );
  tool(
    "unzip",
    `const fs = require("node:fs");
const [flag, file, member] = process.argv.slice(2);
const archive = JSON.parse(fs.readFileSync(file, "utf8"));
if (flag === "-Z1") process.stdout.write(archive.member + "\\n");
else if (flag === "-p" && member === archive.member) process.stdout.write(archive.content);
else process.exit(9);`,
  );
  tool(
    "sha256sum",
    `const file = process.argv[2];
const hash = require("node:crypto").createHash("sha256").update(require("node:fs").readFileSync(file)).digest("hex");
process.stdout.write(hash + "  " + file + "\\n");`,
  );
  const job = (i, attempt, ran = attempt) => ({
    name: `e2e (distributed, ${i}/3)`,
    run_attempt: attempt,
    started_at: `2026-11-22T0${ran}:00:00Z`,
    completed_at: `2026-11-22T0${ran}:30:00Z`,
  });
  // `ran` lists, per attempt, the shards that ran in it; `images` gives a
  // shard's record for the attempt that ran it.
  const receipts = (name, ran, images) => {
    const dir = path.join(root, name);
    const store = path.join(dir, "store");
    const work = path.join(dir, "work");
    mkdirSync(store, { recursive: true });
    mkdirSync(work);
    const jobs = [];
    const artifacts = [];
    const put = (artifact, member, content) => {
      const bytes = Buffer.from(JSON.stringify({ member, content }));
      const id = 100 + artifacts.length;
      writeFileSync(path.join(store, String(id)), bytes);
      artifacts.push({
        id,
        name: artifact,
        expired: false,
        digest: `sha256:${createHash("sha256").update(bytes).digest("hex")}`,
      });
    };
    const last = [];
    ran.forEach((shards, index) => {
      const attempt = index + 1;
      for (let i = 1; i <= 3; i++) {
        if (shards.includes(i)) {
          last[i] = attempt;
          jobs.push(job(i, attempt));
          put(
            `blob-report-distributed-${i}-attempt-${attempt}`,
            `report-${i}-of-3.zip`,
            `blob ${i} attempt ${attempt}`,
          );
          put(
            `stack-images-distributed-${i}-attempt-${attempt}`,
            "images.json",
            JSON.stringify(images(i, attempt)),
          );
          if (i === 3)
            put(
              `once-per-stack-distributed-attempt-${attempt}`,
              "record.json",
              JSON.stringify({
                run: "77",
                sha: "a".repeat(40),
                stack: "distributed",
                total: 3,
                attempt,
                date: "2026-11-22",
                sdk: "b".repeat(40),
              }),
            );
        } else jobs.push(job(i, attempt, last[i]));
      }
    });
    writeFileSync(path.join(store, "jobs.json"), JSON.stringify([{ jobs }]));
    writeFileSync(
      path.join(store, "artifacts.json"),
      JSON.stringify([{ artifacts }]),
    );
    const run = spawnSync(
      process.execPath,
      [
        fileURLToPath(new URL("./shard-report.mjs", import.meta.url)),
        "receipts",
      ],
      {
        cwd: work,
        encoding: "utf8",
        env: {
          ...process.env,
          PATH: `${path.join(root, "bin")}${path.delimiter}${process.env.PATH}`,
          FAKE_STORE: store,
          GITHUB_REPOSITORY: "owner/repo",
          GITHUB_RUN_ID: "77",
          GITHUB_SHA: "a".repeat(40),
          E2E_STACK: "distributed",
          SHARD_TOTAL: "3",
          E2E_QUARANTINE_TODAY: "2026-11-22",
          // The attempt the report job runs in: the last one.
          GITHUB_RUN_ATTEMPT: String(ran.length),
        },
      },
    );
    const read = (file) => readFileSync(path.join(work, file), "utf8");
    return { ...run, read };
  };
  const moved = "postgres@sha256:" + "b".repeat(64);
  const own = (i, attempt) => stackRecord(BUILT_DIGESTS[(i + attempt) % 3]);
  try {
    // Re-run failed jobs re-ran shard 1 and the last shard; shard 2 is carried
    // over from attempt 1. Each job rebuilt its images; the pulls match.
    const mixed = receipts(
      "mixed",
      [
        [1, 2, 3],
        [1, 3],
      ],
      own,
    );
    assert.equal(mixed.status, 0, mixed.stderr);
    assert.equal(
      mixed.read("all-blob-reports/report-1-of-3.zip"),
      "blob 1 attempt 2",
    );
    assert.equal(
      mixed.read("all-blob-reports/report-2-of-3.zip"),
      "blob 2 attempt 1",
    );
    assert.equal(
      mixed.read("all-blob-reports/report-3-of-3.zip"),
      "blob 3 attempt 2",
    );
    assert.equal(
      JSON.parse(mixed.read("once-per-stack/record.json")).attempt,
      2,
    );
    assert.match(
      mixed.stdout,
      /stack-images-distributed-2-attempt-1: attempt 1/,
    );
    assert.match(
      mixed.stdout,
      /once-per-stack-distributed-attempt-2: attempt 2/,
    );
    // The same re-run after a mutable tag moved: the report says to rerun all.
    const drift = receipts(
      "drift",
      [
        [1, 2, 3],
        [1, 3],
      ],
      (i, attempt) =>
        attempt === 2
          ? stackRecord(BUILT_DIGESTS[i % 3], moved)
          : own(i, attempt),
    );
    assert.notEqual(drift.status, 0);
    assert.match(
      drift.stderr,
      /shards ran different pulled images \(postgres:16\); rerun all jobs/,
    );
    // One attempt: the tag moved between two shards, and the run still passes.
    const single = receipts("single", [[1, 2, 3]], (i) =>
      i === 2 ? stackRecord(BUILT_DIGESTS[1], moved) : own(i, 1),
    );
    assert.equal(single.status, 0, single.stderr);
    assert.equal(
      JSON.parse(single.read("once-per-stack/record.json")).attempt,
      1,
    );
    // A record without the built marker fails even on one attempt.
    const unmarked = receipts("unmarked", [[1, 2, 3]], (i) =>
      own(i, 1).map(({ built, ...row }) => (i === 3 ? row : { built, ...row })),
    );
    assert.notEqual(unmarked.status, 0);
    assert.match(unmarked.stderr, /invalid stack image record for shard 3/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("both workflows record and upload each shard's pulled images under one name", () => {
  const steps = (file) => {
    const text = readFileSync(
      new URL(`../../.github/workflows/${file}`, import.meta.url),
      "utf8",
    );
    const start = text.indexOf(
      "      - name: Record the stack's pulled images\n",
    );
    const end = text.indexOf("      - name: Upload blob report\n");
    assert.ok(start > 0 && end > start, file);
    return text.slice(start, end);
  };
  const ci = steps("e2e-ci.yml");
  assert.equal(steps("e2e-stack-profile.yml"), ci);
  assert.ok(
    ci.includes(
      "name: stack-images-${{ matrix.stack }}-${{ matrix.shard }}-attempt-${{ github.run_attempt }}",
    ),
  );
  const report = readFileSync(
    new URL("./shard-report.mjs", import.meta.url),
    "utf8",
  );
  assert.ok(
    report.includes("`stack-images-${stack}-${i}-attempt-${attempts[i - 1]}`"),
  );
  assert.ok(report.includes("checkStackImages(images, attempts);"));
  // Every image a build tags is marked built in the record. E2E CI builds
  // five from e2e/stack/docker-bake.hcl, wraps two of them, and builds the
  // attachment byte store.
  for (const [file, count] of [
    ["e2e-ci.yml", 3],
    ["e2e-stack-profile.yml", 6],
    ["../../e2e/stack/docker-bake.hcl", 5],
  ]) {
    const text = readFileSync(
      new URL(`../../.github/workflows/${file}`, import.meta.url),
      "utf8",
    );
    const tagged = new Set(
      [
        ...text.matchAll(
          /(?:tags: |-t "|tags\s*=\s*\[")(futureagi[a-z0-9/-]*):(?:\$\{\{ env\.IMAGE_TAG \}\}|\$IMAGE_TAG|\$\{IMAGE_TAG\})/g,
        ),
      ].map((m) => m[1]),
    );
    assert.equal(tagged.size, count, file);
    for (const repo of tagged)
      assert.ok(ci.includes(`"${repo}:$IMAGE_TAG"`), `${file}: ${repo}`);
  }
  assert.ok(
    ci.includes(
      'if [[ $E2E_STACK == standalone ]]; then built+=("futureagi/standalone:$IMAGE_TAG"); fi',
    ),
  );
  assert.ok(
    ci.includes(
      'if [[ $BUILD_BACKEND == true && $E2E_STACK == distributed ]]; then built+=("futureagi-e2e-attachments-s3:$IMAGE_TAG"); fi',
    ),
  );
});

test("receipts read the jobs listing thirty to a page", () => {
  // GitHub answered per_page=100 with HTTP 502 on large runs while
  // per_page=30 returned every job, so the listing asks for 30.
  assert.equal(JOBS_PAGE_SIZE, 30);
  const source = readFileSync(
    fileURLToPath(new URL("./shard-report.mjs", import.meta.url)),
    "utf8",
  );
  assert.match(source, /jobs\?filter=all&per_page=\$\{JOBS_PAGE_SIZE\}/);
  assert.doesNotMatch(source, /jobs\?[^`"]*per_page=100/);
});

test("E2E stack pins every node:22-alpine image reference to one digest", () => {
  const files = [
    "../stack/docker-compose.e2e.yml",
    "../stack/docker-compose.standalone-e2e.yml",
    "../stack/frontend/Dockerfile",
  ];
  const digests = new Set();
  for (const rel of files) {
    const text = readFileSync(new URL(rel, import.meta.url), "utf8");
    const refs = [...text.matchAll(/\S*node:22-alpine\S*/g)].map((m) => m[0]);
    assert.ok(refs.length > 0, `expected node:22-alpine in ${rel}`);
    for (const ref of refs) {
      const m = ref.match(
        /^mirror\.gcr\.io\/library\/node:22-alpine@(sha256:[0-9a-f]{64})$/,
      );
      assert.ok(m, `unpinned node:22-alpine reference in ${rel}: ${ref}`);
      digests.add(m[1]);
    }
  }
  assert.equal(
    digests.size,
    1,
    `expected one shared digest, got ${[...digests]}`,
  );
});
