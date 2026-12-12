#!/usr/bin/env node
// J03.L8 (HR-JRN-15): the controls the rig recipe invokes between journey runs on a DISPOSABLE managed stack, and
// the per-phase receipts that bind the runs to one source/contract digest. A spec never calls this: a spec gets
// fresh actors, so it cannot prove continuity, and it must not restart a shared stack.
//
//   E2E_JOURNEY_TRANSITIONS=1 E2E_COMPOSE_PROJECT=futureagi-e2e-jrn-<id> \
//   E2E_JOURNEY_RECEIPT_DIR=<dir> E2E_SOURCE_DIGEST=sha256:.. E2E_CONTRACT_DIGEST=sha256:.. \
//     node scripts/journey-transition.mjs baseline|restart|replace
//
// The rig recipe runs the journeys after each phase (seeding the retained fixture after baseline, replaying it
// after restart and after replace) and validates the receipts with validateReceiptChain.
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

export const PHASES = ['baseline', 'restart', 'replace'];

/** Application services only. The data stores (postgres, clickhouse, redis, minio) are never touched, so the
 * retained fixtures live through both transitions. */
export const TRANSITION_SERVICES = {
  restart: ['backend', 'worker', 'agentcc-gateway'],
  replace: ['frontend', 'backend', 'worker', 'agentcc-gateway'],
};

const PROJECT = /^futureagi-e2e-jrn-[a-z0-9]+(-[a-z0-9]+)*$/;
const DIGEST = /^sha256:[0-9a-f]{64}$/;

/** Refuse anything but an opted-in disposable journey project on the local default docker context. */
export function requireDisposableStack(env) {
  const fail = () => { throw new Error('journey transitions need an opted-in disposable stack (futureagi-e2e-jrn-<id>, local docker)'); };
  if (env.E2E_JOURNEY_TRANSITIONS !== '1') fail();
  if (typeof env.E2E_COMPOSE_PROJECT !== 'string' || !PROJECT.test(env.E2E_COMPOSE_PROJECT)) fail();
  if (env.E2E_STACK && env.E2E_STACK !== 'distributed') fail();
  if (env.DOCKER_CONTEXT && env.DOCKER_CONTEXT !== 'default') fail();
  if (env.DOCKER_HOST && !env.DOCKER_HOST.startsWith('unix:///')) fail();
}

/** The `bin/e2e` arguments for a phase; baseline acts on nothing. */
export function planTransition(phase) {
  if (!PHASES.includes(phase)) throw new Error(`unknown phase ${JSON.stringify(phase)}; expected ${PHASES.join(', ')}`);
  if (phase === 'baseline') return { phase, services: [], argv: null };
  if (phase === 'restart') return { phase, services: [...TRANSITION_SERVICES.restart], argv: ['compose', 'restart', ...TRANSITION_SERVICES.restart] };
  return { phase, services: [...TRANSITION_SERVICES.replace],
    argv: ['compose', 'up', '-d', '--force-recreate', '--no-deps', ...TRANSITION_SERVICES.replace] };
}

const hashId = (id) => `sha256:${createHash('sha256').update(String(id)).digest('hex').slice(0, 16)}`;
const isTime = (value) => typeof value === 'string' && Number.isFinite(Date.parse(value));

/** One phase's receipt. Container ids are named by a short hash, never printed. */
export function buildReceipt({ phase, project, startedAt, finishedAt, sourceDigest, contractDigest, before, after }) {
  if (!PHASES.includes(phase)) throw new Error(`unknown phase ${JSON.stringify(phase)}`);
  if (!DIGEST.test(sourceDigest ?? '') || !DIGEST.test(contractDigest ?? '')) throw new Error('receipt needs sha256 source and contract digest');
  if (!isTime(startedAt) || !isTime(finishedAt) || Date.parse(finishedAt) < Date.parse(startedAt)) throw new Error('receipt needs ordered start and finish time');
  const services = Object.keys({ ...before, ...after }).sort().map((service) => {
    const was = before?.[service];
    const now = after?.[service];
    return { service, before: was === undefined ? null : hashId(was), after: now === undefined ? null : hashId(now),
      recreated: was !== undefined && now !== undefined && was !== now };
  });
  return { schema: 'journey-phase-receipt/v1', phase, project, startedAt, finishedAt, sourceDigest, contractDigest, services };
}

/** The chain the rig checks before it believes the replays: every phase, in order, one project, one digest pair,
 * and each transition did what its name says (restart keeps containers, replace makes new ones). */
export function validateReceiptChain(receipts) {
  const problems = [];
  const phases = receipts.map((r) => r.phase);
  for (const phase of PHASES) if (!phases.includes(phase)) problems.push(`missing phase ${phase}`);
  const order = phases.filter((p) => PHASES.includes(p)).map((p) => PHASES.indexOf(p));
  if (order.some((n, i) => i > 0 && n < order[i - 1])) problems.push('phases out of order');
  const base = receipts.find((r) => r.phase === 'baseline');
  let previous;
  for (const r of receipts) {
    if (base && r !== base) {
      if (r.project !== base.project) problems.push(`${r.phase}: project differs from baseline`);
      if (r.sourceDigest !== base.sourceDigest) problems.push(`${r.phase}: source digest differs from baseline`);
      if (r.contractDigest !== base.contractDigest) problems.push(`${r.phase}: contract digest differs from baseline`);
    }
    if (previous && Date.parse(r.startedAt) < Date.parse(previous.finishedAt)) problems.push(`${r.phase}: starts before the previous phase ends`);
    if (r.phase === 'restart') for (const s of r.services) if (s.recreated) problems.push(`restart: ${s.service} was recreated`);
    if (r.phase === 'replace') for (const s of r.services) if (!s.recreated) problems.push(`replace: ${s.service} was not recreated`);
    previous = r;
  }
  return { ok: problems.length === 0, problems };
}

/** Container ids of the plan's services, read from compose (ids stay in memory). */
function containerIds(run, services) {
  const ids = {};
  for (const service of services) {
    const out = run(['compose', 'ps', '-q', service]).trim();
    if (out) ids[service] = out.split('\n')[0];
  }
  return ids;
}

/** Run one phase against the disposable stack and write its receipt. `run` and `now` are injectable for tests. */
export function runTransition(phase, env, { run, now = () => new Date().toISOString(), write }) {
  requireDisposableStack(env);
  const plan = planTransition(phase);
  const watched = phase === 'baseline' ? TRANSITION_SERVICES.replace : plan.services;
  const startedAt = now();
  const before = containerIds(run, watched);
  if (plan.argv) run(plan.argv);
  const after = containerIds(run, watched);
  const receipt = buildReceipt({ phase, project: env.E2E_COMPOSE_PROJECT, startedAt, finishedAt: now(),
    sourceDigest: env.E2E_SOURCE_DIGEST, contractDigest: env.E2E_CONTRACT_DIGEST, before, after });
  write(`${phase}.json`, `${JSON.stringify(receipt, null, 2)}\n`);
  return receipt;
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) {
  const phase = process.argv[2];
  const dir = process.env.E2E_JOURNEY_RECEIPT_DIR;
  if (!dir) { console.error('E2E_JOURNEY_RECEIPT_DIR is required'); process.exit(2); }
  const bin = fileURLToPath(new URL('../../bin/e2e', import.meta.url));
  try {
    mkdirSync(dir, { recursive: true });
    const receipt = runTransition(phase, process.env, {
      run: (argv) => execFileSync(bin, argv, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] }),
      write: (name, text) => writeFileSync(`${dir}/${name}`, text, { mode: 0o644 }),
    });
    console.log(`journey transition ${receipt.phase}: ${receipt.services.length} service(s) recorded`);
  } catch (error) {
    console.error(error instanceof Error ? error.message : 'journey transition failed');
    process.exit(1);
  }
}
