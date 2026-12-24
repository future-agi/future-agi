import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import test from 'node:test';

import {
  auditBrowserT17Capture,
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


test('catches delimited terminal /listen, /monitor, and /control HTTPS URLs in JSON, HTML, and text', () => {
  assert.throws(
    () =>
      validateNoCapabilityLeakInText(
        '{"opaque":"https://aws.vapi.ai/call/call-9/control"}',
        'json-delim',
      ),
    /leaked capability URL/,
  );
  assert.throws(
    () =>
      validateNoCapabilityLeakInText(
        '<a href="https://aws.vapi.ai/call/call-9/listen">Listen</a>',
        'html-delim',
      ),
    /leaked capability URL/,
  );
  assert.throws(
    () =>
      validateNoCapabilityLeakInText(
        'GET https://aws.vapi.ai/call/call-9/monitor status=200',
        'space-delim',
      ),
    /leaked capability URL/,
  );
  assert.doesNotThrow(() =>
    validateNoCapabilityLeakInText(
      'GET https://app.futureagi.com/simulate/monitoring status=200',
      'benign-monitoring',
    ),
  );
});

test('auditBrowserT17Capture catches text/plain response leaks and DOM LiveKit JWT/key leaks while exempting session auth JWT', () => {
  const b64u = (text) =>
    Buffer.from(text, 'utf8')
      .toString('base64')
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '');
  const sessionJwt = `${b64u('{"alg":"HS256","typ":"JWT"}')}.${b64u('{"sub":"session-user"}')}.${b64u('session-sig-0123456789abcdef')}`;
  const livekitJwt = `${b64u('{"alg":"HS256","typ":"JWT"}')}.${b64u('{"sub":"livekit-viewer","video":{"room":"r1"}}')}.${b64u('livekit-sig-0123456789abcdef')}`;
  const sentinel = 'wss://monitor.vapi.ai/calls/s1/listen?sig=sentinel-secret';
  const baseCapture = () => ({
    domHtml: `<div data-session="${sessionJwt}">Run detail</div>`,
    consoleMessages: ['connected'],
    localStorage: [['accessToken', sessionJwt]],
    sessionStorage: [],
    responses: [
      {
        url: 'http://localhost:8100/assets/index-abc123.js',
        pathname: '/assets/index-abc123.js',
        contentType: 'application/javascript',
        cacheControl: 'public',
        bodyText:
          'const placeholder = "wss://your-project.livekit.cloud"; const ref = trial.listen_url; const defaults = { listen_url: null, livekit_token: undefined, livekitApiSecret: "" };',
      },
      {
        url: 'http://localhost:8100/simulate/v3/test-executions/exec-1/live/trials/trial-1/',
        pathname: '/simulate/v3/test-executions/exec-1/live/trials/trial-1/',
        contentType: 'application/json',
        cacheControl: 'no-store, private',
        bodyText: JSON.stringify({
          listen: { available: true, url: sentinel, token: livekitJwt },
          turns: [],
        }),
      },
    ],
  });

  // Clean capture with exempted session JWT, static bundle placeholder, and authorized trial endpoint passes.
  const ok = auditBrowserT17Capture(baseCapture(), {
    label: 'clean',
    executionId: 'exec-1',
    sentinel,
    allowAuthorizedTrialPath: true,
  });
  assert.equal(ok.authorizedTrialResponsesChecked, 1);

  // text/plain response leaking a capability URL must fail.
  const textLeakUrl = baseCapture();
  textLeakUrl.responses.push({
    url: 'http://localhost:8100/simulate/v3/debug/export.txt',
    pathname: '/simulate/v3/debug/export.txt',
    contentType: 'text/plain; charset=utf-8',
    cacheControl: '',
    bodyText: 'upstream=https://aws.vapi.ai/call/call-9/control status=200',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(textLeakUrl, {
        label: 'text-plain-url',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked capability URL/,
  );

  // text/plain response leaking a LiveKit JWT must fail.
  const textLeakJwt = baseCapture();
  textLeakJwt.responses.push({
    url: 'http://localhost:8100/simulate/v3/debug/export.txt',
    pathname: '/simulate/v3/debug/export.txt',
    contentType: 'text/plain',
    cacheControl: '',
    bodyText: `viewer_token=${livekitJwt}`,
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(textLeakJwt, {
        label: 'text-plain-jwt',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked JWT capability token/,
  );

  // Live DOM leaking a LiveKit JWT must fail even though session accessToken is exempted.
  const domLeakJwt = baseCapture();
  domLeakJwt.domHtml = `<div data-token="${livekitJwt}">Live audio</div>`;
  assert.throws(
    () =>
      auditBrowserT17Capture(domLeakJwt, {
        label: 'dom-livekit-jwt',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked JWT capability token/,
  );

  // Live DOM leaking a capability key must fail.
  const domLeakKey = baseCapture();
  domLeakKey.domHtml = `<script id="state">{"controlUrl":"https://example.com/ok"}</script>`;
  assert.throws(
    () =>
      auditBrowserT17Capture(domLeakKey, {
        label: 'dom-key',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked forbidden capability key/,
  );

  // /assets/runtime-config.js embedding a livekit_api_secret literal must fail.
  const assetLeakSecret = baseCapture();
  assetLeakSecret.responses.push({
    url: 'http://localhost:8100/assets/runtime-config.js',
    pathname: '/assets/runtime-config.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText: 'window.__RUNTIME_CONFIG__ = { livekit_api_secret: "real-secret-value" };',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetLeakSecret, {
        label: 'asset-runtime-config-secret',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked forbidden capability key/,
  );

  // /assets/runtime-config.js embedding a real /monitor URL must fail.
  const assetLeakMonitorUrl = baseCapture();
  assetLeakMonitorUrl.responses.push({
    url: 'http://localhost:8100/assets/runtime-config.js',
    pathname: '/assets/runtime-config.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText: 'window.__RUNTIME_CONFIG__ = { endpoint: "https://provider.example/calls/c-1/monitor" };',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetLeakMonitorUrl, {
        label: 'asset-runtime-config-url',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked capability URL/,
  );

  // /assets/runtime-config.js embedding a real LiveKit room URL (even on livekit.cloud) must fail.
  const assetLeakLivekitUrl = baseCapture();
  assetLeakLivekitUrl.responses.push({
    url: 'http://localhost:8100/assets/runtime-config.js',
    pathname: '/assets/runtime-config.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText: 'window.__RUNTIME_CONFIG__ = { room: "wss://prod-tenant.livekit.cloud/room-1" };',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetLeakLivekitUrl, {
        label: 'asset-runtime-config-livekit-url',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked capability URL/,
  );

  // Template-literal /monitor, /listen, and /control URLs in static JS must fail.
  for (const suffix of ['monitor', 'listen', 'control']) {
    const assetLeakTemplateUrl = baseCapture();
    assetLeakTemplateUrl.responses.push({
      url: 'http://localhost:8100/assets/runtime-config.js',
      pathname: '/assets/runtime-config.js',
      contentType: 'application/javascript',
      cacheControl: 'public',
      bodyText: `const endpoint = \`https://provider.example/calls/c-1/${suffix}\`;`,
    });
    assert.throws(
      () =>
        auditBrowserT17Capture(assetLeakTemplateUrl, {
          label: `asset-template-url-${suffix}`,
          executionId: 'exec-1',
          sentinel,
          allowAuthorizedTrialPath: true,
        }),
      /leaked capability URL/,
    );
  }

  // Parenthetical placeholder example inside static JS help copy (e.g. livekitUrl.js) is allowed,
  // while any path/query extension inside parentheses is still rejected.
  const assetParentheticalExample = baseCapture();
  assetParentheticalExample.responses.push({
    url: 'http://localhost:8100/assets/PlatformConnectFlow-abc123.js',
    pathname: '/assets/PlatformConnectFlow-abc123.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText:
      'const LIVEKIT_URL_ERROR = "LiveKit URL must start with wss:// or https:// (for example, wss://your-project.livekit.cloud).";',
  });
  auditBrowserT17Capture(assetParentheticalExample, {
    label: 'asset-parenthetical-placeholder-ok',
    executionId: 'exec-1',
    sentinel,
    allowAuthorizedTrialPath: true,
  });

  const assetParentheticalBypass = baseCapture();
  assetParentheticalBypass.responses.push({
    url: 'http://localhost:8100/assets/PlatformConnectFlow-abc123.js',
    pathname: '/assets/PlatformConnectFlow-abc123.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText:
      'const LIVEKIT_URL_ERROR = "LiveKit URL (for example, wss://your-project.livekit.cloud/listen?token=abc).";',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetParentheticalBypass, {
        label: 'asset-parenthetical-placeholder-bypass',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked capability URL/,
  );

  // Comma-extended placeholder URL must not bypass exact placeholder matching.
  const assetPlaceholderBypass = baseCapture();
  assetPlaceholderBypass.responses.push({
    url: 'http://localhost:8100/assets/runtime-config.js',
    pathname: '/assets/runtime-config.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText: 'const room = "wss://your-project.livekit.cloud,real-path";',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetPlaceholderBypass, {
        label: 'asset-placeholder-comma-bypass',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked capability URL/,
  );

  // Bracket-property assignment to capability key in static JS must fail.
  const assetBracketSecret = baseCapture();
  assetBracketSecret.responses.push({
    url: 'http://localhost:8100/assets/runtime-config.js',
    pathname: '/assets/runtime-config.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText: 'window["livekit_api_secret"] = "real-secret";',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetBracketSecret, {
        label: 'asset-bracket-secret',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked forbidden capability key/,
  );

  // Comment between capability key and literal value in static JS must fail.
  const assetCommentSecret = baseCapture();
  assetCommentSecret.responses.push({
    url: 'http://localhost:8100/assets/runtime-config.js',
    pathname: '/assets/runtime-config.js',
    contentType: 'application/javascript',
    cacheControl: 'public',
    bodyText: 'window.__CFG__ = {livekit_api_secret: /* config */ "real-secret"};',
  });
  assert.throws(
    () =>
      auditBrowserT17Capture(assetCommentSecret, {
        label: 'asset-comment-secret',
        executionId: 'exec-1',
        sentinel,
        allowAuthorizedTrialPath: true,
      }),
    /leaked forbidden capability key/,
  );
});

test('auditBrowserT17Capture allows authorized trial listen.url/livekit_url/livekit_token with no-store but rejects leaks elsewhere', () => {
  const sentinel = 'wss://monitor.vapi.ai/listen/auth-trial-sentinel';
  const authorizedTrialPath = '/simulate/v3/test-executions/exec-9/live/trials/trial-1/';

  const cleanResult = auditBrowserT17Capture(
    {
      domHtml: '<div>Live trial active</div>',
      consoleMessages: [],
      localStorage: [],
      sessionStorage: [],
      responses: [
        {
          pathname: authorizedTrialPath,
          contentType: 'application/json',
          cacheControl: 'private, no-store',
          bodyText: JSON.stringify({
            turns: [],
            subgoals: [],
            listen: {
              available: true,
              mode: 'vapi_ws',
              provider: 'vapi',
              url: sentinel,
              livekit_url: null,
              livekit_token: null,
            },
          }),
        },
      ],
    },
    {
      label: 'authorized-trial-ok',
      executionId: 'exec-9',
      sentinel,
      allowAuthorizedTrialPath: true,
    },
  );
  assert.equal(cleanResult.authorizedTrialResponsesChecked, 1);

  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Live trial active</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [
            {
              pathname: authorizedTrialPath,
              contentType: 'application/json',
              cacheControl: 'private, no-store',
              bodyText: JSON.stringify({
                turns: [{ text: 'ok', livekit_token: 'leaked-outside-listen' }],
                listen: {
                  available: true,
                  url: sentinel,
                  livekit_url: null,
                  livekit_token: null,
                },
              }),
            },
          ],
        },
        {
          label: 'authorized-trial-leaked-in-turns',
          executionId: 'exec-9',
          sentinel,
          allowAuthorizedTrialPath: true,
        },
      ),
    /forbidden capability key exposed/,
  );

  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Live trial active</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [
            {
              pathname: authorizedTrialPath,
              contentType: 'application/json',
              cacheControl: 'private, no-store',
              bodyText: JSON.stringify({
                turns: [],
                listen: {
                  available: true,
                  url: sentinel,
                  livekit_url: null,
                  livekit_token: null,
                  livekit_api_secret: 'must-never-appear',
                },
              }),
            },
          ],
        },
        {
          label: 'authorized-trial-leaked-secret',
          executionId: 'exec-9',
          sentinel,
          allowAuthorizedTrialPath: true,
        },
      ),
    /forbidden capability key exposed/,
  );
});

test('auditBrowserT17Capture allows empty agentDefinitionDetail.livekitApiKey on authenticated run-tests detail only', () => {
  const sentinel = 'wss://monitor.vapi.ai/listen/run-test-sentinel';
  const runTestPath = '/simulate/run-tests/b5acbeba-b64b-437a-93ac-2c6568df9e6c/';

  auditBrowserT17Capture(
    {
      domHtml: '<div>Run completed</div>',
      consoleMessages: [],
      localStorage: [],
      sessionStorage: [],
      responses: [
        {
          pathname: runTestPath,
          contentType: 'application/json',
          cacheControl: '',
          bodyText: JSON.stringify({
            id: 'b5acbeba-b64b-437a-93ac-2c6568df9e6c',
            agentDefinitionDetail: {
              livekitUrl: '',
              livekitApiKey: '',
              livekitAgentName: '',
            },
          }),
        },
      ],
    },
    {
      label: 'auth-run-test-empty-key',
      executionId: 'exec-10',
      sentinel,
      allowAuthorizedTrialPath: true,
    },
  );

  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Run completed</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [
            {
              pathname: runTestPath,
              contentType: 'application/json',
              cacheControl: '',
              bodyText: JSON.stringify({
                id: 'b5acbeba-b64b-437a-93ac-2c6568df9e6c',
                agentDefinitionDetail: {
                  livekitUrl: '',
                  livekitApiKey: 'API_NON_EMPTY_SECRET',
                },
              }),
            },
          ],
        },
        {
          label: 'auth-run-test-populated-key',
          executionId: 'exec-10',
          sentinel,
          allowAuthorizedTrialPath: true,
        },
      ),
    /leaked forbidden capability key/,
  );

  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Public share</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [
            {
              pathname: runTestPath,
              contentType: 'application/json',
              cacheControl: '',
              bodyText: JSON.stringify({
                agentDefinitionDetail: {
                  livekitApiKey: '',
                },
              }),
            },
          ],
        },
        {
          label: 'public-run-test-must-not-exempt',
          executionId: 'exec-10',
          sentinel,
          allowAuthorizedTrialPath: false,
        },
      ),
    /leaked forbidden capability key/,
  );
});

test('auditBrowserT17Capture scans WebSocket frames and rejects leaked sentinels, capability keys, URLs, and JWTs', () => {
  const sentinel = 'wss://monitor.vapi.ai/listen/ws-frame-sentinel';
  const wsPath = '/ws/simulate/runs/exec-ws-1/';
  const wsUrl = `wss://app.futureagi.test${wsPath}`;

  const cleanResult = auditBrowserT17Capture(
    {
      domHtml: '<div>Live call</div>',
      consoleMessages: [],
      localStorage: [],
      sessionStorage: [],
      responses: [],
      wsFrames: [
        {
          url: wsUrl,
          pathname: wsPath,
          payloadText: JSON.stringify({
            type: 'event',
            seq: 4,
            event: {
              type: 'call_monitor',
              payload: { provider: 'vapi', redacted: true },
            },
          }),
        },
        {
          url: wsUrl,
          pathname: wsPath,
          payloadText: JSON.stringify({
            type: 'event',
            seq: 5,
            event: {
              type: 'scenario_turn',
              payload: { turn: 0, role: 'agent', text: 'Hello, how can I help?' },
            },
          }),
        },
      ],
    },
    {
      label: 'clean-ws-frames',
      executionId: 'exec-ws-1',
      sentinel,
      allowAuthorizedTrialPath: true,
    },
  );
  assert.equal(cleanResult.wsFramesChecked, 2);

  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Live call</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [],
          wsFrames: [
            {
              url: wsUrl,
              pathname: wsPath,
              payloadText: JSON.stringify({
                type: 'event',
                seq: 6,
                event: {
                  type: 'call_monitor',
                  payload: { endpoint: sentinel },
                },
              }),
            },
          ],
        },
        {
          label: 'ws-leaked-sentinel',
          executionId: 'exec-ws-1',
          sentinel,
          allowAuthorizedTrialPath: true,
        },
      ),
    /leaked forbidden sentinel/,
  );

  const livekitJwt = [
    Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url'),
    Buffer.from(JSON.stringify({ sub: 'listener-1', video: { room: 'call-1' } })).toString('base64url'),
    'sig_ws_leak',
  ].join('.');
  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Live call</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [],
          wsFrames: [
            {
              url: wsUrl,
              pathname: wsPath,
              payloadText: JSON.stringify({
                type: 'event',
                seq: 7,
                event: {
                  type: 'scenario_turn',
                  payload: { text: `token=${livekitJwt}` },
                },
              }),
            },
          ],
        },
        {
          label: 'ws-leaked-jwt',
          executionId: 'exec-ws-1',
          sentinel,
          allowAuthorizedTrialPath: true,
        },
      ),
    /leaked JWT capability token/,
  );

  assert.throws(
    () =>
      auditBrowserT17Capture(
        {
          domHtml: '<div>Live call</div>',
          consoleMessages: [],
          localStorage: [],
          sessionStorage: [],
          responses: [],
          wsFrames: [
            {
              url: wsUrl,
              pathname: wsPath,
              payloadText: JSON.stringify({
                type: 'event',
                seq: 8,
                event: {
                  type: 'call_monitor',
                  payload: { listen_url: 'https://provider.example/safe' },
                },
              }),
            },
          ],
        },
        {
          label: 'ws-leaked-capability-key',
          executionId: 'exec-ws-1',
          sentinel,
          allowAuthorizedTrialPath: true,
        },
      ),
    /leaked forbidden capability key/,
  );
});
