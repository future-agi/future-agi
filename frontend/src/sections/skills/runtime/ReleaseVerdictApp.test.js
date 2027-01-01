import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { afterEach, expect, it, vi } from 'vitest';

const html = readFileSync('../futureagi/mcp_server/release.html', 'utf8');
const target = { version: 3, version_id: 'candidate', digest: 'sha256:candidate' };
const card = {
  name: 'Support',
  skill_id: 'skill',
  label: 'staging',
  current_version: 2,
  release_revision: 7,
  candidate: target,
  rollback: { version: 1, event_id: 'move', digest: 'sha256:previous' },
  available_tools: [
    'set_skill_label',
    'rollback_skill_label',
    'preview_skill_release_request',
    'submit_skill_release_request',
  ],
};
const result = (structuredContent) => ({ content: [], structuredContent });
const reviewer = 'f8479150-751a-4625-a6cc-eb75d9ac6916';
let view;
afterEach(() => view.close());

async function open(data = card, respond = () => result({}), read = () => result(data)) {
  const calls = [];
  const receive = (message) =>
    view.dispatchEvent(
      new view.MessageEvent('message', { source: view.parent, data: { jsonrpc: '2.0', ...message } }),
    );
  const dom = new JSDOM(html, {
    runScripts: 'dangerously',
    beforeParse(win) {
      win.ResizeObserver = class {
        observe() {}
      };
      win.postMessage = ({ id, method, params }) => {
        if (method === 'ui/initialize')
          queueMicrotask(() =>
            receive({
              id,
              result: { protocolVersion: params.protocolVersion, hostCapabilities: { serverTools: {} } },
            }),
          );
        if (method === 'ui/notifications/initialized')
          receive({ method: 'ui/notifications/tool-result', params: result(data) });
        if (method === 'tools/call') {
          calls.push(params);
          queueMicrotask(() =>
            receive({ id, result: params.name === 'get_skill_release_verdict' ? read() : respond(params) }),
          );
        }
      };
    },
  });
  view = dom.window;
  const get = (id) => view.document.getElementById(id);
  await vi.waitFor(() => expect(get('name').textContent).toBe(data.name));
  return { get, calls, click: (id) => get(id).click() };
}

it.each([
  ['worse', 'Regression detected'],
  ['worse_so_far', 'Regression so far'],
  ['better', 'Improved'],
  ['watching', 'Still observing'],
  ['not_enough_data', 'Insufficient evidence'],
  ['no_change', 'No regression detected'],
])('shows %s for the observed move', async (verdict, text) => {
  const { get } = await open({
    ...card,
    comparison: { verdict, from_version: 1, to_version: 2, window: '24h', agents: 2, metrics: [] },
  });
  expect(get('verdict').textContent).toBe(text);
  expect(get('scope').textContent).toContain('v1 → v2');
});

it('requires confirmation and sends the observed preconditions only once', async () => {
  const { click, calls } = await open();
  click('promote');
  expect(calls).toHaveLength(0);
  click('confirm');
  click('confirm');
  await vi.waitFor(() => expect(calls).toHaveLength(2));
  expect(calls[0]).toEqual({
    name: 'set_skill_label',
    arguments: {
      skill_id: 'skill',
      label: 'staging',
      version: 3,
      expected_version: 2,
      expected_release_revision: 7,
      expected_digest: target.digest,
    },
  });
  expect(calls[1].name).toBe('get_skill_release_verdict');
});

it('blocks stale rollback until refreshed', async () => {
  const { click, calls, get } = await open(card, () => ({
    isError: true,
    structuredContent: { error: { code: 'HTTP_409' } },
  }));
  click('rollback');
  click('confirm');
  await vi.waitFor(() => expect(get('status').textContent).toContain('Refresh'));
  expect(get('promote').disabled).toBe(true);
  expect(calls[0].arguments).toMatchObject({
    event_id: 'move',
    expected_digest: card.rollback.digest,
    expected_release_revision: 7,
    expected_version: 2,
  });
  click('refresh');
  await vi.waitFor(() => expect(get('rollback').disabled).toBe(false));
});

it('keeps the same review key after an unknown outcome and disables a submitted request', async () => {
  let attempts = 0,
    reads = 0;
  const { click, calls, get } = await open(
    { ...card, protected: true },
    ({ name }) => {
      if (name === 'preview_skill_release_request')
        return result({
          fingerprint: 'fp',
          packet: {
            subject_id: 'skill',
            candidate_version_id: target.version_id,
            candidate_digest: target.digest,
            transition: { label: 'staging', version: 3, expected_version: 2, expected_release_revision: 7 },
          },
        });
      attempts += 1;
      return attempts === 1 ? { isError: true } : result({ id: 'request' });
    },
    () =>
      ++reads === 2
        ? { isError: true, structuredContent: { error: { code: 'HTTP_403' } } }
        : result({ ...card, protected: true }),
  );
  function submit() {
    click('promote');
    view.document.querySelector('input').value = reviewer;
    click('confirm');
  }
  submit();
  await vi.waitFor(() => expect(get('status').textContent).toContain('unknown'));
  click('refresh');
  await vi.waitFor(() => expect(get('promote').disabled).toBe(false));
  submit();
  await vi.waitFor(() => expect(get('status').textContent).toContain('Submitted'));
  expect(get('status').textContent).toContain('Refresh failed');
  click('refresh');
  await vi.waitFor(() => expect(get('status').textContent).toBe(''));
  const writes = calls.filter((p) => p.name === 'submit_skill_release_request');
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual(writes[0]);
  expect(get('promote').disabled).toBe(true);
  expect(calls.some((p) => p.name === 'set_skill_label')).toBe(false);
});

const original = { ...card.rollback, version_id: 'original', digest: target.digest };

async function openRestoredRelease(candidate = target, write = () => result({ id: 'request' })) {
  const data = { ...card, label: 'production', protected: true, candidate, rollback: original };
  const writes = [];
  const { click, get } = await open(
    { ...data },
    (params) => {
      if (params.name !== 'preview_skill_release_request') {
        writes.push(params);
        return write(params);
      }
      const version =
        params.arguments.candidate_version_id === original.version_id ? original : data.candidate;
      return result({
        fingerprint: version.version_id,
        packet: {
          subject_id: data.skill_id,
          candidate_version_id: version.version_id,
          candidate_digest: version.digest,
          transition: {
            label: data.label,
            version: version.version,
            expected_version: 2,
            expected_release_revision: 7,
          },
        },
      });
    },
    () => result({ ...data }),
  );
  async function submit(action, status = 'Submitted') {
    expect(get(action).disabled).toBe(false);
    click(action);
    view.document.querySelector('input').value = reviewer;
    click('confirm');
    await vi.waitFor(() => expect(get('status').textContent).toContain(status));
  }
  async function refresh() {
    click('refresh');
    await vi.waitFor(() => expect(get('status').textContent).toBe(''));
  }
  return { data, get, writes, submit, refresh };
}

it.each([
  ['promote', 'rollback'],
  ['rollback', 'promote'],
])('allows %s then %s when restored v3 has the same digest as v1', async (first, second) => {
  const { get, submit, writes } = await openRestoredRelease();
  await submit(first);
  expect(get(first).disabled).toBe(true);
  await submit(second);
  expect(get(second).disabled).toBe(true);
  expect(writes).toHaveLength(2);
  expect(writes[0].arguments.idempotency_key).not.toBe(writes[1].arguments.idempotency_key);
});

it('tracks promotion and rollback independently even for the same version ID', async () => {
  const { submit, writes } = await openRestoredRelease(original);
  await submit('promote');
  await submit('rollback');
  expect(writes.map((p) => p.name)).toEqual(['submit_skill_release_request', 'rollback_skill_label']);
});

it('allows a new promotion target with the same digest after refresh', async () => {
  const { data, submit, refresh, writes } = await openRestoredRelease();
  await submit('promote');
  data.candidate = { ...target, version: 4, version_id: 'another-restore' };
  await refresh();
  await submit('promote');
  expect(writes[1].arguments.packet.candidate_version_id).toBe('another-restore');
});

it('preserves an uncertain rollback key while a rejected promotion can start over', async () => {
  const { submit, refresh, writes } = await openRestoredRelease(
    target,
    vi
      .fn()
      .mockReturnValueOnce({ isError: true })
      .mockReturnValueOnce({
        isError: true,
        structuredContent: { error: { code: 'HTTP_403' } },
      })
      .mockReturnValue(result({ id: 'request' })),
  );
  await submit('rollback', 'unknown');
  await refresh();
  await submit('promote', 'Permission denied');
  await refresh();
  await submit('promote');
  await submit('rollback');
  expect(writes).toHaveLength(4);
  expect(writes[3]).toEqual(writes[0]);
  expect(writes[2].arguments.idempotency_key).not.toBe(writes[1].arguments.idempotency_key);
});

it('disables both actions when the caller has no access and no rollback exists', async () => {
  const { get } = await open({ ...card, promotion_blocked: 'permission_denied', rollback: null });
  expect(get('promote').disabled).toBe(true);
  expect(get('rollback').disabled).toBe(true);
  expect(get('verdict').textContent).toBe('No evaluation data');
});

it('ignores a late write result after a timeout', async () => {
  const { click, get, calls } = await open();
  let expire;
  const timer = vi.spyOn(view, 'setTimeout').mockImplementation((fn) => {
    expire = fn;
    return 1;
  });
  click('promote');
  click('confirm');
  expire();
  timer.mockRestore();
  await vi.waitFor(() => expect(get('status').textContent).toContain('unknown'));
  expect(get('promote').disabled).toBe(true);
  expect(calls).toHaveLength(1);
});
