// The posthog-flags mock (e2e/stack/posthog-flags/server.mjs) answers the
// requests posthog-js 1.360.2 sends in the form it reads them, its control API
// fails closed, and only the one Skills cohort with PostHog on starts it and
// gives its frontend a key and a same-origin /ingest/ route to it.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'yaml';
import { createFlagsHandler, REMOTE_CONFIG } from '../stack/posthog-flags/server.mjs';

const APP = 'http://localhost:3100';
const KEY = 'phc_e2e_flags_mock';
const COHORT = 'campaign-installation-only';
const read = (file) => readFileSync(new URL(file, import.meta.url), 'utf8');

async function mock(t) {
  const server = createServer(createFlagsHandler());
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  return `http://127.0.0.1:${server.address().port}`;
}

// What _callFlagsEndpoint sends: request.js encodePostData with
// Compression.Base64 is a form body whose `data` is base64 of UTF-8 JSON, and
// request() appends `_`, `ver` and `compression` to /flags/?v=2.
function sdkFlags(origin, { distinctId, groups = {}, personProperties = {} }) {
  const payload = { token: KEY, distinct_id: distinctId, groups, person_properties: personProperties,
    group_properties: {}, timezone: 'UTC' };
  const body = 'data=' + encodeURIComponent(Buffer.from(JSON.stringify(payload), 'utf8').toString('base64'));
  return fetch(`${origin}/flags/?v=2&_=1765584000000&ver=1.360.2&compression=base64`, {
    method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded', Origin: APP }, body });
}

// posthog-featureflags.js normalizeFlagsResponse: value = variant ?? enabled.
async function sdkValues(response) {
  assert.equal(response.status, 200);
  const answer = await response.json();
  assert.ok(answer.flags && typeof answer.flags === 'object', 'the SDK updates nothing without `flags`');
  assert.equal(answer.errorsWhileComputingFlags, undefined, 'a truthy value would merge instead of replace');
  return Object.fromEntries(Object.entries(answer.flags).map(([key, detail]) => [key, detail.variant ?? detail.enabled]));
}

const control = (origin, path, body, { method = body === undefined ? 'GET' : 'POST', type = 'application/json' } = {}) => fetch(origin + path, {
  method, headers: body === undefined ? {} : { 'Content-Type': type },
  ...(body === undefined ? {} : { body: typeof body === 'string' ? body : JSON.stringify(body) }) });

// The status, with the body read so the connection is free again.
async function statusOf(pending) {
  const response = await pending;
  await response.arrayBuffer();
  return response.status;
}

test('a posthog-js flag request gets the flags set, in the shape the SDK reads', async (t) => {
  const origin = await mock(t);
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'anon-1' })), {});
  assert.equal((await control(origin, '/__e2e/flags', { target: 'default',
    flags: { insightsHub: true, skillTraces: false, checkout: 'variant-b' } })).status, 200);

  // UTF-8 in the encoded body (a person property) decodes with the identity intact.
  const response = await sdkFlags(origin, { distinctId: 'anon-1', personProperties: { name: 'Zoë 漢字' } });
  assert.equal(response.headers.get('access-control-allow-origin'), APP);
  assert.equal(response.headers.get('access-control-allow-credentials'), 'true');
  const answer = await response.clone().json();
  assert.deepEqual(answer.flags.insightsHub, { key: 'insightsHub', enabled: true,
    reason: { code: 'condition_match', description: 'Set by the E2E flags mock' }, metadata: { id: 0, version: 0 } });
  assert.equal(answer.flags.skillTraces.enabled, false);
  assert.equal('variant' in answer.flags.skillTraces, false);
  assert.equal(answer.flags.checkout.variant, 'variant-b');
  assert.deepEqual(answer.featureFlags, { insightsHub: true, skillTraces: false, checkout: 'variant-b' });
  assert.deepEqual(await sdkValues(response), { insightsHub: true, skillTraces: false, checkout: 'variant-b' });

  // The older /decide/ route and a plain JSON body give the same answer.
  const decide = await fetch(`${origin}/decide/?v=3`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token: KEY, distinct_id: 'anon-1' }) });
  assert.deepEqual(await sdkValues(decide), { insightsHub: true, skillTraces: false, checkout: 'variant-b' });

  const { requests } = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(requests.map((row) => [row.endpoint, row.decoded, row.distinctId, row.matched]), [
    ['flags', true, 'anon-1', ['default']], ['flags', true, 'anon-1', ['default']], ['decide', true, 'anon-1', ['default']],
  ]);
  assert.equal(JSON.stringify(requests).includes('Zoë'), false, 'person properties are not kept');
});

test('a distinct id wins over its organization, which wins over the default; others get the default', async (t) => {
  const origin = await mock(t);
  await control(origin, '/__e2e/flags', { target: 'default', flags: { a: false, b: true, c: 'control' } });
  await control(origin, '/__e2e/flags', { target: { organization: 'org-1' }, flags: { a: true, c: 'test' } });
  await control(origin, '/__e2e/flags', { target: { distinctId: 'user-1' }, flags: { b: false } });
  const groups = { organization: 'org-1', workspace: 'ws-1' };
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups })), { a: true, b: false, c: 'test' });
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-2', groups })), { a: true, b: true, c: 'test' });
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-1' })), { a: false, b: false, c: 'control' });
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-2', groups: { organization: 'org-2' } })),
    { a: false, b: true, c: 'control' });

  // Setting a target replaces its flags; an empty object removes them.
  await control(origin, '/__e2e/flags', { target: { organization: 'org-1' }, flags: { c: 'other' } });
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-2', groups })), { a: false, b: true, c: 'other' });
  await control(origin, '/__e2e/flags', { target: { organization: 'org-1' }, flags: {} });
  const state = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(state.organizations, {});
  assert.deepEqual(state.distinctIds, { 'user-1': { b: false } });
  assert.deepEqual(state.requests.at(-1).groups, groups);
});

test('reset clears one target, or every flag and the request log', async (t) => {
  const origin = await mock(t);
  await control(origin, '/__e2e/flags', { target: 'default', flags: { a: true } });
  await control(origin, '/__e2e/flags', { target: { organization: 'org-1' }, flags: { b: true } });
  await control(origin, '/__e2e/flags', { target: { distinctId: 'user-1' }, flags: { a: false } });
  const groups = { organization: 'org-1' };

  assert.equal((await control(origin, '/__e2e/reset', { target: { distinctId: 'user-1' } })).status, 200);
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups })), { a: true, b: true });
  await control(origin, '/__e2e/reset', { target: { organization: 'org-1' } });
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups })), { a: true });
  await control(origin, '/__e2e/reset', { target: 'default' });
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups })), {});

  await control(origin, '/__e2e/flags', { target: { distinctId: 'user-1' }, flags: { a: true } });
  assert.deepEqual((await (await control(origin, '/__e2e/reset', {})).json()), { reset: 'all' });
  const state = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(state, { defaults: {}, distinctIds: {}, organizations: {}, requests: [] });
  // Still an answer with a `flags` map: the SDK replaces what it stored with nothing.
  assert.deepEqual(await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups })), {});
});

// lib/posthog-flags.ts waitForFlags reads `seq` and `groups.organization` from
// this log, and lastFlagsRequest the newest `seq`.
test('the request log numbers flag requests in order, and a full reset does not restart the count', async (t) => {
  const origin = await mock(t);
  const groups = { organization: 'org-1' };
  await sdkValues(await sdkFlags(origin, { distinctId: 'anon-1' }));
  await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups }));
  let { requests } = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(requests.map((row) => [row.seq, row.groups.organization ?? null]), [[1, null], [2, 'org-1']]);
  await control(origin, '/__e2e/reset', {});
  await sdkValues(await sdkFlags(origin, { distinctId: 'user-1', groups }));
  ({ requests } = await (await control(origin, '/__e2e/state')).json());
  assert.deepEqual(requests.map((row) => [row.seq, row.groups.organization]), [[3, 'org-1']]);
});

test('the routes the SDK calls never fail: config, scripts, events, preflight and undecodable bodies', async (t) => {
  const origin = await mock(t);
  const config = await fetch(`${origin}/array/${KEY}/config?_=1&ver=1.360.2`, { headers: { Origin: APP } });
  assert.equal(config.status, 200);
  assert.deepEqual(await config.json(), REMOTE_CONFIG);
  for (const key of ['sessionRecording', 'surveys', 'productTours', 'heatmaps', 'capturePerformance']) {
    assert.equal(REMOTE_CONFIG[key], false, key);
  }
  assert.equal(REMOTE_CONFIG.hasFeatureFlags, true);

  const configScript = await fetch(`${origin}/array/${KEY}/config.js`);
  assert.match(configScript.headers.get('content-type'), /^application\/javascript/);
  assert.match(await configScript.text(), /window\._POSTHOG_REMOTE_CONFIG\["phc_e2e_flags_mock"\] = \{"config":/);
  const vitals = await fetch(`${origin}/static/web-vitals.js?v=1.360.2`);
  assert.match(vitals.headers.get('content-type'), /^application\/javascript/);
  assert.match(await vitals.text(), /postHogWebVitalsCallbacks = \{ onLCP: ignore, onCLS: ignore, onFCP: ignore, onINP: ignore \}/);
  const other = await fetch(`${origin}/static/surveys.js?v=1.360.2`);
  assert.equal(other.status, 200);
  assert.match(other.headers.get('content-type'), /^application\/javascript/);

  // Events in every encoding the SDK uses, read or not: gzip bytes, form, JSON.
  for (const [path, type, body] of [
    ['/e/?compression=gzip-js', 'text/plain', Buffer.from([0x1f, 0x8b, 0x08, 0x00, 0xff, 0x00])],
    ['/batch/', 'application/x-www-form-urlencoded', 'data=' + encodeURIComponent(Buffer.from('[]').toString('base64'))],
    ['/i/v0/e/', 'application/json', JSON.stringify({ event: '$pageview' })],
  ]) {
    const response = await fetch(origin + path, { method: 'POST', headers: { 'Content-Type': type, Origin: APP }, body });
    assert.equal(response.status, 200, path);
    assert.deepEqual(await response.json(), { status: 1 }, path);
    assert.equal(response.headers.get('access-control-allow-origin'), APP, path);
  }

  const preflight = await fetch(`${origin}/i/v0/e/`, { method: 'OPTIONS', headers: { Origin: APP,
    'Access-Control-Request-Method': 'POST', 'Access-Control-Request-Headers': 'content-type' } });
  assert.equal(preflight.status, 204);
  assert.equal(preflight.headers.get('access-control-allow-origin'), APP);
  assert.equal(preflight.headers.get('access-control-allow-headers'), 'content-type');

  await control(origin, '/__e2e/flags', { target: 'default', flags: { a: true } });
  for (const body of ['not a form', 'data=%%%', 'data=' + Buffer.from('[1]').toString('base64')]) {
    const response = await fetch(`${origin}/flags/?v=2`, { method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body });
    assert.deepEqual(await sdkValues(response), { a: true }, body);
  }
  const { requests } = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(requests.map((row) => [row.decoded, row.distinctId]), [[false, null], [false, null], [false, null]]);
  assert.equal((await fetch(`${origin}/unknown`)).status, 200);
});

// A flag request whose base64 has a '+'. Base64 writes the low six bits of
// every third byte as one character, and '~' (0x7E) gives 62, '+': of three
// alignments of a '~' in the id, one puts it there.
function plusPayload() {
  for (let pad = 0; pad < 3; pad += 1) {
    const payload = { token: KEY, distinct_id: `user-${'x'.repeat(pad)}~`, groups: { organization: 'org-plus' } };
    const encoded = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64');
    if (encoded.includes('+')) return { payload, encoded };
  }
  throw new Error("no payload with a '+' in its base64");
}

test("a bare '+' in a form body's base64, read by the form parser as a space, decodes as '+'", async (t) => {
  const origin = await mock(t);
  await control(origin, '/__e2e/flags', { target: { organization: 'org-plus' }, flags: { a: true } });
  const { payload, encoded } = plusPayload();
  // Not URI-encoded, so URLSearchParams reads the '+' as a space.
  assert.equal(new URLSearchParams(`data=${encoded}`).get('data').includes(' '), true);
  const response = await fetch(`${origin}/flags/?v=2`, { method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: `data=${encoded}` });
  assert.deepEqual(await sdkValues(response), { a: true });
  const { requests } = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(requests.map((row) => [row.decoded, row.distinctId, row.groups]),
    [[true, payload.distinct_id, { organization: 'org-plus' }]]);
});

test('an oversized control body gets 413 and stores nothing; an oversized SDK body still gets an answer', async (t) => {
  const origin = await mock(t);
  // Over the 64 KiB control limit, otherwise a valid request.
  const oversized = JSON.stringify({ target: 'default', flags: { a: true }, padding: 'x'.repeat(64 * 1024) });
  const refused = await control(origin, '/__e2e/flags', oversized);
  assert.equal(refused.status, 413);
  assert.deepEqual(await refused.json(), { error: 'control body too large' });
  assert.deepEqual((await (await control(origin, '/__e2e/state')).json()).defaults, {});

  // Over the 1 MiB SDK limit: the page still gets the default flags, never an error.
  await control(origin, '/__e2e/flags', { target: 'default', flags: { a: true } });
  const response = await fetch(`${origin}/flags/?v=2`, { method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: 'data=' + 'A'.repeat(1024 * 1024) });
  assert.deepEqual(await sdkValues(response), { a: true });
  const { requests } = await (await control(origin, '/__e2e/state')).json();
  assert.deepEqual(requests.map((row) => [row.decoded, row.distinctId]), [[false, null]]);
});

// The mock has no rate limit; 429 is its cap on distinct ids and organizations together.
test('at 1024 distinct ids and organizations a new target gets 429 until one is removed', async (t) => {
  const origin = await mock(t);
  const set = (target, flags = { a: true }) => control(origin, '/__e2e/flags', { target, flags });
  for (let start = 0; start < 1024; start += 64) {
    const statuses = await Promise.all(Array.from({ length: 64 }, (_, index) => {
      const i = start + index;
      return statusOf(set(i % 2 ? { organization: `org-${i}` } : { distinctId: `user-${i}` }));
    }));
    assert.ok(statuses.every((status) => status === 200), `targets ${start}-${start + 63}`);
  }
  const refused = await set({ organization: 'org-new' });
  assert.equal(refused.status, 429);
  assert.match((await refused.json()).error, /at most 1024 distinct ids and organizations/);
  assert.equal(await statusOf(set({ distinctId: 'user-new' })), 429);
  // A target already held can change, and the default is not one of them.
  assert.equal(await statusOf(set({ organization: 'org-1' }, { b: true })), 200);
  assert.equal(await statusOf(set('default')), 200);
  // Removing one frees its place.
  assert.equal(await statusOf(set({ organization: 'org-1' }, {})), 200);
  assert.equal(await statusOf(set({ organization: 'org-new' })), 200);
  const state = await (await control(origin, '/__e2e/state')).json();
  assert.equal(Object.keys(state.organizations).length + Object.keys(state.distinctIds).length, 1024);
});

test('the control API fails closed and is not readable from a page', async (t) => {
  const origin = await mock(t);
  const status = async (...args) => (await control(origin, ...args)).status;
  for (const body of [
    { target: 'everyone', flags: {} },
    { target: { distinctId: '' }, flags: {} },
    { target: { distinctId: 'a', organization: 'b' }, flags: {} },
    { target: { workspace: 'ws-1' }, flags: {} },
    { target: 'default', flags: { __proto__x: true } },
    { target: 'default', flags: { '': true } },
    { target: 'default', flags: { a: 1 } },
    { target: 'default', flags: { a: null } },
    { target: 'default', flags: { a: { variant: 'x' } } },
    { target: 'default', flags: { a: '' } },
    { target: 'default', flags: [] },
    { target: 'default' },
    { target: 'default', flags: {}, extra: true },
    { target: 'default', flags: Object.fromEntries(Array.from({ length: 101 }, (_, i) => [`f${i}`, true])) },
  ]) {
    assert.equal(await status('/__e2e/flags', body), 400, JSON.stringify(body).slice(0, 80));
  }
  assert.equal(await status('/__e2e/flags', '{not json'), 400);
  assert.equal(await status('/__e2e/flags', { target: 'default', flags: { a: true } }, { type: 'text/plain' }), 415);
  assert.equal(await status('/__e2e/flags', undefined, { method: 'GET' }), 405);
  assert.equal(await status('/__e2e/state', {}, { method: 'POST' }), 405);
  assert.equal(await status('/__e2e/reset', { target: 'nobody' }), 400);
  assert.equal(await status('/__e2e/unknown', {}), 404);
  assert.deepEqual((await (await control(origin, '/__e2e/state')).json()).defaults, {}, 'nothing was stored');

  const fromPage = await fetch(`${origin}/__e2e/state`, { headers: { Origin: APP } });
  assert.equal(fromPage.headers.get('access-control-allow-origin'), null);
  const preflight = await fetch(`${origin}/__e2e/flags`, { method: 'OPTIONS', headers: { Origin: APP,
    'Access-Control-Request-Method': 'POST', 'Access-Control-Request-Headers': 'content-type' } });
  assert.notEqual(preflight.status, 204);
  assert.equal(preflight.headers.get('access-control-allow-origin'), null);
});

test('only the PostHog cohort gets a key, a same-origin /ingest/ route and the mock', () => {
  const distributed = parse(read('../stack/docker-compose.e2e.yml'), { logLevel: 'silent' }).services;
  const standalone = parse(read('../stack/docker-compose.standalone-e2e.yml'), { logLevel: 'silent' }).services;
  // Defined for the Distributed stack (so every bin/e2e command knows it), its
  // control API published on loopback only; Standalone has no PostHog cohort.
  const service = distributed['posthog-flags'];
  assert.equal(service.image, 'node:22-alpine');
  assert.deepEqual(service.command, ['node', '/srv/server.mjs']);
  assert.deepEqual(service.volumes, ['./e2e/stack/posthog-flags/server.mjs:/srv/server.mjs:ro']);
  assert.deepEqual(service.ports, ['127.0.0.1:${E2E_POSTHOG_FLAGS_PORT:-28086}:8080']);
  assert.equal(standalone['posthog-flags'], undefined);
  // No other leg's frontend gets a PostHog setting, not even a ${...} one a
  // shell could fill with a real key.
  for (const [file, env] of [
    ['docker-compose.e2e.yml', distributed.frontend.environment ?? {}],
    ['docker-compose.standalone-e2e.yml', standalone.app.environment ?? {}],
  ]) {
    for (const name of ['VITE_POSTHOG_KEY', 'VITE_POSTHOG_HOST']) assert.equal(name in env, false, `${file}: ${name}`);
  }
  for (const file of ['../../docker-compose.yml', '../../docker-compose.distributed.yml']) {
    assert.doesNotMatch(read(file), /VITE_POSTHOG_(?:KEY|HOST)/, file);
  }

  // The cohort's overlay: literal values, the /ingest/ route, the mock started first.
  const overlay = parse(read('../stack/docker-compose.posthog-e2e.yml')).services;
  assert.deepEqual(Object.keys(overlay), ['frontend']);
  assert.deepEqual(Object.keys(overlay.frontend).sort(), ['depends_on', 'environment', 'volumes']);
  assert.deepEqual(overlay.frontend.environment, { VITE_POSTHOG_KEY: KEY, VITE_POSTHOG_HOST: '/ingest' });
  assert.match(read('../lib/posthog-flags.ts'), new RegExp(`^export const POSTHOG_FLAGS_KEY = '${KEY}';$`, 'm'));
  assert.deepEqual(overlay.frontend.depends_on, ['posthog-flags']);
  assert.equal(overlay.frontend.volumes.length, 1);
  const [source, target, mode, ...rest] = overlay.frontend.volumes[0].split(':');
  assert.deepEqual([source, mode, rest], ['./e2e/stack/posthog-flags/nginx-ingest.conf', 'ro', []]);

  // frontend/nginx.conf's server block includes every file this glob matches,
  // and the entrypoint writes listen.conf there: the route is a file beside it.
  const nginx = read('../../frontend/nginx.conf');
  assert.match(nginx.slice(nginx.indexOf('\nserver {')), /^ {4}include \/tmp\/futureagi-nginx\/listen\*\.conf;$/m);
  assert.match(target, /^\/tmp\/futureagi-nginx\/listen[^/]*\.conf$/);
  assert.notEqual(target, '/tmp/futureagi-nginx/listen.conf');

  // Exactly two locations and nothing else: the control API refused, the rest
  // proxied with the prefix removed. ^~ keeps the static-file regex locations
  // from taking /ingest/.../*.js. No header of its own, so the server block's
  // security headers apply.
  const snippet = read('../stack/posthog-flags/nginx-ingest.conf').replace(/#.*$/gm, '');
  const location = /location\s+(\S+)\s+(\S+)\s*\{([^{}]*)\}/g;
  assert.deepEqual([...snippet.matchAll(location)].map(([, modifier, prefix, body]) => [modifier, prefix, body.trim()]), [
    ['^~', '/ingest/__e2e', 'return 404;'],
    ['^~', '/ingest/', 'proxy_pass http://posthog-flags:8080/;'],
  ]);
  assert.equal(snippet.replace(location, '').trim(), '');

  // The cohort runs on the Distributed stack, in the Skills job, whose env
  // leaves VITE_INSIGHTS_HUB unset (PostHog decides insightsHub there) and sets
  // VITE_SKILL_TRACES=on (skill traces stay on unless an organization's
  // skillTraces flag is false).
  const runner = read('../../bin/e2e');
  assert.equal(runner.match(/^POSTHOG_COHORT=(\S+)$/m)?.[1], COHORT);
  const manifest = JSON.parse(read('./skills-coverage.json'));
  assert.ok(manifest[COHORT]?.length > 0, COHORT);
  const skills = parse(read('../../.github/workflows/e2e-ci.yml')).jobs.skills;
  assert.deepEqual(skills.strategy.matrix.include.find((row) => row.cohort === COHORT), { cohort: COHORT, stack: 'distributed' });
  assert.equal(skills.env.VITE_INSIGHTS_HUB, undefined);
  assert.equal(skills.env.VITE_SKILL_TRACES, 'on');
  // Neither stack's literal service list starts the mock.
  const lists = [...runner.matchAll(/SERVICES=\(([^)]*)\)/g)].map((match) => match[1].split(/\s+/).filter(Boolean));
  assert.equal(lists.length, 2);
  for (const list of lists) assert.equal(list.includes('posthog-flags'), false, list.join(' '));
});

// bin/e2e up with a stand-in docker that records its arguments and fails, so
// nothing after the Compose call runs. No daemon, network or stack.
async function upArgs(t, env) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'posthog-cohort-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const log = path.join(dir, 'calls.jsonl');
  await writeFile(log, '');
  await writeFile(path.join(dir, 'docker'), `#!${process.execPath}
require('node:fs').appendFileSync(process.env.CALL_LOG, JSON.stringify(process.argv.slice(2)) + '\\n');
process.exit(43);
`, { mode: 0o755 });
  const result = spawnSync('/bin/bash', [fileURLToPath(new URL('../../bin/e2e', import.meta.url)), 'up'], {
    cwd: fileURLToPath(new URL('../../', import.meta.url)),
    env: { ...process.env, PATH: `${dir}:${process.env.PATH}`, CALL_LOG: log,
      E2E_HOST_UPDATE_STATUS_DIR: path.join(dir, 'host-update'),
      // Set, so bin/e2e writes no stack secret under $HOME.
      AGENTCC_ADMIN_TOKEN: 'a'.repeat(64), AGENTCC_INTERNAL_API_KEY: 'b'.repeat(64),
      E2E_STACK: undefined, E2E_STANDALONE_NETWORK: undefined, SKILLS_COHORT: undefined, ...env },
    encoding: 'utf8', timeout: 10_000,
  });
  assert.equal(result.error, undefined);
  assert.equal(result.status, 43, result.stderr);
  const calls = (await readFile(log, 'utf8')).trim().split('\n').filter(Boolean).map((line) => JSON.parse(line));
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1].slice(-3), ['ps', '--all', '--quiet']);
  const args = calls[0];
  const files = args.flatMap((arg, i) => (args[i - 1] === '-f' ? [path.basename(arg)] : []));
  return { files, services: args.slice(args.indexOf('up') + 5) };
}

test('bin/e2e adds the PostHog overlay and starts the mock for that cohort on Distributed only', async (t) => {
  for (const env of [{ SKILLS_COHORT: COHORT }, { SKILLS_COHORT: COHORT, E2E_STACK: 'distributed' }]) {
    const { files, services } = await upArgs(t, env);
    assert.deepEqual(files, ['docker-compose.distributed.yml', 'docker-compose.e2e.yml', 'docker-compose.posthog-e2e.yml'],
      JSON.stringify(env));
    assert.equal(services.at(-1), 'posthog-flags');
    assert.equal(services.filter((name) => name === 'posthog-flags').length, 1);
  }
  for (const env of [{}, { SKILLS_COHORT: 'ordinary' }, { SKILLS_COHORT: 'host' }, { SKILLS_COHORT: 'campaign-cold' },
    { SKILLS_COHORT: COHORT, E2E_STACK: 'standalone' }]) {
    const { files, services } = await upArgs(t, env);
    assert.ok(!files.includes('docker-compose.posthog-e2e.yml'), JSON.stringify(env));
    assert.ok(!services.includes('posthog-flags'), JSON.stringify(env));
  }
});

test('the helpers talk to the mock from the test process, never to the browser', () => {
  const lib = read('../lib/posthog-flags.ts');
  assert.doesNotMatch(lib, /@playwright\/test/);
  for (const call of [/\baddInitScript\b/, /\.route\(/, /\broute\.fetch\b/, /\bevaluate\(/, /\bwaitForResponse\b/, /\busePostHogFlags\b/]) {
    assert.doesNotMatch(lib, call);
  }
  for (const name of ['setFlags', 'resetFlags', 'flagsState', 'lastFlagsRequest', 'waitForFlags']) {
    assert.match(lib, new RegExp(`^export async function ${name}\\(`, 'm'));
  }
});

// A path that only URL parsing turns into /__e2e (a dot segment, a backslash)
// never reached the frontend's /ingest/__e2e refusal, so the mock refuses it.
test('control routes answer only to their literal path', async (t) => {
  const origin = await mock(t);
  const { request } = await import('node:http');
  const { port } = new URL(origin);
  const rawGet = (rawPath) => new Promise((resolve, reject) => {
    const req = request({ host: '127.0.0.1', port, path: rawPath, method: 'GET' }, (res) => {
      res.resume();
      res.on('end', () => resolve(res.statusCode));
    });
    req.on('error', reject);
    req.end();
  });
  assert.equal(await rawGet('/__e2e/state'), 200);
  assert.equal(await rawGet('/x/../__e2e/state'), 404);
  assert.equal(await rawGet('/./__e2e/state'), 404);
});
