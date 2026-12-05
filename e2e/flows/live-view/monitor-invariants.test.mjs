import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import test from 'node:test';

import {
  createSnapshotMonitorController,
  validateNoCapabilityLeakInText,
  validateNoListenUrlLeaked,
} from './snapshot-invariants.mjs';

const EXPECTED_PATH = '/simulate/v3/test-executions/exec-1/live/';

function validSnapshot(countsOverride = {}) {
  return {
    run: {
      counts: {
        total: 4,
        queued: 1,
        running: 1,
        grading: 0,
        done: 2,
        passed: 1,
        failed: 1,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
        ...countsOverride,
      },
      critical: { total: 2, passed: 1, failed: 0 },
    },
    trials: [
      { scenario_key: 'case-001', state: 'done', verdict: 'passed' },
      { scenario_key: 'case-002', state: 'done', verdict: 'failed' },
      { scenario_key: 'case-003', state: 'running', verdict: null },
      { scenario_key: 'case-004', state: 'queued', verdict: null },
    ],
  };
}

function fakeResponse(
  body,
  {
    url = `http://127.0.0.1:8199${EXPECTED_PATH}`,
    status = 200,
    method = 'GET',
    rejectJson = false,
  } = {},
) {
  return {
    url: () => url,
    status: () => status,
    request: () => ({ method: () => method }),
    json: async () => {
      if (rejectJson) throw new Error('Target page, context or browser has been closed');
      return body;
    },
  };
}

test('accepts valid monitored snapshot samples', async () => {
  const controller = createSnapshotMonitorController(EXPECTED_PATH);
  controller.handleResponse(fakeResponse(validSnapshot()));
  const samples = await controller.assertClean({ minSamples: 1 });
  assert.equal(samples.length, 1);
});

test('fails loudly when done != passed + failed + not_scored', async () => {
  const controller = createSnapshotMonitorController(EXPECTED_PATH);
  controller.handleResponse(
    fakeResponse(validSnapshot({ done: 3, passed: 1, failed: 1, not_scored: 0 })),
  );
  await assert.rejects(
    () => controller.assertClean({ minSamples: 1 }),
    /done \(3\) != passed\+failed\+not_scored \(2\)/,
  );
});

test('fails loudly when total != queued + running + grading + done + interrupted + not_started', async () => {
  const controller = createSnapshotMonitorController(EXPECTED_PATH);
  controller.handleResponse(fakeResponse(validSnapshot({ total: 9 })));
  await assert.rejects(
    () => controller.assertClean({ minSamples: 1 }),
    /total \(9\) != queued\+running\+grading\+done\+interrupted\+not_started \(4\)/,
  );
});

test('fails when zero samples were observed', async () => {
  const controller = createSnapshotMonitorController(EXPECTED_PATH);
  await assert.rejects(
    () => controller.assertClean({ minSamples: 1 }),
    /expected at least 1 sample/,
  );
});

test('ignores aborted JSON decode during navigation while still catching later invariant failures', async () => {
  const controller = createSnapshotMonitorController(EXPECTED_PATH);
  controller.handleResponse(fakeResponse(null, { rejectJson: true }));
  controller.handleResponse(fakeResponse(validSnapshot()));
  const samples = await controller.assertClean({ minSamples: 1 });
  assert.equal(samples.length, 1);

  controller.handleResponse(fakeResponse(validSnapshot({ done: 0 })));
  await assert.rejects(
    () => controller.assertClean({ minSamples: 1 }),
    /done \(0\) != passed\+failed\+not_scored \(2\)/,
  );
});

test('rejects livekit_token, listen_url, JWTs, capability URLs, and sentinels', () => {
  const sentinel = 'wss://monitor.vapi.example/listen/e2e-sentinel-42';
  assert.doesNotThrow(() =>
    validateNoListenUrlLeaked(
      { events: [{ id: '1', payload: { text: 'hello' } }] },
      'clean',
      [sentinel],
    ),
  );
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { listen_url: 'https://example.com' } }, 'listen-key'),
    /forbidden capability key/,
  );
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { livekit_token: 'abc' } }, 'livekit-key'),
    /forbidden capability key/,
  );
  assert.throws(
    () =>
      validateNoListenUrlLeaked(
        {
          payload: {
            nested: 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signature1234',
          },
        },
        'jwt',
      ),
    /leaked JWT/,
  );
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { url: sentinel } }, 'sentinel', [sentinel]),
    /leaked capability URL|leaked forbidden sentinel/,
  );
});

test('fails loudly when counts contain fractional numbers', async () => {
  const controller = createSnapshotMonitorController(EXPECTED_PATH);
  controller.handleResponse(
    fakeResponse(
      validSnapshot({
        total: 1,
        queued: 0.5,
        running: 0.5,
        grading: 0,
        done: 0,
        passed: 0,
        failed: 0,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
      }),
    ),
  );
  await assert.rejects(
    () => controller.assertClean({ minSamples: 1 }),
    /must be a non-negative integer/i,
  );
});

test('rejects whitespace-padded HS256 JWT without eyJ prefix', () => {
  const b64u = (text) =>
    Buffer.from(text, 'utf8')
      .toString('base64')
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '');
  const paddedJwt = `${b64u('{ "alg": "HS256", "typ": "JWT" }')}.${b64u('{ "sub": "viewer-1" }')}.${b64u('0123456789abcdef0123456789abcdef')}`;
  assert.equal(paddedJwt.startsWith('eyJ'), false);
  assert.throws(
    () => validateNoListenUrlLeaked({ events: [{ arbitrary: paddedJwt }] }, 'ws-jwt'),
    /JWT/i,
  );
});

test('rejects signed HS256 JWT with short empty-object payload {}', () => {
  const b64u = (raw) =>
    Buffer.from(raw)
      .toString('base64')
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '');
  const headerSeg = b64u('{"alg":"HS256","typ":"JWT"}');
  const payloadSeg = b64u('{}');
  assert.equal(payloadSeg, 'e30');
  const sigSeg = b64u(
    createHmac('sha256', 'test-secret').update(`${headerSeg}.${payloadSeg}`).digest(),
  );
  const shortPayloadJwt = `${headerSeg}.${payloadSeg}.${sigSeg}`;
  assert.throws(
    () => validateNoListenUrlLeaked({ events: [{ arbitrary: shortPayloadJwt }] }, 'short-jwt'),
    /JWT/i,
  );
});

test('rejects camelCase controlUrl/monitorUrl and https listen/monitor/control URLs', () => {
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { controlUrl: 'https://example.com/ok' } }, 'camel-control'),
    /forbidden capability key/,
  );
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { monitorUrl: 'https://example.com/ok' } }, 'camel-monitor'),
    /forbidden capability key/,
  );
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { ref: 'https://aws.vapi.ai/call/c1/control' } }, 'https-control'),
    /leaked capability URL/,
  );
  assert.throws(
    () => validateNoListenUrlLeaked({ payload: { ref: 'https://monitor.vapi.example/calls/c1' } }, 'https-monitor'),
    /leaked capability URL/,
  );
  assert.doesNotThrow(() =>
    validateNoListenUrlLeaked(
      { payload: { recording: 'https://storage.example/recordings/combined.mp4' } },
      'benign-https',
    ),
  );
  assert.throws(
    () => validateNoCapabilityLeakInText('<div>wss://monitor.vapi.ai/listen/abc</div>', 'dom', ['wss://monitor.vapi.ai/listen/abc']),
    /leaked forbidden sentinel/,
  );
  assert.throws(
    () => validateNoCapabilityLeakInText('{"controlUrl":"https://example.com"}', 'console'),
    /leaked forbidden capability key/,
  );
});
