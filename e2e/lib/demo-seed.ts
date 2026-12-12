// The demo workspace for every e2e org minted on the local Standalone stack.
// POST /accounts/e2e/clean-signup/ signs up with first_signup(seed_demo_data=False),
// so a provisioned org starts empty; provisionActor (lib/provisioning.ts) then STARTS
// the product's own operator command inside the API container and returns at once:
//   bin/e2e compose exec -T app env NO_STARTUP_DB_MUTATIONS=<runner value, or false>
//     python manage.py seed_demo_workspace --org <uuid> --json
// (futureagi/accounts/management/commands/seed_demo_workspace.py; without --wait it
// queues the seed and reports queued/in_flight). Only a spec that needs the demo data
// calls waitForDemoSeed(org), which re-reads the same command (bounded --wait) until
// it reports `completed`. The runner's own NO_STARTUP_DB_MUTATIONS passes through and
// the operator pair (SERVICE_TYPE=bootstrap, STARTUP_DB_MUTATION_MODE=operator) is
// never sent, so a runner that exports NO_STARTUP_DB_MUTATIONS=true gets the command's
// own refusal; the seed then prints one value-free skip line and nothing fails.
//   E2E_DEMO_SEED=0   no seed (the org stays empty, as before)
// Distributed, attach and remote targets are never seeded: they have no `app`
// service or no compose project of this checkout.
import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { E2E } from './env';

const root = fileURLToPath(new URL('../../', import.meta.url));
const ORG = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const STATUSES = ['queued', 'in_flight', 'completed', 'stopped'] as const;
export type DemoSeedStatus = (typeof STATUSES)[number];
/** What waitForDemoSeed found: the seed completed, or no seed runs. */
export type DemoSeedOutcome = 'completed' | 'skipped';
/** What provisioning did: started the seed (not waiting for it), or no seed runs. */
export type DemoSeedStart = 'started' | 'skipped';
export const DEMO_SEED_WAIT_SECONDS = 120;
/** waitForDemoSeed's default: inside Playwright's default 120 s test timeout, after provisioning. */
export const DEMO_SEED_TIMEOUT_MS = 90_000;
/** The longest --wait one status read sends, so a read never runs far past the deadline. */
export const DEMO_SEED_POLL_SECONDS = 15;
/** Standalone's API container (bin/e2e: `service=app` on the Standalone stack). */
export const DEMO_SEED_SERVICE = 'app';

export interface ComposeResult { code: number; stdout: string; stderr: string }
/** Runs `bin/e2e <args>`; never rejects (a non-zero exit is a result). Offline specs stub it. */
export type ComposeRunner = (args: readonly string[]) => Promise<ComposeResult>;

type Env = Readonly<Record<string, string | undefined>>;

/** The value the exec passes: the runner's own, or `false` (bash `${NO_STARTUP_DB_MUTATIONS:-false}`). */
export const mutationsValue = (env: Env): string => env.NO_STARTUP_DB_MUTATIONS || 'false';

/** Why provisioning does not seed, or null when it does. */
export function demoSeedSkip(env: Env, apiUrl = E2E.apiUrl): 'opt-out' | 'not-standalone' | null {
  if (env.E2E_DEMO_SEED === '0') return 'opt-out';
  if (env.E2E_STACK !== 'standalone') return 'not-standalone';
  let host = '';
  try { host = new URL(apiUrl).hostname; } catch { /* not a URL: not the local stack */ }
  return ['localhost', '127.0.0.1', '[::1]'].includes(host) ? null : 'not-standalone';
}

/** `bin/e2e` arguments for one org's seed; `waitSeconds` adds `--wait` (startDemoSeed sends none). */
export function demoSeedArgs(org: string, env: Env, waitSeconds?: number): string[] {
  if (!ORG.test(org)) throw new Error('demo seed: the organization id is not a UUID');
  return ['compose', 'exec', '-T', DEMO_SEED_SERVICE, 'env', `NO_STARTUP_DB_MUTATIONS=${mutationsValue(env)}`,
    'python', 'manage.py', 'seed_demo_workspace', '--org', org,
    ...(waitSeconds === undefined ? [] : ['--wait', String(waitSeconds)]), '--json'];
}

/** The command an operator re-runs by hand (from the repository root). */
export const demoSeedRerun = (orgRef: string) =>
  `bin/e2e compose exec -T ${DEMO_SEED_SERVICE} env NO_STARTUP_DB_MUTATIONS=false python manage.py `
  + `seed_demo_workspace --org ${orgRef} --wait ${DEMO_SEED_WAIT_SECONDS} --json`;

/** The command's single {"org_id","request_id","status"} line (settings may print a line before it). */
export function parseDemoSeedStatus(stdout: string, org: string): DemoSeedStatus | null {
  for (const line of stdout.split('\n').map((l) => l.trim()).reverse()) {
    if (!line.startsWith('{')) continue;
    try {
      const value = JSON.parse(line) as { org_id?: unknown; status?: unknown };
      if (value.org_id === org && STATUSES.includes(value.status as DemoSeedStatus)) return value.status as DemoSeedStatus;
    } catch { /* not the status line */ }
  }
  return null;
}

export const defaultComposeRunner: ComposeRunner = (args) => new Promise((resolve) => {
  const env = { ...process.env };
  delete env.DOCKER_CONTEXT;
  const child = execFile(`${root}bin/e2e`, [...args],
    // At most --wait 15 (waitForDemoSeed) plus Django's start inside the container.
    { env, encoding: 'utf8', timeout: (DEMO_SEED_WAIT_SECONDS + 60) * 1000, maxBuffer: 4 * 1024 * 1024 },
    (error, stdout, stderr) => resolve({
      code: error ? (typeof error.code === 'number' ? error.code : 1) : 0, stdout: stdout ?? '', stderr: stderr ?? '' }));
  child.stdin?.end();
});

export interface DemoSeedDeps { env?: Env; run?: ComposeRunner; log?: (line: string) => void; apiUrl?: string }
export interface DemoSeedWaitOptions extends DemoSeedDeps {
  /** How long to wait for `completed` (default DEMO_SEED_TIMEOUT_MS; keep it below the test's own timeout). */
  timeoutMs?: number;
  /** Pause between status reads that return before the deadline (default 1 s). */
  pollMs?: number;
}

/** One exec's reading: its status, or the command's refusal, or no status at all. */
type Reading = { status: DemoSeedStatus } | { refused: true } | { failed: string };

const orgRefOf = (org: string, env: Env) => (env.E2E_VALUE_FREE === '1' ? '<organization id>' : org);

async function read(org: string, args: readonly string[], env: Env, run: ComposeRunner): Promise<Reading> {
  let result: ComposeResult;
  try {
    result = await run(args);
  } catch {
    // ComposeRunner never rejects by contract; a stub or spawn that does reads as no status.
    return { failed: 'printed no status (the exec failed)' };
  }
  const status = parseDemoSeedStatus(result.stdout, org);
  if (status !== null) return { status };
  // The command refused (model_hub.apps.explicit_management_mutation_authorized).
  if (mutationsValue(env) !== 'false') return { refused: true };
  // The command's output is withheld (it may carry settings diagnostics); the re-run shows it.
  return { failed: `printed no status (exit ${result.code})` };
}

const skipLine = (orgRef: string) =>
  `Demo workspace seed skipped: NO_STARTUP_DB_MUTATIONS is set. Seed it later with: ${demoSeedRerun(orgRef)}`;

function seedError(orgRef: string, what: string, status?: DemoSeedStatus): Error {
  const hint = status === 'stopped'
    ? `fix the cause, then run manage.py restart_demo_seeding --organization ${orgRef}; or re-run: `
    : 're-run: ';
  return new Error(`demo seed for organization ${orgRef} ${what}; ${hint}${demoSeedRerun(orgRef)} `
    + '(or set E2E_DEMO_SEED=0 to provision an empty org)');
}

/** The start exec of each org this process started, settled to a Reading (never rejects). */
const started = new Map<string, Promise<Reading>>();

/**
 * Starts the demo workspace seed of `org` when the target is the local Standalone stack
 * and E2E_DEMO_SEED is not 0, and returns at once: the exec (no `--wait`) queues the
 * seed and its outcome is recorded for waitForDemoSeed, never thrown. 'skipped' when no
 * seed runs. Starting an org twice execs once.
 */
export function startDemoSeed(org: string, deps: DemoSeedDeps = {}): DemoSeedStart {
  const env = deps.env ?? process.env;
  if (demoSeedSkip(env, deps.apiUrl) !== null) return 'skipped';
  if (started.has(org)) return 'started';
  const args = demoSeedArgs(org, env);
  const outcome = read(org, args, env, deps.run ?? defaultComposeRunner).then((reading) => {
    // HR-JRN-01: an org id is a raw identity in a value-free run; name it only otherwise.
    if ('refused' in reading) (deps.log ?? console.log)(skipLine(orgRefOf(org, env)));
    return reading;
  });
  started.set(org, outcome);
  return 'started';
}

/**
 * Waits until the demo workspace of `org` is seeded: for the start this process made
 * (startDemoSeed), then re-reads the status with the same command (bounded `--wait`)
 * until it reports `completed`. Resolves 'completed', or 'skipped' when no seed runs
 * (opt-out, not Standalone, or NO_STARTUP_DB_MUTATIONS set: one skip line). Throws,
 * value-free, naming the org and the last status on a stopped seed, a failed exec or
 * the timeout. Specs that assert demo data call it first; provisioning never does.
 */
export async function waitForDemoSeed(org: string, options: DemoSeedWaitOptions = {}): Promise<DemoSeedOutcome> {
  const env = options.env ?? process.env;
  if (demoSeedSkip(env, options.apiUrl) !== null) return 'skipped';
  const run = options.run ?? defaultComposeRunner;
  const timeoutMs = options.timeoutMs ?? DEMO_SEED_TIMEOUT_MS;
  const pollMs = options.pollMs ?? 1000;
  const orgRef = orgRefOf(org, env);
  const deadline = Date.now() + timeoutMs;
  let reading = await started.get(org);
  if (reading && 'refused' in reading) return 'skipped';
  let last: DemoSeedStatus | undefined;
  // The timeout counts only after one status read of its own: the start's reading may be stale.
  let polled = false;
  for (;;) {
    if (reading) {
      if ('failed' in reading) throw seedError(orgRef, reading.failed);
      if ('refused' in reading) {
        (options.log ?? console.log)(skipLine(orgRef));
        return 'skipped';
      }
      last = reading.status;
      if (last === 'completed') return 'completed';
      if (last === 'stopped') throw seedError(orgRef, 'ended with status stopped', last);
    }
    const left = deadline - Date.now();
    if (polled && left <= 0) {
      throw seedError(orgRef, `did not complete within ${timeoutMs} ms (last status: ${last ?? 'none'})`, last);
    }
    if (polled) await new Promise<void>((resolve) => setTimeout(resolve, Math.min(pollMs, Math.max(left, 0))));
    // The command waits up to --wait seconds (at least 1), bounded by what is left before the deadline;
    // a read overruns it by at most a second plus Django's start in the exec.
    const waitSeconds = Math.min(DEMO_SEED_POLL_SECONDS, Math.max(1, Math.floor((deadline - Date.now()) / 1000)));
    reading = await read(org, demoSeedArgs(org, env, waitSeconds), env, run);
    polled = true;
  }
}
