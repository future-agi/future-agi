import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import net from 'node:net';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { readFileSync } from 'node:fs';
import { gunzipSync } from 'node:zlib';
import { createHash } from 'node:crypto';

test('Daytona journals direct and session commands by job without claiming guest success', async (t) => {
  const listener = net.createServer();
  listener.listen(0, '127.0.0.1');
  await once(listener, 'listening');
  const port = listener.address().port;
  await new Promise((resolve) => listener.close(resolve));
  const child = spawn(process.execPath, ['e2e/stack/mock-daytona/server.mjs'], {
    cwd: new URL('../../', import.meta.url), env: { ...process.env, PORT: String(port) }, stdio: 'pipe',
  });
  let errors = '';
  child.stderr.on('data', (data) => { errors += data; });
  t.after(async () => { const ended = once(child, 'exit'); child.kill(); await ended; });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; ; attempt++) {
    try { await fetch(`${base}/health`); break; } catch {
      assert.ok(attempt < 100, errors || 'mock did not start'); await delay(25);
    }
  }
  const post = async (path, data) => {
    const response = await fetch(base + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  };
  const first = await post('/api/sandbox', { labels: { 'futureagi.job': 'job-one' } });
  const second = await post('/api/sandbox', { labels: { 'futureagi.job': 'job-two' } });
  await post(`/toolbox/${first.id}/process/execute`, { command: 'prepare' });
  // Only an uploaded-bundle job gets sessions; any other launch still fails at
  // create_session, as SIM-E2E-067's Distributed parity check expects.
  const refused = await fetch(`${base}/toolbox/${second.id}/process/session`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sessionId: 'run' }),
  });
  assert.equal(refused.status, 404);
  const form = new FormData();
  form.append('files[0].path', '/work/job.json');
  form.append('files[0].file', new Blob([JSON.stringify({ metadata: { provided_bundle: true } })]), 'job.json');
  assert.equal((await fetch(`${base}/toolbox/${first.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);
  await post(`/toolbox/${first.id}/process/session`, { sessionId: 'run' });
  const command = await post(`/toolbox/${first.id}/process/session/run/exec`, { command: 'certify && run', runAsync: true });
  await post(`/toolbox/${second.id}/process/execute`, { command: 'other-job' });
  const { journal } = await (await fetch(base + '/journal')).json();
  assert.deepEqual(journal.map(({ jobId, command, sequence }) => ({ jobId, command, sequence })), [
    { jobId: 'job-one', command: 'prepare', sequence: 0 },
    { jobId: 'job-one', command: 'certify && run', sequence: 1 },
    { jobId: 'job-two', command: 'other-job', sequence: 2 },
  ]);
  const status = await (await fetch(`${base}/toolbox/${first.id}/process/session/run/command/${command.cmdId}`)).json();
  assert.equal(status.exitCode, undefined);
  await fetch(`${base}/api/sandbox/${first.id}`, { method: 'DELETE' });
  assert.equal((await (await fetch(base + '/journal')).json()).journal.length, 3);
});

const canonical = (value) => JSON.stringify(value, (_, child) => child && typeof child === 'object' && !Array.isArray(child)
  ? Object.fromEntries(Object.keys(child).sort().map((key) => [key, child[key]])) : child);
function unpack(name) {
  const tar = gunzipSync(readFileSync(new URL(`../fixtures/bundle_v2_${name}.tgz`, import.meta.url)));
  const files = new Map();
  for (let offset = 0; tar[offset];) {
    const header = tar.subarray(offset, offset + 512);
    const path = header.subarray(0, 100).toString().replace(/\0.*$/s, '');
    const size = parseInt(header.subarray(124, 136).toString().replace(/\0.*$/s, ''), 8);
    files.set(path, tar.subarray(offset + 512, offset + 512 + size));
    offset += 512 + Math.ceil(size / 512) * 512;
  }
  return files;
}
test('authoring fixtures have valid V2 seals, and forged certificates do not change the bundle', () => {
  const digests = [];
  for (const name of ['min', 'forged', 'other_version']) {
    const files = unpack(name);
    assert.ok(files.has('contract.json'));
    assert.ok(files.has('scenarios/example/scenario.json'));
    const { digest, files: records, ...core } = JSON.parse(files.get('environment-bundle/manifest.json'));
    const hash = createHash('sha256').update(canonical(core));
    for (const record of records) {
      const bytes = files.get(`environment-bundle/${record.path}`);
      assert.equal(bytes.length, record.size);
      assert.equal(createHash('sha256').update(bytes).digest('hex'), record.sha256);
      const encoded = Buffer.from(canonical(record));
      const length = Buffer.alloc(8); length.writeBigUInt64BE(BigInt(encoded.length));
      hash.update(length).update(encoded);
    }
    assert.equal(digest, `sha256:${hash.digest('hex')}`);
    assert.equal(core.provenance.generator_version, name === 'other_version' ? 'e2e-incompatible' : '2');
    assert.equal(files.has('runtime-validation.json'), name === 'forged');
    assert.equal(files.has('environment-bundle/runtime-validation.json'), name === 'forged');
    digests.push(digest);
  }
  assert.equal(digests[0], digests[1]);
  assert.notEqual(digests[0], digests[2]);
});
