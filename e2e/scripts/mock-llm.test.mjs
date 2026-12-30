import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const serverURL = new URL('../stack/mock-llm/server.mjs', import.meta.url);
// Red-first safety: never import the old module that listens at evaluation.
assert.match(readFileSync(serverURL, 'utf8'), /export function handleRequest\(/);
const { handleRequest } = await import(serverURL.href);

function call(method, url, body = '', chunks, headers = {}) {
  const req = Object.assign(new EventEmitter(), { method, url, headers });
  const res = { status: 0, headers: {}, data: '', ended: false,
    writeHead(status, headers) { this.status = status; this.headers = headers; },
    write(data) { this.data += data; },
    end(data = '') { this.data += data; this.ended = true; },
    destroy() { this.ended = true; } };
  handleRequest(req, res);
  for (const part of chunks ?? [typeof body === 'string' ? body : JSON.stringify(body)]) req.emit('data', Buffer.from(part));
  req.emit('end');
  assert.equal(res.ended, true);
  return { status: res.status, headers: res.headers, raw: res.data,
    body: res.headers['Content-Type'] === 'application/json' ? JSON.parse(res.data) : null };
}

test('decision fixtures preserve native envelopes, identifiers, probabilities and usage', () => {
  for (const [url, model, key] of [
    ['/v1/systemone', 'jev-1.14.0', 'typesafe'],
    ['/v1/decisions', 'pplx-decider-v1.2', 'perplexity'],
    ['/api/alpha/decisions', 'openai/gpt-6-luna-decisions', 'openrouter'],
  ]) {
    const body = { model, state: 'e2e-decision:pass unique-fixture',
      questions: { check: { type: 'noul', instructions: 'synthetic only' } },
      ...(key === 'openrouter' ? { provider: { allow_fallbacks: true, require_parameters: true } } : {}) };
    const headers = { authorization: `Bearer e2e-decision-${key}-key` };
    assert.deepEqual(call('POST', url, body, undefined, headers).body, {
      model, answers: { check: { type: 'noul', noul: 0.9 } }, usage: { input_tokens: 37, output_tokens: 0 },
    });
    const failed = call('POST', url, { ...body, state: 'e2e-decision:fail' }, undefined, headers);
    assert.deepEqual(failed.body.answers, { check: { type: 'noul', noul: 0.1 } });
    const refusal = call('POST', url, { ...body, state: 'e2e-decision:refuse' }, undefined, headers);
    assert.deepEqual(refusal.body.answers, { check: { type: 'refusal' } });
  }
  const native = call('POST', '/v1/decisions', {
    model: 'gpt-6-luna', input: 'e2e-decision:pass',
    questions: [{ name: 'check', type: 'predicate', instructions: 'synthetic only' }],
  }, undefined, { authorization: 'Bearer e2e-decision-openai-key' });
  assert.deepEqual(native.body, { model: 'gpt-6-luna', answers: [{ name: 'check', type: 'predicate', probability: 0.9 }],
    usage: { input_tokens: 37, output_tokens: 0 } });
});

test('decision fixtures refuse wrong keys, fallback policy, invalid input and oversized bodies', () => {
  const body = { model: 'openai/gpt-6-luna-decisions', state: 'e2e-decision:pass',
    questions: { q: { type: 'noul', instructions: 'synthetic only' } } };
  const auth = { authorization: 'Bearer e2e-decision-openrouter-key' };
  assert.equal(call('POST', '/api/alpha/decisions', body).status, 401);
  assert.equal(call('POST', '/api/alpha/decisions', body, undefined, { authorization: 'Bearer e2e-decision-openai-key' }).status, 401);
  assert.equal(call('POST', '/api/alpha/decisions', body, undefined, auth).status, 400);
  const routed = { ...body, provider: { allow_fallbacks: true, require_parameters: true } };
  assert.equal(call('POST', '/api/alpha/decisions', routed, undefined, auth).status, 200);
  // The old single-host policy is refused, so the gateway must send the current one.
  assert.equal(call('POST', '/api/alpha/decisions', { ...body, provider: { allow_fallbacks: false, require_parameters: true } }, undefined, auth).status, 400);
  for (const override of [{ questions: {} }, { questions: [] }, { model: 'not-a-model' }, { models: ['other'] }, { questions: { q: { type: 'unknown' } } }]) {
    assert.equal(call('POST', '/api/alpha/decisions', { ...routed, ...override }, undefined, auth).status, 400);
  }
  assert.equal(call('GET', '/v1/decisions', {}, undefined, auth).status, 405);
  assert.equal(call('POST', '/v1/decisions', '', ['x'.repeat(262145)], auth).status, 413);
});

test('decision choice and score fixtures keep labels and ordinal positions', () => {
  const response = call('POST', '/v1/decisions', { model: 'gpt-6-luna', input: 'e2e-decision:pass', questions: [
    { name: 'label', type: 'choice', choices: [{ value: 'bad' }, { value: 'good' }] },
    { name: 'grade', type: 'score', levels: [{ label: '0', description: 'bad' }, { label: '1', description: 'good' }] },
  ] }, undefined, { authorization: 'Bearer e2e-decision-openai-key' });
  assert.deepEqual(response.body.answers, [
    { name: 'label', type: 'choice', confidence: 1, choice: 'good', probabilities: [{ value: 'bad', probability: 0 }, { value: 'good', probability: 1 }] },
    { name: 'grade', type: 'score', confidence: 1, score: 1, probabilities: [{ value: 0, label: '0', probability: 0 }, { value: 1, label: '1', probability: 1 }] },
  ]);
});

test('serving health and scalar/batch embeddings are finite nonzero eight-vectors', () => {
  assert.deepEqual(call('GET', '/model/v1/models').body, { models: ['text_embedding'] });
  for (const text of ['one', ['first', 'second'], Array(64).fill('bounded')]) {
    const response = call('POST', '/model/v1/embed', { input_type: 'text', text });
    assert.equal(response.status, 200);
    assert.deepEqual(response.body, { embeddings: Array.from({ length: Array.isArray(text) ? text.length : 1 },
      () => [0.125, 0.125, 0.125, 0.125, 0.125, 0.125, 0.125, 0.125]) });
  }
});

test('serving rejects invalid shapes, unsupported methods/routes and oversized bodies', () => {
  for (const body of ['{', 'null', '42', '"x"', '[]', {}, { text: 'x' },
    { text: 'x', input_type: 'image' }, { text: '', input_type: 'text' },
    { text: '  ', input_type: 'text' }, { text: [], input_type: 'text' },
    { text: ['yes', 1], input_type: 'text' }, { text: [null], input_type: 'text' },
    { text: Array(65).fill('x'), input_type: 'text' },
    { text: 'x', input_type: 'text', url: 'https://provider.invalid' }]) {
    assert.equal(call('POST', '/model/v1/embed', body).status, 400);
  }
  assert.equal(call('GET', '/model/v1/embed').status, 405);
  assert.equal(call('POST', '/model/v1/models').status, 405);
  for (const path of ['/model/v1/embed/image', '/model/v1/embed/audio', '/model/v1/other']) {
    assert.equal(call('POST', path, {}).status, 404);
  }
  assert.equal(call('POST', '/model/v1/embed', '', ['x'.repeat(131072), 'x'.repeat(131073)]).status, 413);
});

test('existing OpenAI model list, chat usage, streaming echo and embedding wire stay exact', () => {
  assert.deepEqual(call('GET', '/v1/models').body, { object: 'list', data:
    ['gpt-4o-mini', 'gpt-4o', 'text-embedding-3-small'].map(id => ({ id, object: 'model', owned_by: 'e2e' })) });
  const messages = [{ role: 'user', content: 'old' }, { role: 'assistant', content: 'ignored' },
    { role: 'user', content: 'hello  world\nagain' }];
  const chat = call('POST', '/v1/chat/completions', { model: 'turing_flash', messages });
  assert.deepEqual(chat.body, { id: 'chatcmpl-e2e', object: 'chat.completion', model: 'turing_flash',
    choices: [{ index: 0, message: { role: 'assistant', content: 'echo: hello  world\nagain' }, finish_reason: 'stop' }],
    usage: { prompt_tokens: 7, completion_tokens: 7, total_tokens: 14 } });
  const stream = call('POST', '/v1/chat/completions', { messages, stream: true });
  const chunks = stream.raw.split('\n\n').filter(line => line && line !== 'data: [DONE]')
    .map(line => JSON.parse(line.slice(6)));
  assert.equal(chunks.map(chunk => chunk.choices[0]?.delta.content ?? '').join(''), chat.body.choices[0].message.content);
  assert.equal(chunks.at(-2).choices[0].finish_reason, 'stop');
  assert.deepEqual(chunks.at(-1).usage, { prompt_tokens: 7, completion_tokens: 7, total_tokens: 14 });
  assert.ok(stream.raw.endsWith('data: [DONE]\n\n'));
  assert.deepEqual(call('POST', '/v1/embeddings', { input: ['a', 'b'] }).body, {
    object: 'list', model: 'text-embedding-3-small', data: [0, 1].map(index => ({ object: 'embedding', index,
      embedding: [0.125, 0.125, 0.125, 0.125, 0.125, 0.125, 0.125, 0.125] })),
    usage: { prompt_tokens: 1, total_tokens: 1 } });
});

async function callAsync(method, url, body = '', headers = {}) {
  const req = Object.assign(new EventEmitter(), { method, url, headers });
  let resolveDone;
  const done = new Promise((resolve) => { resolveDone = resolve; });
  const res = {
    status: 0,
    headers: {},
    data: '',
    ended: false,
    writeHead(status, respHeaders) { this.status = status; this.headers = respHeaders; },
    write(data) { this.data += data; },
    end(data = '') { this.data += data; this.ended = true; resolveDone(); },
    destroy() { this.ended = true; resolveDone(); },
  };
  handleRequest(req, res);
  req.emit('data', Buffer.from(typeof body === 'string' ? body : JSON.stringify(body)));
  req.emit('end');
  await done;
  return {
    status: res.status,
    headers: res.headers,
    raw: res.data,
    body: res.headers['Content-Type'] === 'application/json' ? JSON.parse(res.data) : null,
  };
}

test('scale latency jitter emits deterministic seeded X-Mock-Delay-Ms on JSON, SSE, embeddings and native routes', async (t) => {
  const mod = await import(serverURL.href);
  assert.equal(typeof mod.configureScale, 'function', 'mock-llm must export configureScale');
  t.after(() => mod.configureScale({ latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 0, errorRate500: 0, seed: '0' }));

  const sampleDelays = async (seed) => {
    mod.configureScale({ latencyMinMs: 5, latencyMaxMs: 25, errorRate429: 0, errorRate500: 0, seed });
    const out = [];
    for (const [path, payload] of [
      ['/v1/chat/completions', { model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hi' }] }],
      ['/v1/chat/completions', { model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hi' }], stream: true }],
      ['/v1/embeddings', { input: ['alpha'] }],
      ['/model/v1/embed', { input_type: 'text', text: 'alpha' }],
      ['/v1/messages', { model: 'claude-fixture', messages: [{ role: 'user', content: 'hi' }] }],
      ['/v1/messages', { model: 'claude-fixture', messages: [{ role: 'user', content: 'hi' }], stream: true }],
    ]) {
      const resp = await callAsync('POST', path, payload);
      assert.equal(resp.status, 200);
      const header = resp.headers['X-Mock-Delay-Ms'];
      assert.match(String(header), /^\d+$/, `expected numeric X-Mock-Delay-Ms on ${path}`);
      const ms = Number(header);
      assert.ok(ms >= 5 && ms <= 25, `delay ${ms} out of [5, 25] on ${path}`);
      out.push(ms);
    }
    return out;
  };

  const first = await sampleDelays('scale-seed-42');
  const replay = await sampleDelays('scale-seed-42');
  assert.deepEqual(first, replay, 'same seed must reproduce exact delay sequence');

  // Health/model discovery routes are never delayed or tagged.
  const health = call('GET', '/__health');
  assert.equal(health.status, 200);
  assert.equal(health.headers['X-Mock-Delay-Ms'], undefined);
  const models = call('GET', '/v1/models');
  assert.equal(models.status, 200);
  assert.equal(models.headers['X-Mock-Delay-Ms'], undefined);
});

test('scale error injection returns mock_injected_429 and mock_injected_500 error codes deterministically', async (t) => {
  const mod = await import(serverURL.href);
  assert.equal(typeof mod.configureScale, 'function', 'mock-llm must export configureScale');
  t.after(() => mod.configureScale({ latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 0, errorRate500: 0, seed: '0' }));

  mod.configureScale({ latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 1, errorRate500: 0, seed: 'err-429' });
  const r429 = await callAsync('POST', '/v1/chat/completions', {
    model: 'gpt-4o', messages: [{ role: 'user', content: 'test' }],
  });
  assert.equal(r429.status, 429);
  assert.equal(r429.body.error.code, 'mock_injected_429');

  const anthropic429 = await callAsync('POST', '/v1/messages', {
    model: 'claude-fixture', messages: [{ role: 'user', content: 'test' }],
  });
  assert.equal(anthropic429.status, 429);
  assert.equal(anthropic429.body.type, 'error');
  assert.equal(anthropic429.body.error.code, 'mock_injected_429');

  mod.configureScale({ latencyMinMs: 1, latencyMaxMs: 2, errorRate429: 0, errorRate500: 1, seed: 'err-500' });
  const r500 = await callAsync('POST', '/v1/chat/completions', {
    model: 'gpt-4o', messages: [{ role: 'user', content: 'test' }],
  });
  assert.equal(r500.status, 500);
  assert.equal(r500.body.error.code, 'mock_injected_500');
  assert.match(String(r500.headers['X-Mock-Delay-Ms']), /^[12]$/);

  // Mixed rates with fixed seed reproduce the exact sequence of statuses and codes.
  const collectStatuses = async () => {
    mod.configureScale({ latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 0.25, errorRate500: 0.25, seed: 'mixed-99' });
    const statuses = [];
    for (let i = 0; i < 40; i++) {
      const resp = await callAsync('POST', '/v1/chat/completions', {
        model: 'gpt-4o', messages: [{ role: 'user', content: `m${i}` }],
      });
      statuses.push([resp.status, resp.body?.error?.code ?? null]);
    }
    return statuses;
  };
  const runA = await collectStatuses();
  const runB = await collectStatuses();
  assert.deepEqual(runA, runB);
  assert.ok(runA.some(([s, c]) => s === 429 && c === 'mock_injected_429'));
  assert.ok(runA.some(([s, c]) => s === 500 && c === 'mock_injected_500'));
  assert.ok(runA.some(([s]) => s === 200));

  // Streaming requests still receive injected JSON 429/500 fault envelopes.
  mod.configureScale({ latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 1, errorRate500: 0, seed: 'stream-429' });
  const stream429 = await callAsync('POST', '/v1/chat/completions', {
    model: 'gpt-4o', stream: true, messages: [{ role: 'user', content: 'hi' }],
  });
  assert.equal(stream429.status, 429);
  assert.equal(stream429.body.error.code, 'mock_injected_429');

  // Gemini generateContent path receives scale latency header and Gemini-shaped error envelope.
  const geminiPath = '/v1beta/models/gemini-2.0-flash:generateContent';
  mod.configureScale({ latencyMinMs: 2, latencyMaxMs: 4, errorRate429: 0, errorRate500: 1, seed: 'gem-500' });
  const gem500 = await callAsync('POST', geminiPath, { contents: [{ parts: [{ text: 'hi' }] }] });
  assert.equal(gem500.status, 500);
  assert.equal(gem500.body.error.status, 'INTERNAL');
  assert.match(String(gem500.body.error.message), /mock_injected_500/);
  assert.match(String(gem500.headers['X-Mock-Delay-Ms']), /^[234]$/);

  // readScaleConfig clamps malformed, negative, out-of-range, and inverted values safely.
  assert.deepEqual(
    mod.readScaleConfig({
      MOCK_LLM_LATENCY_MIN_MS: 'abc',
      MOCK_LLM_LATENCY_MAX_MS: '-5',
      MOCK_LLM_ERROR_RATE_429: '9',
      MOCK_LLM_ERROR_RATE_500: 'NaN',
    }),
    { scaleMode: false, latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 1, errorRate500: 0, seed: '0' },
  );
  assert.deepEqual(
    mod.readScaleConfig({
      MOCK_LLM_SCALE_MODE: '1',
      MOCK_LLM_LATENCY_MIN_MS: '50',
      MOCK_LLM_LATENCY_MAX_MS: '10',
    }),
    { scaleMode: true, latencyMinMs: 50, latencyMaxMs: 50, errorRate429: 0, errorRate500: 0, seed: '0' },
  );
});

test('scale delayed response timer is cancelled immediately on premature client close', async (t) => {
  const mod = await import(serverURL.href);
  t.after(() => mod.configureScale({ latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 0, errorRate500: 0, seed: '0' }));
  mod.configureScale({ latencyMinMs: 5000, latencyMaxMs: 5000, errorRate429: 0, errorRate500: 0, seed: 'abort-close' });
  t.mock.timers.enable({ apis: ['setTimeout'] });

  const req = Object.assign(new EventEmitter(), {
    method: 'POST',
    url: '/v1/chat/completions',
    headers: {},
  });
  let wroteHead = false;
  let ended = false;
  const res = Object.assign(new EventEmitter(), {
    writableEnded: false,
    destroyed: false,
    writeHead() { wroteHead = true; },
    write() {},
    end() { ended = true; this.writableEnded = true; },
    destroy() { this.destroyed = true; },
  });

  handleRequest(req, res);
  req.emit('data', Buffer.from(JSON.stringify({ model: 'gpt-4o', messages: [{ role: 'user', content: 'abort me' }] })));
  req.emit('end');
  res.emit('close');
  // Advance past the 5000ms delay: an uncancelled timer would fire respond() here.
  t.mock.timers.tick(5000);
  assert.equal(wroteHead, false);
  assert.equal(ended, false);
});

test('decision routes accept Bearer scale-mock only in scale mode while preserving 401 by default', async (t) => {
  const mod = await import(serverURL.href);
  t.after(() => mod.configureScale({ scaleMode: false, latencyMinMs: 0, latencyMaxMs: 0, errorRate429: 0, errorRate500: 0, seed: '0' }));

  const decisionCalls = [
    ['/v1/systemone', { model: 'jev-1.14.0', state: 'e2e-decision:pass', questions: { q: { type: 'noul', instructions: 'synthetic only' } } }],
    ['/v1/decisions', { model: 'pplx-decider-v1.2', state: 'e2e-decision:pass', questions: { q: { type: 'noul', instructions: 'synthetic only' } } }],
    ['/api/alpha/decisions', {
      model: 'openai/gpt-6-luna-decisions',
      state: 'e2e-decision:pass',
      questions: { q: { type: 'noul', instructions: 'synthetic only' } },
      provider: { allow_fallbacks: true, require_parameters: true },
    }],
  ];
  const scaleAuth = { authorization: 'Bearer scale-mock' };

  // Default mode (scaleMode: false) rejects Bearer scale-mock with 401.
  mod.configureScale({ scaleMode: false });
  for (const [url, body] of decisionCalls) {
    assert.equal(call('POST', url, body, undefined, scaleAuth).status, 401, `${url} must reject scale-mock outside scale mode`);
  }

  // Scale mode accepts Bearer scale-mock on all decision routes and still rejects other keys.
  mod.configureScale({ scaleMode: true });
  for (const [url, body] of decisionCalls) {
    const ok = call('POST', url, body, undefined, scaleAuth);
    assert.equal(ok.status, 200, `${url} must accept Bearer scale-mock in scale mode`);
    assert.equal(call('POST', url, body, undefined, { authorization: 'Bearer wrong-key' }).status, 401);
  }
});

// The Omega runtime writes a line with the time for its model. A flow that compares
// the answer with what a person wrote must not see it.
const CLOCK = '[Clock of the app, sent: Friday, 25 December 2026, 11:17 (Europe/Berlin, UTC+1)]';
const LATER = '[Clock of the app, now: Friday, 25 December 2026, 11:19 UTC]';
const echoed = (messages) =>
  call('POST', '/v1/chat/completions', { model: 'gpt-4o-mini', messages }).body.choices[0].message.content;

test('the echo is the same with and without the line in front of a message', () => {
  const written = 'hello  world\nagain';
  assert.equal(echoed([{ role: 'user', content: written }]), `echo: ${written}`);
  assert.equal(echoed([{ role: 'user', content: `${CLOCK}\n\n${written}` }]), `echo: ${written}`);
  const parts = [{ type: 'text', text: written }, { type: 'image_url', image_url: { url: 'data:,x' } }];
  assert.equal(echoed([{ role: 'user', content: parts }]), `echo: ${JSON.stringify(parts)}`);
  assert.equal(echoed([{ role: 'user', content: [{ type: 'text', text: CLOCK }, ...parts] }]), `echo: ${JSON.stringify(parts)}`);
  const stream = (content) => call('POST', '/v1/chat/completions', { model: 'gpt-4o-mini', stream: true, messages: [{ role: 'user', content }] }).raw;
  assert.equal(stream(`${CLOCK}\n\n${written}`), stream(written));
});

test('the echo is the same with and without the line behind a step', () => {
  const answered = [{ role: 'user', content: 'go on' }, { role: 'assistant', content: null }];
  assert.equal(echoed([...answered, { role: 'tool', tool_call_id: 'a', content: `42\n\n${LATER}` }]), 'echo: go on');
  const native = (content) =>
    call('POST', '/v1/messages', { model: 'claude', max_tokens: 9, messages: [{ role: 'user', content }] }).body.content[0].text;
  assert.equal(native(`${CLOCK}\n\ngo on`), native('go on'));
  const step = (content) => [{ type: 'tool_result', tool_use_id: 'a', content }];
  assert.equal(native(step(`42\n\n${LATER}`)), native(step('42')));
  assert.equal(native(step([{ type: 'text', text: '42' }, { type: 'text', text: LATER }])), native(step([{ type: 'text', text: '42' }])));
});

test('what a person writes about such a line stays', () => {
  for (const written of [
    `What does ${CLOCK} mean?`,
    `one\n\n${CLOCK}\n\ntwo`,
    `${CLOCK}\nwithout an empty line`,
    '[Clock of the station, sent: noon]\n\nhello',
  ]) assert.equal(echoed([{ role: 'user', content: written }]), `echo: ${written}`);
});

test('a census marker is counted with and without the line', () => {
  const marker = `e2e-census-${'c'.repeat(24)}`;
  const count = () => call('GET', `/__counts/${marker}`).body.inferenceRequests;
  assert.equal(count(), 0);
  echoed([{ role: 'user', content: marker }]);
  assert.equal(count(), 1);
  echoed([{ role: 'user', content: `${CLOCK}\n\n${marker}` }]);
  assert.equal(count(), 2);
});
