import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

// Sharding by measured duration. Playwright's own --shard splits by test COUNT
// in file order. Here the harness specs are most of the tests and almost none
// of the time, so --shard puts nearly every flow into the first shard.
//
// E2E_SHARD=k/N runs the spec files this plan gives shard k. The plan is a pure
// function of the checkout (the spec files on disk and .test-durations.json)
// and of one answer the run's plan job gives every leg alike (E2E_DB_RESTORES,
// below), so every shard of a run computes the same split and a re-run of
// failed legs repeats it. The Error Feed legs (errorFeedLegSpecs) are planned
// the same way from the entitled specs on disk and .error-feed-durations.json.

/** Where specs live. playwright.config.ts builds its testMatch from this list. */
export const SPEC_ROOTS = ['flows', 'harness'];
export const SPEC_GLOBS = SPEC_ROOTS.map(root => `${root}/**/*.spec.ts`);

const E2E_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const DURATIONS_FILE = path.join(E2E_DIR, '.test-durations.json');

/** Every spec file under the roots, as sorted paths relative to e2e/. */
export function listSpecFiles(dir: string = E2E_DIR): string[] {
  const files: string[] = [];
  const walk = (relative: string) => {
    for (const entry of readdirSync(path.join(dir, relative), { withFileTypes: true })) {
      const child = `${relative}/${entry.name}`;
      if (entry.isDirectory()) walk(child);
      else if (entry.name.endsWith('.spec.ts')) files.push(child);
    }
  };
  for (const root of SPEC_ROOTS) walk(root);
  return files.sort();
}

const ERROR_FEED_FIXTURE_IMPORT = /\bfrom\s*['"][^'"\n]*\/error-feed-fixtures(?:\.ts)?['"]/;
const ERROR_FEED_STACK_GUARD = /\bE2E_STACK\s*!==?\s*['"]error-feed['"]/;
const LINE_COMMENT = /\/\/[^\n]*/g;
const BLOCK_COMMENT = /\/\*[\s\S]*?\*\//g;
const FLOW_AREA_ERROR_FEED = /\barea\s*:\s*['"]error-feed['"]/g;

function isEntitledErrorFeedSource(file: string, source: string): boolean {
  if (ERROR_FEED_FIXTURE_IMPORT.test(source)) return true;
  if (!file.startsWith('flows/error-feed/') && !file.startsWith('harness/')) return false;
  return ERROR_FEED_STACK_GUARD.test(source);
}

/**
 * Spec files that read E2E_STACK and reference the 'error-feed' stack without
 * using the recognized error-feed-fixtures import (or recognized guard under
 * flows/error-feed/ or harness/). Such specs would skip silently in ordinary CI
 * and escape error-feed-cases.json reconciliation.
 */
export function findUnrecognizedErrorFeedStackGuards(dir: string = E2E_DIR): string[] {
  return listSpecFiles(dir).filter(file => {
    const source = readFileSync(path.join(dir, file), 'utf8');
    if (isEntitledErrorFeedSource(file, source)) return false;
    const stripped = source
      .replace(BLOCK_COMMENT, '')
      .replace(LINE_COMMENT, '')
      .replace(FLOW_AREA_ERROR_FEED, '');
    return /\bE2E_STACK\b/.test(stripped) && /['"]error-feed['"]/.test(stripped);
  });
}

// Independently of the case manifest, select specs using the entitled auto-fixture
// or an explicit stack guard. Importing the profile validator alone needs no stack.
export function listEntitledErrorFeedSpecs(dir: string = E2E_DIR): string[] {
  const unrecognized = findUnrecognizedErrorFeedStackGuards(dir);
  if (unrecognized.length) {
    throw new Error(
      `shard: unrecognized E2E_STACK error-feed guard(s) in ${unrecognized.join(', ')}; `
      + 'import error-feed-fixtures and register the spec in e2e/error-feed-cases.json',
    );
  }
  return listSpecFiles(dir).filter(file =>
    isEntitledErrorFeedSource(file, readFileSync(path.join(dir, file), 'utf8')),
  );
}

const SET_TIMEOUT = /\btest\.setTimeout\(\s*(\d[\d_]*)\s*\)/g;

/**
 * An Error Feed spec's budget: the sum of the budgets its tests set with
 * test.setTimeout, or Playwright's 120 s default when it sets none. The legs
 * are weighted by it only when .error-feed-durations.json records none of the
 * entitled specs (see errorFeedSpecWeights).
 */
export function errorFeedSpecWeight(source: string): number {
  let total = 0;
  for (const match of source.matchAll(SET_TIMEOUT)) total += Number(match[1].replaceAll('_', ''));
  return total > 0 ? total : 120_000;
}

/**
 * Seconds of test time per entitled Error Feed spec. These specs never run on
 * the ordinary legs, so .test-durations.json has no time for them. The means
 * are Playwright's result.duration from the case receipts of four green dev
 * runs (47764934392, 47764814199, 47764689668, 47764229953), rounded to whole
 * seconds; a spec's time is the sum of its cases.
 */
const ERROR_FEED_DURATIONS_FILE = '.error-feed-durations.json';

const recorded = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value > 0;

/**
 * Each spec's weight for splitting the entitled specs into legs. When the
 * durations file records any of `files`, the weights are those seconds only:
 * planShards counts a spec without one (a new spec) as the median spec. When
 * it records none of them, or does not exist, every spec weighs its
 * setTimeout budgets instead, so the two units are never mixed. A file that
 * is not an object of spec file to seconds is an error.
 */
export function errorFeedSpecWeights(files: string[], dir: string = E2E_DIR,
  durationsFile: string = path.join(dir, ERROR_FEED_DURATIONS_FILE)): Record<string, number> {
  const durations: Record<string, number> = existsSync(durationsFile) ? readDurations(durationsFile) : {};
  const weights: Record<string, number> = {};
  if (files.some(file => recorded(durations[file]))) {
    for (const file of files) if (recorded(durations[file])) weights[file] = durations[file];
    return weights;
  }
  for (const file of files) weights[file] = errorFeedSpecWeight(readFileSync(path.join(dir, file), 'utf8'));
  return weights;
}

/**
 * E2E_ERROR_FEED_LEG=k/N runs leg k's share of the entitled Error Feed specs.
 * The split is planShards over the spec files on disk, weighted by
 * errorFeedSpecWeights (their recorded seconds, else their budgets), so every
 * leg of a run computes the same plan from the checkout and each spec runs on
 * exactly one leg. Unset means one leg with every spec (local runs). A leg
 * with no specs is an error, never an empty green run.
 */
export function errorFeedLegSpecs(value: string | undefined = process.env.E2E_ERROR_FEED_LEG,
  dir: string = E2E_DIR, durationsFile: string = path.join(dir, ERROR_FEED_DURATIONS_FILE)): string[] {
  const files = listEntitledErrorFeedSpecs(dir);
  const leg = parseShard(value);
  if (!leg || leg.total === 1) return files;
  const special = files.find(file => /[*?[\]{}()!\\]/.test(file));
  if (special) throw new Error(`shard: spec path "${special}" contains a glob character`);
  const mine = planShards(files, errorFeedSpecWeights(files, dir, durationsFile), leg.total)[leg.index - 1];
  if (!mine.length) throw new Error(`shard: Error Feed leg ${value} has no spec files (${files.length} in total)`);
  return mine;
}

/** Seconds of test time per spec file, as scripts/shard-report.mjs recorded them. */
export function readDurations(file: string = DURATIONS_FILE): Record<string, number> {
  const parsed: unknown = JSON.parse(readFileSync(file, 'utf8'));
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`shard: ${file} must be an object of spec file to seconds`);
  }
  return parsed as Record<string, number>;
}

/**
 * In a run whose legs restore a saved database (futureagi/.ci/e2e_db.py), two
 * legs do work the others do not: shard 2 still boots from zero, and shard 3
 * compares the saved dump with a fresh migrate after its suite. Each starts
 * with that work as load, in the unit of .test-durations.json (two workers:
 * about 2.1 per second of wall time), so it gets fewer tests and the legs end
 * together. Measured on the stack it is used on; a stack without an entry
 * splits evenly.
 */
export const DB_REUSE_LOADS: Record<string, Record<number, number>> = {
  // Post-#7986/#8395/#8402, measured across green runs 48615453146 & 48615152391
  // at 1.924 dist-units/s (2 workers):
  // shard 2 cold-boot delta over restore+boot: 93.3, 52.7 s (mean 73.0 s -> 140);
  // shard 3 dump compare: 106, 94 s (mean 100.0 s -> 195).
  distributed: { 2: 140, 3: 195 },
  // Same two runs at 2.182 dist-units/s (3 workers, 1.339x stand/dist per-spec ratio):
  // shard 2 cold-boot delta over restore+boot: 72.0, 79.8 s (mean 75.9 s -> 165);
  // shard 3 dump compare: 122, 127 s (mean 124.5 s -> 270).
  standalone: { 2: 165, 3: 270 },
};

export const LAST_SHARD_LOADS: Record<string, number> = {
  // Once-per-stack work on the last shard (E2E_LAST_SHARD=true): Flow catalog
  // + SDK install + Py/TS SDK live suites. Baseline from 48615453146 &
  // 48615152391 minus the measured Flow catalog speedup on 48711220146
  // (distributed: 91.5 -> 34 s = -57.5 s -> 308 s at 1.924 u/s -> 590;
  // standalone: 81 -> 45 s = -36 s -> 285 s at 2.182 u/s -> 625).
  distributed: 590,
  standalone: 625,
};

/**
 * The load each shard starts with: the last shard always carries the
 * once-per-stack catalog + SDK live suite load, and a restoring run adds the
 * cold-boot (shard 2) and dump-compare (shard 3) offsets.
 */
export function startingLoads(total: number, stack: string | undefined = process.env.E2E_STACK,
  restores: string | undefined = process.env.E2E_DB_RESTORES): number[] {
  const loads: number[] = new Array(total).fill(0);
  const key = stack ?? 'distributed';
  if (total >= 2) {
    loads[total - 1] += LAST_SHARD_LOADS[key] ?? 0;
  }
  // A run restores only when it has both of those legs (three or more).
  if (restores === 'true' && total >= 3) {
    for (const [shard, load] of Object.entries(DB_REUSE_LOADS[key] ?? {})) {
      loads[Number(shard) - 1] += load;
    }
  }
  return loads;
}

const STANDALONE_FILE_SKIP = /^test\.skip\(\s*process\.env\.E2E_STACK\s*===\s*['"]standalone['"]/m;

/** Spec files that unconditionally skip themselves on the standalone stack. */
export function listStandaloneSkippedSpecs(dir: string = E2E_DIR, files: string[] = listSpecFiles(dir)): string[] {
  return files.filter(file => STANDALONE_FILE_SKIP.test(readFileSync(path.join(dir, file), 'utf8')));
}

/**
 * Spec files whose tests are completely owned by the dedicated Skills cohorts
 * (scripts/skills-coverage.json). Under SKILLS_COHORT=ordinary Playwright filters
 * them out via grep, so they contribute zero test duration to ordinary shards.
 */
export function listSkillsCohortOnlySpecs(dir: string = E2E_DIR, files: string[] = listSpecFiles(dir)): string[] {
  const manifestPath = path.join(dir, 'scripts', 'skills-coverage.json');
  if (!existsSync(manifestPath)) return [];
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf8')) as Record<string, string[]>;
  const ownedIds = new Set<string>();
  const ownedFiles = new Set<string>();
  for (const entries of Object.values(manifest)) {
    for (const entry of entries) {
      if (entry.includes(' › ')) ownedFiles.add(entry.split(' › ', 1)[0]);
      else ownedIds.add(entry);
    }
  }
  return files.filter(file => {
    if (file.startsWith('flows/skills/') || ownedFiles.has(file)) return true;
    const source = readFileSync(path.join(dir, file), 'utf8');
    const ids = [...source.matchAll(/\bid:\s*['"]([A-Z]+-E2E-\d+)['"]/g)].map(m => m[1]);
    return ids.length > 0 && ids.every(id => ownedIds.has(id));
  });
}

/**
 * Splits `files` into `total` groups of similar duration. Every file lands in
 * exactly one group. A file without a recorded duration (a new spec) counts as
 * the median file, so it runs without waiting for the durations to be refreshed.
 * `starting` is load a group carries before any file (see startingLoads). It
 * is halved until every group has a file, if there are enough files: loads
 * measured on today's suite must not leave a leg of a smaller one empty.
 */
export function planShards(files: string[], durations: Record<string, number>, total: number,
  starting: number[] = []): string[][] {
  if (!Number.isInteger(total) || total < 1) throw new Error(`shard: invalid shard count ${total}`);
  if (new Set(files).size !== files.length) throw new Error('shard: duplicate spec file');
  const known = files.map(file => durations[file]).filter(value => Number.isFinite(value) && value > 0)
    .sort((a, b) => a - b);
  const median = known.length ? known[Math.floor(known.length / 2)] : 1;
  const weight = (file: string) => {
    const value = durations[file];
    return Number.isFinite(value) && value >= 0 ? value : median;
  };
  // Longest first, each to the least loaded group. Ties break by path and by
  // group index, so the result does not depend on the input order.
  const ordered = [...files].sort((a, b) => weight(b) - weight(a) || (a < b ? -1 : a > b ? 1 : 0));
  const split = (loads: number[]) => {
    const groups: string[][] = Array.from({ length: total }, () => []);
    const load: number[] = Array.from({ length: total }, (_, index) => loads[index] ?? 0);
    let zeroCursor = 0;
    for (const file of ordered) {
      const w = weight(file);
      if (w === 0) {
        groups[zeroCursor % total].push(file);
        zeroCursor += 1;
        continue;
      }
      const target = load.indexOf(Math.min(...load));
      groups[target].push(file);
      load[target] += w;
    }
    return groups;
  };
  let loads = starting;
  let groups = split(loads);
  while (files.length >= total && groups.some(group => !group.length) && loads.some(value => value > 0)) {
    loads = loads.map(value => (value < 1 ? 0 : value / 2));
    groups = split(loads);
  }
  return groups.map(group => group.sort());
}

export interface Shard { index: number; total: number }

/** Parses E2E_SHARD ("2/4"). Unset or empty means the suite is not sharded. */
export function parseShard(value: string | undefined): Shard | undefined {
  if (!value) return undefined;
  const match = /^([1-9]\d*)\/([1-9]\d*)$/.exec(value);
  const index = Number(match?.[1]);
  const total = Number(match?.[2]);
  if (!match || index > total) throw new Error(`shard: E2E_SHARD must be k/N with 1 <= k <= N, got "${value}"`);
  return { index, total };
}

/**
 * The testMatch for this process: undefined when the suite is not sharded
 * (Playwright then uses SPEC_GLOBS), else this shard's spec files. A shard
 * with no files is an error, never an empty green run.
 */
export function shardTestMatch(value: string | undefined = process.env.E2E_SHARD, dir: string = E2E_DIR,
  durationsFile: string = DURATIONS_FILE, starting?: number[]): string[] | undefined {
  const shard = parseShard(value);
  if (!shard || shard.total === 1) return undefined;
  const stack = process.env.E2E_STACK ?? 'distributed';
  let files = listSpecFiles(dir);
  // Entitled Error Feed specs are excluded via testIgnore on ordinary stacks
  // (playwright.config.ts); drop them here too so they add no phantom load.
  if (stack !== 'error-feed' && !process.env.E2E_INCLUDE_ERROR_FEED_STACK) {
    const entitled = new Set(listEntitledErrorFeedSpecs(dir));
    files = files.filter(file => !entitled.has(file));
  }
  // testMatch entries are globs; a spec path must match itself and nothing else.
  const special = files.find(file => /[*?[\]{}()!\\]/.test(file));
  if (special) throw new Error(`shard: spec path "${special}" contains a glob character`);
  const durations: Record<string, number> = { ...readDurations(durationsFile) };
  // Skipped/cohort-filtered specs stay assigned to a shard so listed-vs-merged
  // parity holds, but carry zero weight so they do not skew real shard loads.
  if (stack === 'standalone') {
    for (const file of listStandaloneSkippedSpecs(dir, files)) durations[file] = 0;
  }
  if (process.env.SKILLS_COHORT === 'ordinary') {
    for (const file of listSkillsCohortOnlySpecs(dir, files)) durations[file] = 0;
  }
  const mine = planShards(files, durations, shard.total,
    starting ?? startingLoads(shard.total))[shard.index - 1];
  if (!mine.length) throw new Error(`shard: ${value} has no spec files (${files.length} files in total)`);
  return mine;
}
