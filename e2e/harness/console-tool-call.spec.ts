import { test, expect } from '@playwright/test';
import { createServer } from 'node:http';
import { randomUUID } from 'node:crypto';
import { MockUpstream, type MockScenario } from '../lib/upstream';
// @ts-expect-error The real Compose mock is JavaScript.
import { handleRequest } from '../stack/mock-llm/server.mjs';

const tool = { type: 'function', function: { name: 'fixture_probe', parameters: {
  type: 'object', properties: { marker: { type: 'string' } }, required: ['marker'],
} } };

async function fixture() {
  const server = createServer(handleRequest);
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('missing listener');
  const origin = `http://127.0.0.1:${address.port}`;
  const upstream = new MockUpstream(origin), scenario = `tool-${randomUUID()}`;
  const path = new URL(upstream.baseUrl(scenario, { toolCall: {
    name: 'fixture_probe', arguments: { marker: 'private-marker' },
  } } as MockScenario)).pathname;
  const send = (extra: Record<string, unknown> = {}) => fetch(`${origin}${path}/v1/chat/completions`, {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'fixture-model', messages: [{ role: 'user', content: 'run the probe' }], tools: [tool], ...extra }),
  });
  return { send, upstream, scenario, async close() {
    server.closeAllConnections();
    await new Promise<void>((resolve, reject) => server.close(e => e ? reject(e) : resolve()));
  } };
}

test('HR-CJ-09 emits one declared tool and finishes only after its correlated result', async () => {
  const f = await fixture();
  try {
    const before = await f.upstream.checkpoint(f.scenario);
    const response = await f.send();
    expect(response.status).toBe(200);
    const result = await response.json();
    expect(result.choices[0].finish_reason).toBe('tool_calls');
    const message = result.choices[0].message;
    expect(message.content).toBeNull();
    expect(message.tool_calls).toEqual([{ id: `call_${f.scenario}`, type: 'function',
      function: { name: 'fixture_probe', arguments: '{"marker":"private-marker"}' } }]);
    const done = await f.send({ messages: [{ role: 'user', content: 'run the probe' }, message,
      { role: 'tool', tool_call_id: message.tool_calls[0].id, content: 'observed' }] });
    const final = await done.json();
    expect(final.choices[0].finish_reason).toBe('stop');
    expect(final.choices[0].message).not.toHaveProperty('tool_calls');
    expect(await f.upstream.dispatchSince(before, 2)).toMatchObject({ passed: true, count: 2 });
  } finally { await f.close(); }
});

test('HR-CJ-09 streams reconstruct the same call identity name arguments and finish reason', async () => {
  const f = await fixture();
  try {
    const response = await f.send({ stream: true });
    const raw = await response.text();
    expect(response.status).toBe(200);
    expect(response.headers.get('content-type')).toBe('text/event-stream');
    const frames = raw.split('\n\n').filter(s => s.startsWith('data: ') && s !== 'data: [DONE]')
      .map(s => JSON.parse(s.slice(6)));
    const calls = frames.flatMap(frame => frame.choices.flatMap((choice: { delta: { tool_calls?: unknown[] } }) => choice.delta.tool_calls ?? []));
    expect(calls).toEqual([{ index: 0, id: `call_${f.scenario}`, type: 'function',
      function: { name: 'fixture_probe', arguments: '{"marker":"private-marker"}' } }]);
    expect(frames.flatMap(frame => frame.choices).map(choice => choice.finish_reason)).toContain('tool_calls');
    expect(raw.endsWith('data: [DONE]\n\n')).toBe(true);
  } finally { await f.close(); }
});

test('HR-CJ-09 refuses undeclared tools and mismatched results without inventing an execution', async () => {
  const f = await fixture();
  try {
    expect((await f.send({ tools: [] })).status).toBe(400);
    expect((await f.send({ tool_choice: 'none' })).status).toBe(400);
    expect((await f.send({ messages: [{ role: 'tool', tool_call_id: 'unrelated', content: 'fake' }] })).status).toBe(400);
    expect(() => f.upstream.baseUrl('bad', { toolCall: { name: '../bad', arguments: {} } } as MockScenario)).toThrow();
    expect(() => f.upstream.baseUrl('bad', { toolCall: { name: 'fixture_probe', arguments: { marker: 'x'.repeat(4097) } } } as MockScenario)).toThrow();
  } finally { await f.close(); }
});
