import { test, expect } from '@playwright/test';
import { createServer } from 'node:http';
import { randomUUID } from 'node:crypto';
import { MockUpstream } from '../lib/upstream';
// @ts-expect-error JavaScript mock server, shared with the attested Compose service.
import { handleRequest } from '../stack/mock-llm/server.mjs';

async function fixture() {
  const server = createServer(handleRequest);
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('missing test listener');
  const origin = `http://127.0.0.1:${address.port}`;
  const upstream = new MockUpstream(origin);
  const scenario = `cj-${randomUUID()}`;
  const send = (options = {}, signal?: AbortSignal) => fetch(`${origin}/s/${scenario}/-/v1/chat/completions`, {
    method: 'POST', signal, headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'gpt-4o', messages: [{ role: 'user', content: 'private-input' }], ...options }),
  });
  return { upstream, origin, scenario, send, async close() {
    server.closeAllConnections();
    await new Promise<void>((resolve, reject) => server.close(e => e ? reject(e) : resolve()));
  } };
}

test('HR-CJ-02 pins the complete request prefix and records dispatch without payloads', async () => {
  const f = await fixture();
  try {
    expect(f.upstream, 'request receipt seam').toHaveProperty('checkpoint');
    const before = await f.upstream.checkpoint(f.scenario);
    expect(await f.upstream.dispatchSince(before, 0)).toMatchObject({ count: 0, passed: true });
    // An empty checkpoint must not become a false zero after mock replacement.
    await expect(f.upstream.dispatchSince({ ...before, instanceId: randomUUID() }, 0)).rejects.toThrow('mock instance changed');
    await (await f.send()).text();
    const receipt = await f.upstream.dispatchSince(before, 1);
    expect(receipt).toMatchObject({ count: 1, passed: true });
    expect(JSON.stringify(receipt)).not.toContain('private-input');
    await expect(f.upstream.dispatchSince(before, 0)).rejects.toThrow('dispatch count');
    const after = await f.upstream.checkpoint(f.scenario);
    await expect(f.upstream.dispatchSince({ ...after, prefixDigest: '0'.repeat(64) }, 0)).rejects.toThrow('request history');
    await expect(f.upstream.dispatchSince({ ...after, count: after.count + 1 }, 0)).rejects.toThrow('request history');
  } finally { await f.close(); }
});

test('HR-CJ-03 stream remains controlled until release and cancellation reaches the provider', async () => {
  const f = await fixture();
  const controller = new AbortController();
  try {
    expect(f.upstream, 'controlled stream seam').toHaveProperty('streams');
    const url = new URL(f.upstream.baseUrl(f.scenario, { hold: true }));
    const response = await fetch(`${f.origin}${url.pathname}/v1/chat/completions`, {
      method: 'POST', signal: controller.signal, headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ stream: true, messages: [{ role: 'user', content: 'first' }] }),
    });
    expect(response.status).toBe(200);
    const reader = response.body!.getReader();
    const first = await reader.read();
    expect(new TextDecoder().decode(first.value)).toContain('assistant');
    expect(await f.upstream.streams(f.scenario)).toEqual([{ attempt: 1, state: 'held', chunks: 1 }]);
    controller.abort();
    await reader.cancel().catch(() => undefined);
    await expect.poll(() => f.upstream.streams(f.scenario), { timeout: 5_000 }).toEqual([
      { attempt: 1, state: 'cancelled', chunks: 1 },
    ]);
    await expect(f.upstream.release(f.scenario, 1)).rejects.toThrow('not held');
    const next = await fetch(`${f.origin}${url.pathname}/v1/chat/completions`, {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ stream: true, messages: [{ role: 'user', content: 'second' }] }),
    });
    expect(await f.upstream.streams(f.scenario)).toHaveLength(2);
    await f.upstream.release(f.scenario, 2);
    const text = await next.text();
    expect(text).toContain('second');
    expect(text).toContain('[DONE]');
    expect(await f.upstream.streams(f.scenario)).toEqual([
      { attempt: 1, state: 'cancelled', chunks: 1 }, { attempt: 2, state: 'completed', chunks: 4 },
    ]);
    await expect(f.upstream.release(f.scenario, 2)).rejects.toThrow('not held');
  } finally { controller.abort(); await f.close(); }
});

test('HR-CJ-05 supplies exact bounded output bytes, not a stale echoed input', async () => {
  const f = await fixture();
  try {
    const url = new URL(f.upstream.baseUrl(f.scenario, { outputBytes: 8193 }));
    const response = await fetch(`${f.origin}${url.pathname}/v1/chat/completions`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ messages: [] }),
    });
    const data = await response.json();
    expect(response.status).toBe(200);
    expect(data.choices[0].message.content).toBe('x'.repeat(8193));
    expect(() => f.upstream.baseUrl(f.scenario, { outputBytes: -1 })).toThrow('outputBytes');
    expect(() => f.upstream.baseUrl(f.scenario, { outputBytes: 1048577 })).toThrow('outputBytes');
  } finally { await f.close(); }
});

const frames = (raw: string) => raw.split('\n\n').filter(s => s.startsWith('data: ') && s !== 'data: [DONE]')
  .map(s => JSON.parse(s.slice(6)) as { choices: { delta: { content?: string }; finish_reason: string | null }[] });
const contents = (raw: string) => frames(raw).flatMap(f => f.choices.map(c => c.delta.content ?? ''));

test('content-before-hold emits its chunks before the hold, then release completes the same stream', async () => {
  const f = await fixture();
  const controller = new AbortController();
  try {
    const url = new URL(f.upstream.baseUrl(f.scenario, { hold: true, contentBeforeHold: 2 } as never));
    expect(url.pathname).toContain('before=2');
    const response = await fetch(`${f.origin}${url.pathname}/v1/chat/completions`, {
      method: 'POST', signal: controller.signal, headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ stream: true, messages: [{ role: 'user', content: 'second' }] }),
    });
    expect(response.status).toBe(200);
    const reader = response.body!.getReader();
    let seen = '';
    while (!seen.includes('before-hold-2')) {
      const part = await reader.read();
      if (part.done) break;
      seen += new TextDecoder().decode(part.value);
    }
    // Two deterministic content chunks arrived; no terminal event and none of the reply yet.
    expect(contents(seen).filter(Boolean)).toEqual(['before-hold-1 ', 'before-hold-2 ']);
    expect(seen).not.toContain('[DONE]');
    expect(seen).not.toContain('"finish_reason":"stop"');
    expect(await f.upstream.streams(f.scenario)).toEqual([{ attempt: 1, state: 'held', chunks: 3 }]);
    await f.upstream.release(f.scenario, 1);
    let rest = '';
    for (;;) {
      const part = await reader.read();
      if (part.done) break;
      rest += new TextDecoder().decode(part.value);
    }
    expect(contents(seen + rest).join('')).toBe('before-hold-1 before-hold-2 echo: second');
    expect(rest).toContain('[DONE]');
    expect(await f.upstream.streams(f.scenario)).toEqual([{ attempt: 1, state: 'completed', chunks: 6 }]);
  } finally { controller.abort(); await f.close(); }
});

test('content-before-hold refuses a count without a hold or outside 1-64', async () => {
  const f = await fixture();
  try {
    const build = (o: Record<string, unknown>) => () => f.upstream.baseUrl(f.scenario, o as never);
    expect(build({ contentBeforeHold: 2 })).toThrow('contentBeforeHold');
    for (const n of [0, -1, 65, 1.5]) expect(build({ hold: true, contentBeforeHold: n })).toThrow('contentBeforeHold');
    expect(build({ hold: true, contentBeforeHold: 64 })).not.toThrow();
    // The server refuses the directive on its own, whatever the client sent.
    const bare = await fetch(`${f.origin}/s/${f.scenario}/before=2/v1/chat/completions`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ stream: true, messages: [] }),
    });
    expect(bare.status).toBe(400);
    const over = await fetch(`${f.origin}/s/${f.scenario}/hold=1,before=65/v1/chat/completions`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ stream: true, messages: [] }),
    });
    expect(over.status).toBe(400);
  } finally { await f.close(); }
});

test('an unheld scoped stream and the existing directives keep their exact wire', async () => {
  const f = await fixture();
  try {
    const response = await f.send({ stream: true, messages: [{ role: 'user', content: 'hi there' }] });
    const chunk = (delta: unknown, finish: string | null = null) => `data: ${JSON.stringify({
      id: 'chatcmpl-e2e', object: 'chat.completion.chunk', model: 'gpt-4o',
      choices: [{ index: 0, delta, finish_reason: finish }],
    })}\n\n`;
    expect(await response.text()).toBe([
      chunk({ role: 'assistant' }), chunk({ content: 'echo: ' }), chunk({ content: 'hi ' }),
      chunk({ content: 'there' }), chunk({}, 'stop'),
      `data: ${JSON.stringify({ id: 'chatcmpl-e2e', object: 'chat.completion.chunk', model: 'gpt-4o', choices: [],
        usage: { prompt_tokens: 7, completion_tokens: 7, total_tokens: 14 } })}\n\n`,
      'data: [DONE]\n\n',
    ].join(''));
    const plain = await (await f.send({ messages: [{ role: 'user', content: 'hi there' }] })).json();
    expect(plain.choices[0].message.content).toBe('echo: hi there');
    expect(plain.choices[0].finish_reason).toBe('stop');
    for (const directive of ['lat=120001', 'status=399', 'failures=101', 'bytes=0', 'bytes=1048577', 'hold=2', 'thinking=0']) {
      const bad = await fetch(`${f.origin}/s/${f.scenario}/${directive}/v1/chat/completions`, {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ messages: [] }),
      });
      expect(bad.status, directive).toBe(400);
    }
    expect((await f.upstream.requests(f.scenario)).length).toBe(2);
  } finally { await f.close(); }
});

test('the existing client surface and base URLs are unchanged for current consumers', async () => {
  const f = await fixture();
  try {
    const mock = f.upstream;
    const host = 'http://llm.e2e-public.test:8080/s/fixture';
    expect(mock.baseUrl('fixture')).toBe(`${host}/-`);
    expect(mock.baseUrl('fixture', { latencyMs: 5, status: 503, failures: 2, usage: 'zero', served: 'a/b', cost: 0.5 }))
      .toBe(`${host}/lat=5,status=503,failures=2,usage=zero,served=a%2Fb,cost=0.5`);
    expect(mock.baseUrl('fixture', { thinking: true, image: true })).toBe(`${host}/thinking=1,image=1`);
    for (const method of ['registerReply', 'registerReplyRules', 'clearReplies', 'inferenceCount', 'requests'])
      expect(typeof (mock as never as Record<string, unknown>)[method], method).toBe('function');
    const upstream = await import('../lib/upstream');
    expect(typeof upstream.syntheticProviderKey).toBe('function');
    const before = await mock.inferenceCount();
    await (await f.send()).text();
    expect(await mock.inferenceCount()).toBe(before + 1);
    const [row] = await mock.requests(f.scenario);
    expect(Object.keys(row).sort()).toEqual(['at', 'body', 'headers', 'method', 'path']);
    const listed = await fetch(`${f.origin}/__requests/${f.scenario}`);
    expect(Object.keys(await listed.json()).sort()).toEqual(['requests', 'scenario']);
  } finally { await f.close(); }
});
