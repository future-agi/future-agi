// The posthog-flags mock (e2e/stack/posthog-flags/server.mjs) answers the
// requests posthog-js 1.360.2 sends in the form it reads them, its control API
// fails closed, and the stack starts it without giving the frontend a key.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { parse } from 'yaml';
import { createFlagsHandler, REMOTE_CONFIG } from '../stack/posthog-flags/server.mjs';

const APP = 'http://localhost:3100';
const KEY = 'phc_e2e_flags_mock';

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

const control = (origin, path, body, { method = 'POST', type = 'application/json' } = {}) => fetch(origin + path, {
  method, headers: body === undefined ? {} : { 'Content-Type': type },
  ...(body === undefined ? {} : { body: typeof body === 'string' ? body : JSON.stringify(body) }) });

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

test('both stacks start the mock on its port; the frontend gets no PostHog key from the stack', () => {
  const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8');
  for (const [file, frontend] of [
    ['../stack/docker-compose.e2e.yml', 'frontend'],
    ['../stack/docker-compose.standalone-e2e.yml', 'app'],
  ]) {
    const services = parse(read(file), { logLevel: 'silent' }).services;
    const service = services['posthog-flags'];
    assert.equal(service.image, 'node:22-alpine', file);
    assert.deepEqual(service.command, ['node', '/srv/server.mjs'], file);
    assert.deepEqual(service.volumes, ['./e2e/stack/posthog-flags/server.mjs:/srv/server.mjs:ro'], file);
    assert.deepEqual(service.ports, ['127.0.0.1:${E2E_POSTHOG_FLAGS_PORT:-28086}:8080'], file);
    const env = services[frontend].environment ?? {};
    assert.equal('VITE_POSTHOG_KEY' in env, false, file);
    assert.equal('VITE_POSTHOG_HOST' in env, false, file);
  }
  const runner = read('../../bin/e2e');
  const lists = [...runner.matchAll(/SERVICES=\(([^)]*)\)/g)].map((match) => match[1].split(/\s+/).filter(Boolean));
  assert.equal(lists.length, 2);
  for (const list of lists) assert.ok(list.includes('posthog-flags'), list.join(' '));
  assert.match(read('../lib/posthog-flags.ts'), /POSTHOG_FLAGS_KEY = 'phc_e2e_flags_mock'/);
});
