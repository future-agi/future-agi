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

test('Daytona serves guest_files capped_file_head commands over process/execute', async (t) => {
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
  const cappedReadCmd = (quotedPath, limit) => (
    `test -f ${quotedPath} || { test -e ${quotedPath} || test -L ${quotedPath} || { `
    + `d=/work/reading; while ! test -e "$d" && ! test -L "$d"; do d=$(dirname "$d"); done; `
    + `test -d "$d" && test -x "$d" && { e=$(LC_ALL=C ls -d -- ${quotedPath} 2>&1 >/dev/null); `
    + `case "$e" in *': No such file or directory') echo futureagi-path-absent; exit 1;; esac; }}; }; exit 2; }; `
    + `t=$(mktemp) || exit 2; head -c ${limit + 1} ${quotedPath} >"$t" 2>/dev/null; s=$?; `
    + `wc -c <"$t"; base64 <"$t"; b=$?; rm -f "$t"; test "$s" -eq 0 && test "$b" -eq 0 || exit 2`
  );
  const box = await post('/api/sandbox', { labels: { 'futureagi.job': 'job-read' } });

  // Present fixture file returns exact byte count + base64 body.
  const scanRes = await post(`/toolbox/${box.id}/process/execute`, {
    command: cappedReadCmd('/work/reading/agents.json', 262144),
  });
  assert.equal(scanRes.exitCode, 0);
  const [scanCount, ...scanB64] = scanRes.result.split('\n');
  assert.match(scanCount, /^[0-9]+$/);
  const scanBody = Buffer.from(scanB64.join(''), 'base64');
  assert.equal(scanBody.length, Number(scanCount));
  assert.equal(JSON.parse(scanBody.toString('utf8')).status, 'found');

  // Limit + 1 truncation lets guest_files detect files larger than the cap.
  const truncatedRes = await post(`/toolbox/${box.id}/process/execute`, {
    command: cappedReadCmd('/work/reading/agents.json', 4),
  });
  assert.equal(truncatedRes.exitCode, 0);
  const [truncCount, ...truncB64] = truncatedRes.result.split('\n');
  assert.equal(Number(truncCount), 5);
  assert.equal(Buffer.from(truncB64.join(''), 'base64').length, 5);

  // Uploaded command id file is returned via capped_file_head as well.
  const form = new FormData();
  form.append('files[0].path', '/run/futureagi/entrypoint-command-id');
  form.append('files[0].file', new Blob(['cmd-12345']), 'entrypoint-command-id');
  assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);
  const cmdIdRes = await post(`/toolbox/${box.id}/process/execute`, {
    command: cappedReadCmd('/run/futureagi/entrypoint-command-id', 1024),
  });
  assert.equal(cmdIdRes.exitCode, 0);
  const [cmdCount, ...cmdB64] = cmdIdRes.result.split('\n');
  assert.equal(Number(cmdCount), 9);
  assert.equal(Buffer.from(cmdB64.join(''), 'base64').toString('utf8'), 'cmd-12345');

  // Absent file reports the exact PROBE_ABSENT sentinel with exit code 1.
  const missingRes = await post(`/toolbox/${box.id}/process/execute`, {
    command: cappedReadCmd('/work/reading/failure.json', 65536),
  });
  assert.equal(missingRes.exitCode, 1);
  assert.equal(missingRes.result.trim(), 'futureagi-path-absent');

  // Single-quoted path with spaces and escaped quotes is unquoted cleanly.
  const quotedMissingRes = await post(`/toolbox/${box.id}/process/execute`, {
    command: cappedReadCmd("'/work/reading/no such '\"'\"'file.json'", 65536),
  });
  assert.equal(quotedMissingRes.exitCode, 1);
  assert.equal(quotedMissingRes.result.trim(), 'futureagi-path-absent');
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

test('a reading session makes one model call on the run token it was handed, and journals no token', async (t) => {
  const seen = [];
  const platform = (await import('node:http')).createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    seen.push({ path: req.url, auth: req.headers.authorization, body: JSON.parse(body) });
    res.writeHead(seen.length === 1 ? 200 : 401, { 'content-type': 'application/json' });
    res.end(JSON.stringify(seen.length === 1 ? { content: [{ type: 'text', text: 'ok' }] } : { error: 'authentication_invalid' }));
  });
  platform.listen(0, '127.0.0.1');
  await once(platform, 'listening');
  t.after(() => platform.close());
  const listener = net.createServer();
  listener.listen(0, '127.0.0.1');
  await once(listener, 'listening');
  const port = listener.address().port;
  await new Promise((resolve) => listener.close(resolve));
  const child = spawn(process.execPath, ['e2e/stack/mock-daytona/server.mjs'], {
    cwd: new URL('../../', import.meta.url), stdio: 'pipe',
    env: { ...process.env, PORT: String(port), PLATFORM_URL: `http://127.0.0.1:${platform.address().port}` },
  });
  t.after(async () => { const ended = once(child, 'exit'); child.kill(); await ended; });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; ; attempt++) {
    try { await fetch(`${base}/health`); break; } catch { assert.ok(attempt < 100, 'mock did not start'); await delay(25); }
  }
  const post = async (path, data) => (await fetch(base + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) })).json();
  const box = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-one' } });
  // The run-token prefix on a value that was never issued.
  const runToken = 'fagi_ep_rd_never-issued';
  const form = new FormData();
  form.append('files[0].path', '/run/futureagi/simulator-secrets.json');
  form.append('files[0].file', new Blob([JSON.stringify({
    AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    AGENTCC_API_KEY: runToken, ALK_HARNESS_MODEL: 'claude-fixture',
  })]), 'simulator-secrets.json');
  await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form });
  await post(`/toolbox/${box.id}/process/session`, { sessionId: 'agent-reading' });
  await post(`/toolbox/${box.id}/process/session/agent-reading/exec`, { command: 'read' });
  await post(`/toolbox/${box.id}/process/session/agent-reading/exec`, { command: 'read again' });
  assert.equal(seen.length, 1);
  assert.equal(seen[0].path, '/simulate/api/agent-reading-model/v1/messages');
  assert.equal(seen[0].auth, `Bearer ${runToken}`);
  assert.equal(seen[0].body.model, 'claude-fixture');
  const { modelCalls } = await (await fetch(`${base}/model-calls`)).json();
  assert.deepEqual(modelCalls.map(({ sandboxId, labels, keyKind, status }) => ({ sandboxId, labels, keyKind, status })),
    [{ sandboxId: box.id, labels: { 'futureagi.agent_scan': 'scan-one' }, keyKind: 'run-token', status: 200 }]);
  const replay = await post('/model-calls/replay', { sandboxId: box.id });
  assert.equal(replay.status, 401);
  // Non-scale E2E tests (reading-model-token) replay after DELETE /api/sandbox/:id.
  await fetch(`${base}/api/sandbox/${box.id}`, { method: 'DELETE' });
  const replayAfterDelete = await post('/model-calls/replay', { sandboxId: box.id });
  assert.equal(replayAfterDelete.status, 401);
  const served = JSON.stringify([modelCalls, (await (await fetch(`${base}/journal`)).json()), replay]);
  assert.ok(!served.includes(runToken), 'the run token is never served back');
});

test('Daytona serves environment_sources prepare and accept operations over process/execute', async (t) => {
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
    const response = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  };
  const readHead = async (sandboxId, filePath) => {
    const cmd = `test -f '${filePath}' || { echo futureagi-path-absent; exit 1;; }; head -c 1048576 '${filePath}' >"$t"`;
    return post(`/toolbox/${sandboxId}/process/execute`, { command: cmd });
  };

  const box = await post('/api/sandbox', { labels: { 'futureagi.environment-sources': '1' } });
  const policyText = 'Always verify customer identity before issuing refunds over 25 dollars.';
  const policyBytes = Buffer.from(policyText, 'utf8');
  const expectedSha = 'sha256:' + createHash('sha256').update(policyBytes).digest('hex');
  const destinationSchema = { origin: 'simulation', fields: [{ name: 'amount', type: 'number' }] };

  const prepareForm = new FormData();
  prepareForm.append('files[0].path', '/work/source-request.json');
  prepareForm.append('files[0].file', new Blob([JSON.stringify({
    version: 'environment-sources.request.v1',
    operation: 'prepare',
    sources: [{
      source_id: 'src-policy-1',
      filename: 'refund-policy.txt',
      media_type: 'text/plain',
      role: 'policy',
      content_base64: policyBytes.toString('base64'),
    }],
    destination_schema: destinationSchema,
  })]), 'source-request.json');
  assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: prepareForm })).status, 200);

  const runPrepare = await post(`/toolbox/${box.id}/process/execute`, {
    command: 'timeout --kill-after=10 180 python -m fi.alk.studio.environment_sources /work/source-request.json > /work/source-response.json',
  });
  assert.equal(runPrepare.exitCode, 0);

  const prepareHead = await readHead(box.id, '/work/source-response.json');
  assert.equal(prepareHead.exitCode, 0);
  const prepareJson = JSON.parse(Buffer.from(prepareHead.result.split('\n')[1], 'base64').toString('utf8'));
  assert.equal(prepareJson.version, 'environment-sources.response.v1');
  assert.equal(prepareJson.ok, true);
  assert.equal(prepareJson.operation, 'prepare');
  assert.equal(prepareJson.result.draft.sources.length, 1);
  assert.equal(prepareJson.result.draft.sources[0].pin.source_id, 'src-policy-1');
  assert.equal(prepareJson.result.draft.sources[0].pin.source_sha256, expectedSha);
  assert.equal(prepareJson.result.draft.sources[0].statements[0].text, policyText);

  const acceptUpload = await fetch(`${base}/toolbox/${box.id}/files/upload?path=/work/source-request.json`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      version: 'environment-sources.request.v1',
      operation: 'accept',
      draft: prepareJson.result.draft,
      review: { expected_draft_digest: prepareJson.result.draft.draft_digest },
      reviewer_id: 'user-1',
    }),
  });
  assert.equal(acceptUpload.status, 200);

  const runAccept = await post(`/toolbox/${box.id}/process/execute`, {
    command: 'timeout --kill-after=10 180 python -m fi.alk.studio.environment_sources /work/source-request.json > /work/source-response.json',
  });
  assert.equal(runAccept.exitCode, 0);

  const acceptHead = await readHead(box.id, '/work/source-response.json');
  assert.equal(acceptHead.exitCode, 0);
  const acceptJson = JSON.parse(Buffer.from(acceptHead.result.split('\n')[1], 'base64').toString('utf8'));
  assert.equal(acceptJson.version, 'environment-sources.response.v1');
  assert.equal(acceptJson.ok, true);
  assert.equal(acceptJson.operation, 'accept');
  assert.equal(acceptJson.result.snapshot.data.sources[0].pin.source_sha256, expectedSha);
  assert.equal(
    acceptJson.result.snapshot.data.simulation_schema_digest,
    'sha256:' + createHash('sha256').update(canonical(destinationSchema)).digest('hex'),
  );
  assert.deepEqual(acceptJson.result.compiled.evaluator_inputs.references, [{
    source_id: 'src-policy-1',
    documents: [policyText],
  }]);

  // Unknown operations must clear any prior response rather than serving stale output.
  await fetch(`${base}/toolbox/${box.id}/files/upload?path=/work/source-request.json`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ version: 'environment-sources.request.v1', operation: 'unsupported' }),
  });
  await post(`/toolbox/${box.id}/process/execute`, {
    command: 'python -m fi.alk.studio.environment_sources /work/source-request.json > /work/source-response.json',
  });
  const missingHead = await readHead(box.id, '/work/source-response.json');
  assert.equal(missingHead.exitCode, 1);
  assert.match(missingHead.result, /futureagi-path-absent/);
});

test('Daytona /reading-hold keeps only the named version reading command in flight until released', async (t) => {
  const { base } = await startMockDaytona(t);
  const post = async (path, data) => {
    const response = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  };

  assert.deepEqual(await post('/reading-hold', { versionId: 'ver-held' }), { held: true, versionId: 'ver-held' });

  const heldBox = await post('/api/sandbox', { labels: { 'futureagi.agent_version': 'ver-held' } });
  const freeBox = await post('/api/sandbox', { labels: { 'futureagi.agent_version': 'ver-free' } });
  for (const box of [heldBox, freeBox]) {
    await post(`/toolbox/${box.id}/process/session`, { sessionId: 'agent-reading' });
  }
  const heldCmd = await post(`/toolbox/${heldBox.id}/process/session/agent-reading/exec`, { command: 'read' });
  const freeCmd = await post(`/toolbox/${freeBox.id}/process/session/agent-reading/exec`, { command: 'read' });

  const freeStatus = await (await fetch(`${base}/toolbox/${freeBox.id}/process/session/agent-reading/command/${freeCmd.cmdId}`)).json();
  assert.equal(freeStatus.exitCode, 0);

  const stillHeld = await (await fetch(`${base}/toolbox/${heldBox.id}/process/session/agent-reading/command/${heldCmd.cmdId}`)).json();
  assert.equal(stillHeld.exitCode, undefined);

  const released = await fetch(`${base}/reading-hold`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ versionId: 'ver-held' }),
  });
  assert.equal(released.status, 200);
  assert.deepEqual(await released.json(), { held: false, versionId: 'ver-held' });

  const doneStatus = await (await fetch(`${base}/toolbox/${heldBox.id}/process/session/agent-reading/command/${heldCmd.cmdId}`)).json();
  assert.equal(doneStatus.exitCode, 0);
});

async function freePort() {
  const listener = net.createServer();
  listener.listen(0, '127.0.0.1');
  await once(listener, 'listening');
  const { port } = listener.address();
  await new Promise((resolve) => listener.close(resolve));
  return port;
}

async function startMockDaytona(t, extraEnv = {}) {
  const port = await freePort();
  const child = spawn(process.execPath, ['e2e/stack/mock-daytona/server.mjs'], {
    cwd: new URL('../../', import.meta.url),
    env: { ...process.env, PORT: String(port), ...extraEnv },
    stdio: 'pipe',
  });
  let errors = '';
  child.stderr.on('data', (data) => { errors += data; });
  t.after(async () => { const ended = once(child, 'exit'); child.kill(); await ended; });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; ; attempt++) {
    try { await fetch(`${base}/health`); break; } catch {
      assert.ok(attempt < 100, errors || 'mock did not start');
      await delay(25);
    }
  }
  return { base, port };
}

test('Daytona scale mode exposes /_debug/sandboxes tracking active sandboxes across create and delete', async (t) => {
  const { base } = await startMockDaytona(t, { MOCK_DAYTONA_SCALE_MODE: '1' });
  const initial = await (await fetch(`${base}/_debug/sandboxes`)).json();
  assert.deepEqual(initial, { count: 0, sandboxes: [] });

  const one = await (await fetch(`${base}/api/sandbox`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ labels: {} }),
  })).json();
  const two = await (await fetch(`${base}/api/sandbox`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ labels: {} }),
  })).json();

  const active = await (await fetch(`${base}/_debug/sandboxes`)).json();
  assert.equal(active.count, 2);
  assert.deepEqual(new Set(active.sandboxes), new Set([one.id, two.id]));

  await fetch(`${base}/api/sandbox/${one.id}`, { method: 'DELETE' });
  const afterOne = await (await fetch(`${base}/_debug/sandboxes`)).json();
  assert.deepEqual(afterOne, { count: 1, sandboxes: [two.id] });

  await fetch(`${base}/api/sandbox/${two.id}`, { method: 'DELETE' });
  const afterAll = await (await fetch(`${base}/_debug/sandboxes`)).json();
  assert.deepEqual(afterAll, { count: 0, sandboxes: [] });
});

test('Daytona scale mode posts fenced events, artifacts, receipts and manifest to PLATFORM_URL after boot delay', async (t) => {
  const received = { events: [], artifacts: [], results: [], manifests: [] };
  const http = await import('node:http');
  const platform = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const raw = Buffer.concat(chunks);
    const entry = {
      method: req.method,
      path: req.url,
      auth: req.headers.authorization,
      fence: req.headers['x-harness-fence'],
      headers: req.headers,
      body: req.method === 'PUT' ? raw : JSON.parse(raw.toString('utf8') || '{}'),
    };
    if (req.url.endsWith('/events/')) received.events.push(entry);
    else if (req.url.endsWith('/results/')) received.results.push(entry);
    else if (req.url.endsWith('/artifacts/manifest/')) received.manifests.push(entry);
    else if (req.url.includes('/artifacts/')) received.artifacts.push(entry);
    res.writeHead(req.method === 'PUT' ? 201 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ accepted: true, duplicate: false }));
  });
  platform.listen(0, '127.0.0.1');
  await once(platform, 'listening');
  t.after(() => platform.close());

  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_BOOT_MIN_MS: '30',
    MOCK_DAYTONA_BOOT_MAX_MS: '60',
    MOCK_DAYTONA_SEED: 'scale-j1-seed',
    PLATFORM_URL: `http://127.0.0.1:${platform.address().port}`,
  });

  const post = async (path, data) => {
    const response = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  };

  const box = await post('/api/sandbox', { labels: { 'futureagi.job': '11111111-1111-4111-8111-111111111111' } });
  const jobId = '11111111-1111-4111-8111-111111111111';
  const attemptId = '22222222-2222-4222-8222-222222222222';
  const scenarioId = '33333333-3333-4333-8333-333333333333';
  const capToken = 'scale-cap-token-never-leaked';
  const capFence = 'scale-cap-fence-1';

  const form = new FormData();
  form.append('files[0].path', '/work/job.json');
  form.append('files[0].file', new Blob([JSON.stringify({
    job_id: jobId,
    artifact_level: 'traces',
    metadata: { provided_bundle: true },
    scenarios: [{ scenario_key: 'sc-1', scenario_id: scenarioId }],
  })]), 'job.json');
  form.append('files[1].path', '/run/futureagi/capabilities.json');
  form.append('files[1].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.attempt-capability.v1',
    job_id: jobId,
    attempt_id: attemptId,
    attempt_number: 1,
    fence: capFence,
    token: capToken,
    endpoints: {
      events: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/events/`,
      results: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/results/`,
      artifacts: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/artifacts/`,
    },
  })]), 'capabilities.json');
  assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);

  await post(`/toolbox/${box.id}/process/session`, { sessionId: 'alk-harness' });
  const startedAt = Date.now();
  const { cmdId } = await post(`/toolbox/${box.id}/process/session/alk-harness/exec`, {
    command: 'python -m fi.alk.harness.hosted_entrypoint /work/job.json',
    runAsync: true,
  });

  // Poll until the background guest lifecycle completes after the seeded boot delay.
  let cmdStatus;
  for (let i = 0; i < 80; i++) {
    cmdStatus = await (await fetch(`${base}/toolbox/${box.id}/process/session/alk-harness/command/${cmdId}`)).json();
    if (cmdStatus.exitCode !== undefined) break;
    await delay(25);
  }
  assert.equal(cmdStatus.exitCode, 0);
  assert.ok(Date.now() - startedAt >= 25, 'expected boot delay before completion');

  // Verify fenced callbacks, required manifest kinds, canonical digests, and token hygiene.
  const allEvents = received.events.flatMap((batch) => batch.body.events);
  assert.ok(allEvents.some((e) => e.type === 'stage_changed' && e.stage === 'running'));
  assert.ok(allEvents.some((e) => e.type === 'terminal' && e.stage === 'completed' && e.payload.stage === 'completed'));
  for (const batch of received.events) {
    assert.equal(batch.auth, `Bearer ${capToken}`);
    assert.equal(batch.fence, capFence);
    assert.equal(batch.body.schema_version, 'futureagi.harness-event.v1');
    for (const evt of batch.body.events) {
      assert.equal(evt.digest, 'sha256:' + createHash('sha256').update(canonical(evt.payload)).digest('hex'));
    }
  }
  assert.equal(received.results.length, 1);
  const receipt = received.results[0].body;
  assert.equal(receipt.schema_version, 'futureagi.harness-result.v1');
  assert.equal(receipt.scenario_key, 'sc-1');
  assert.equal(receipt.scenario_id, scenarioId);
  assert.equal(receipt.status, 'passed');
  const { digest: receiptDigest, ...receiptUnsigned } = receipt;
  assert.equal(receiptDigest, 'sha256:' + createHash('sha256').update(canonical(receiptUnsigned)).digest('hex'));

  const artifactKinds = new Set(received.artifacts.map((a) => a.headers['x-artifact-kind']));
  assert.ok(artifactKinds.has('build') && artifactKinds.has('result') && artifactKinds.has('log') && artifactKinds.has('transcript'));

  assert.equal(received.manifests.length, 1);
  const manifest = received.manifests[0].body;
  assert.equal(manifest.schema_version, 'futureagi.harness-manifest.v1');
  assert.equal(manifest.complete, true);
  const { digest: manifestDigest, ...manifestUnsigned } = manifest;
  assert.equal(manifestDigest, 'sha256:' + createHash('sha256').update(canonical(manifestUnsigned)).digest('hex'));
  const journalDump = JSON.stringify(await (await fetch(`${base}/journal`)).json());
  assert.ok(!journalDump.includes(capToken), 'capability token must never be journaled');
});

test('Daytona scale mode parses metadata.execution_manifest with execution_key precedence and chunks >100 events', async (t) => {
  const received = { events: [], results: [], manifests: [] };
  const http = await import('node:http');
  const platform = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const raw = Buffer.concat(chunks);
    const body = req.method === 'PUT' ? raw : JSON.parse(raw.toString('utf8') || '{}');
    if (req.url.endsWith('/events/')) {
      // Enforce real HarnessEventBatchSerializer max_length=100 contract.
      if (body.events.length > 100) {
        res.writeHead(400, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ detail: 'too many events in batch' }));
        return;
      }
      received.events.push(body);
    } else if (req.url.endsWith('/results/')) {
      received.results.push(body);
    } else if (req.url.endsWith('/artifacts/manifest/')) {
      received.manifests.push(body);
    }
    res.writeHead(req.method === 'PUT' ? 201 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ accepted: true }));
  });
  platform.listen(0, '127.0.0.1');
  await once(platform, 'listening');
  t.after(() => platform.close());

  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_BOOT_MIN_MS: '0',
    MOCK_DAYTONA_BOOT_MAX_MS: '0',
    PLATFORM_URL: `http://127.0.0.1:${platform.address().port}`,
  });

  const post = async (path, data) => (await fetch(base + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  })).json();

  const jobId = '44444444-4444-4444-8444-444444444444';
  const attemptId = '55555555-5555-4555-8555-555555555555';
  const scenarioId = '66666666-6666-4666-8666-666666666666';
  const executionManifest = Array.from({ length: 105 }, (_, i) => ({
    execution_key: `sc-shared#t${i}`,
    scenario_key: 'sc-shared',
    scenario_id: scenarioId,
    trial_index: i,
  }));

  const box = await post('/api/sandbox', { labels: { 'futureagi.job': jobId } });
  const form = new FormData();
  form.append('files[0].path', '/work/job.json');
  form.append('files[0].file', new Blob([JSON.stringify({
    job_id: jobId,
    artifact_level: 'metadata-only',
    metadata: { provided_bundle: true, execution_manifest: executionManifest },
  })]), 'job.json');
  form.append('files[1].path', '/run/futureagi/capabilities.json');
  form.append('files[1].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.attempt-capability.v1',
    job_id: jobId,
    attempt_id: attemptId,
    attempt_number: 1,
    fence: 'fence-manifest',
    token: 'tok-manifest',
    endpoints: {
      events: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/events/`,
      results: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/results/`,
      artifacts: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/artifacts/`,
    },
  })]), 'capabilities.json');
  assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);

  await post(`/toolbox/${box.id}/process/session`, { sessionId: 'alk-harness' });
  const { cmdId } = await post(`/toolbox/${box.id}/process/session/alk-harness/exec`, {
    command: 'python -m fi.alk.harness.hosted_entrypoint /work/job.json',
    runAsync: true,
  });
  let cmdStatus;
  for (let i = 0; i < 80; i++) {
    cmdStatus = await (await fetch(`${base}/toolbox/${box.id}/process/session/alk-harness/command/${cmdId}`)).json();
    if (cmdStatus.exitCode !== undefined) break;
    await delay(25);
  }
  assert.equal(cmdStatus.exitCode, 0);
  // 106 start events (1 stage_changed + 105 scenario_started) -> 2 batches (100 + 6), plus 1 terminal batch.
  assert.equal(received.events.length, 3);
  assert.equal(received.events[0].events.length, 100);
  assert.equal(received.events[1].events.length, 6);
  assert.equal(received.events[2].events.length, 1);
  assert.equal(received.results.length, 105);
  const receiptKeys = new Set(received.results.map((r) => r.scenario_key));
  assert.equal(receiptKeys.size, 105);
  assert.ok(receiptKeys.has('sc-shared#t0') && receiptKeys.has('sc-shared#t104'));
});

test('Daytona keeps signed-preview-url disabled outside scale mode', async (t) => {
  const { base } = await startMockDaytona(t);
  const box = await (await fetch(`${base}/api/sandbox`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ labels: {} }),
  })).json();
  const resp = await fetch(`${base}/api/sandbox/${box.id}/ports/8788/signed-preview-url`);
  assert.equal(resp.status, 404);
});

test('Daytona scale mode cancels pending timers and prunes sessions, uploads, and modelGrants on DELETE', async (t) => {
  const callbackPaths = [];
  const http = await import('node:http');
  const platform = http.createServer(async (req, res) => {
    for await (const _chunk of req) { /* drain */ }
    callbackPaths.push(req.url);
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ accepted: true }));
  });
  platform.listen(0, '127.0.0.1');
  await once(platform, 'listening');
  t.after(() => platform.close());

  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_BOOT_MIN_MS: '120',
    MOCK_DAYTONA_BOOT_MAX_MS: '120',
    PLATFORM_URL: `http://127.0.0.1:${platform.address().port}`,
  });
  const post = async (path, data) => (await fetch(base + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  })).json();

  const jobId = '77777777-7777-4777-8777-777777777777';
  const attemptId = '88888888-8888-4888-8888-888888888888';
  const box = await post('/api/sandbox', { labels: { 'futureagi.job': jobId } });

  const form = new FormData();
  form.append('files[0].path', '/run/futureagi/entrypoint-command-id');
  form.append('files[0].file', new Blob(['cmd-retained']), 'entrypoint-command-id');
  form.append('files[1].path', '/run/futureagi/simulator-secrets.json');
  form.append('files[1].file', new Blob([JSON.stringify({
    AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    AGENTCC_API_KEY: 'fagi_ep_rd_scale-prune',
    ALK_HARNESS_MODEL: 'claude-fixture',
  })]), 'simulator-secrets.json');
  form.append('files[2].path', '/work/job.json');
  form.append('files[2].file', new Blob([JSON.stringify({
    job_id: jobId,
    metadata: { provided_bundle: true, execution_manifest: [{ execution_key: 'k1', scenario_id: jobId }] },
  })]), 'job.json');
  form.append('files[3].path', '/run/futureagi/capabilities.json');
  form.append('files[3].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.attempt-capability.v1',
    job_id: jobId,
    attempt_id: attemptId,
    attempt_number: 1,
    fence: 'fence-cancel',
    token: 'tok-cancel',
    endpoints: {
      events: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/events/`,
      results: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/results/`,
      artifacts: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/artifacts/`,
    },
  })]), 'capabilities.json');
  assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);

  // Verify COMMAND_ID_FILE is present in uploads before DELETE.
  const headCmd = `test -f '/run/futureagi/entrypoint-command-id' || { echo futureagi-path-absent; exit 1;; }; head -c 1024 '/run/futureagi/entrypoint-command-id' >"$t"`;
  const headBefore = await post(`/toolbox/${box.id}/process/execute`, { command: headCmd });
  assert.equal(headBefore.exitCode, 0, 'COMMAND_ID_FILE must be stored in uploads before DELETE');

  // Start two delayed async execs on the same sandbox, then DELETE before boot delay elapses.
  await post(`/toolbox/${box.id}/process/session`, { sessionId: 'alk-harness' });
  await post(`/toolbox/${box.id}/process/session/alk-harness/exec`, { command: 'run-1', runAsync: true });
  await post(`/toolbox/${box.id}/process/session/alk-harness/exec`, { command: 'run-2', runAsync: true });
  assert.equal((await fetch(`${base}/api/sandbox/${box.id}`, { method: 'DELETE' })).status, 200);

  await delay(200);
  assert.deepEqual(callbackPaths, [], 'cancelled timers must emit zero post-delete callbacks');

  const sessionResp = await fetch(`${base}/toolbox/${box.id}/process/session/alk-harness`);
  assert.equal(sessionResp.status, 404, 'sessions must be pruned on DELETE');

  const headResp = await post(`/toolbox/${box.id}/process/execute`, { command: headCmd });
  assert.equal(headResp.exitCode, 1, 'uploads must be pruned on DELETE');

  const replayResp = await fetch(`${base}/model-calls/replay`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sandboxId: box.id }),
  });
  assert.equal(replayResp.status, 404, 'scale mode must prune modelGrants on DELETE');
});

test('Daytona scale mode serves signed preview URL and HTTPS ORS endpoints with X-Mock-Delay-Ms', async (t) => {
  const { execFileSync } = await import('node:child_process');
  const { mkdtempSync, rmSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { join } = await import('node:path');
  const https = await import('node:https');

  const tlsDir = mkdtempSync(join(tmpdir(), 'mock-daytona-tls-'));
  t.after(() => rmSync(tlsDir, { recursive: true, force: true }));
  const keyPath = join(tlsDir, 'server.key');
  const certPath = join(tlsDir, 'server.crt');
  execFileSync('openssl', [
    'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
    '-keyout', keyPath, '-out', certPath, '-days', '1',
    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
  ], { stdio: 'ignore' });

  const tlsPort = await freePort();
  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_TLS_PORT: String(tlsPort),
    MOCK_DAYTONA_TLS_CERT: certPath,
    MOCK_DAYTONA_TLS_KEY: keyPath,
    MOCK_DAYTONA_PREVIEW_ORIGIN: `https://127.0.0.1:${tlsPort}`,
    MOCK_DAYTONA_ORS_MIN_MS: '5',
    MOCK_DAYTONA_ORS_MAX_MS: '15',
    MOCK_DAYTONA_SEED: 'scale-j7-seed',
  });

  const ca = readFileSync(certPath);
  const httpsRequest = (method, targetUrl, headers = {}, body = null) => new Promise((resolve, reject) => {
    const req = https.request(targetUrl, { method, headers, ca }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({
        status: res.statusCode,
        headers: res.headers,
        text: Buffer.concat(chunks).toString('utf8'),
      }));
    });
    req.on('error', reject);
    if (body !== null) req.write(typeof body === 'string' ? body : JSON.stringify(body));
    req.end();
  });

  const box = await (await fetch(`${base}/api/sandbox`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ labels: { 'futureagi.rl_session': '1' } }),
  })).json();

  // Preview auth must fail closed (401) before rl-serve configures a token.
  const prePreviewResp = await fetch(`${base}/api/sandbox/${box.id}/ports/8788/signed-preview-url?expiresInSeconds=3600`);
  assert.equal(prePreviewResp.status, 200);
  const prePreview = await prePreviewResp.json();
  const unauthedBeforeServe = await httpsRequest('POST', `${prePreview.url}/rl/serve`, { 'Content-Type': 'application/json' }, {});
  assert.equal(unauthedBeforeServe.status, 401);

  // Start rl-serve session with shell-escaped single quote in token (matching Python shlex.quote).
  const rlToken = "rl-sandbox'secret-token";
  const quotedRlToken = "'rl-sandbox'\"'\"'secret-token'";
  assert.equal((await fetch(`${base}/toolbox/${box.id}/process/session`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sessionId: 'rl-serve' }),
  })).status, 200);
  assert.equal((await fetch(`${base}/toolbox/${box.id}/process/session/rl-serve/exec`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      command: `export ALK_SANDBOX_TOKEN=${quotedRlToken} ALK_SANDBOX_PORT=8788 && python -m fi.alk.harness.sandbox_server`,
      runAsync: true,
    }),
  })).status, 200);
  const journalAfterExec = JSON.stringify(await (await fetch(`${base}/journal`)).json());
  assert.ok(!journalAfterExec.includes('secret-token'), 'shell-escaped token must be fully redacted in journal');

  // Exact Daytona SDK 0.207.0 signed preview URL route and SignedPortPreviewUrl schema.
  const previewResp = await fetch(`${base}/api/sandbox/${box.id}/ports/8788/signed-preview-url?expiresInSeconds=3600`);
  assert.equal(previewResp.status, 200);
  const preview = await previewResp.json();
  assert.equal(preview.sandboxId, box.id);
  assert.equal(preview.port, 8788);
  assert.ok(typeof preview.token === 'string' && preview.token.length > 0);
  assert.equal(preview.url, `https://127.0.0.1:${tlsPort}/preview/${box.id}`);

  // Missing or wrong bearer token must return 401.
  assert.equal((await httpsRequest('POST', `${preview.url}/rl/serve`, { 'Content-Type': 'application/json' }, {})).status, 401);
  assert.equal((await httpsRequest('POST', `${preview.url}/rl/serve`, { Authorization: 'Bearer wrong', 'Content-Type': 'application/json' }, {})).status, 401);

  // 1. GET /health
  const health = await httpsRequest('GET', `${preview.url}/health`);
  assert.equal(health.status, 200);
  assert.equal(JSON.parse(health.text).isolation, 'per_user');

  const authHeaders = { Authorization: `Bearer ${rlToken}`, 'Content-Type': 'application/json' };
  // 2. POST /rl/serve
  const served = await httpsRequest('POST', `${preview.url}/rl/serve`, authHeaders, {
    environment: 'support-env',
    bundle_root: '/work/rl-sandbox/bundle',
    roster: { 'task-1': 'train', 'task-2': 'train' },
  });
  assert.equal(served.status, 200);
  assert.equal(JSON.parse(served.text).environment, 'support-env');

  // 3. POST /create_session -> SSE task_id
  const createdSession = await httpsRequest('POST', `${preview.url}/create_session`, authHeaders, {});
  assert.equal(createdSession.status, 200);
  assert.match(createdSession.text, /event: task_id\ndata: \S+/);
  const sid = createdSession.text.match(/event: task_id\ndata: (\S+)/)[1];

  // 4. GET /tasks
  const tasks = await httpsRequest('GET', `${preview.url}/tasks`, { ...authHeaders, 'X-Session-ID': sid });
  assert.equal(tasks.status, 200);
  assert.deepEqual(JSON.parse(tasks.text).tasks, ['task-1', 'task-2']);

  // 5. POST /create
  const episode = await httpsRequest('POST', `${preview.url}/create`, { ...authHeaders, 'X-Session-ID': sid }, {
    task_spec: 'task-1',
  });
  assert.equal(episode.status, 200);

  // 6. POST /support-env/prompt with X-Mock-Delay-Ms
  const promptResp = await httpsRequest('POST', `${preview.url}/support-env/prompt`, { ...authHeaders, 'X-Session-ID': sid }, {});
  assert.equal(promptResp.status, 200);
  assert.ok(Number(promptResp.headers['x-mock-delay-ms']) >= 5 && Number(promptResp.headers['x-mock-delay-ms']) <= 15);
  assert.ok(JSON.parse(promptResp.text).blocks[0].text.length > 0);

  // 7. POST /support-env/call SSE with X-Mock-Delay-Ms
  const callResp = await httpsRequest('POST', `${preview.url}/support-env/call`, { ...authHeaders, 'X-Session-ID': sid }, {
    name: 'say', input: { text: 'hello' },
  });
  assert.equal(callResp.status, 200);
  assert.ok(Number(callResp.headers['x-mock-delay-ms']) >= 5 && Number(callResp.headers['x-mock-delay-ms']) <= 15);
  assert.match(callResp.headers['content-type'], /text\/event-stream/);
  const dataLine = callResp.text.split('\n').find((l) => l.startsWith('data:'));
  assert.equal(JSON.parse(dataLine.slice(5).trim()).ok, true);

  // 8. POST /delete
  const deleted = await httpsRequest('POST', `${preview.url}/delete`, { ...authHeaders, 'X-Session-ID': sid }, {});
  assert.equal(deleted.status, 200);

  // Unknown/deleted sandbox returns 404 on preview.
  await fetch(`${base}/api/sandbox/${box.id}`, { method: 'DELETE' });
  const gone = await httpsRequest('GET', `${preview.url}/health`);
  assert.equal(gone.status, 404);
});

test('Daytona does not crash if sandbox or session is deleted while a reading model call is in flight', async (t) => {
  for (const modeEnv of [{}, { MOCK_DAYTONA_SCALE_MODE: '1' }]) {
    let releaseModelCall;
    let modelCallStarted;
    const startedPromise = new Promise((resolve) => { modelCallStarted = resolve; });
    const platform = (await import('node:http')).createServer(async (req, res) => {
      for await (const _chunk of req) { /* drain */ }
      modelCallStarted();
      await new Promise((resolve) => { releaseModelCall = resolve; });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ content: [{ type: 'text', text: 'ok' }] }));
    });
    platform.listen(0, '127.0.0.1');
    await once(platform, 'listening');
    t.after(() => platform.close());

    const { base } = await startMockDaytona(t, {
      PLATFORM_URL: `http://127.0.0.1:${platform.address().port}`,
      ...modeEnv,
    });
    const post = async (path, data) => (await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    }));

    const box = await (await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-race' } })).json();
    const form = new FormData();
    form.append('files[0].path', '/run/futureagi/simulator-secrets.json');
    form.append('files[0].file', new Blob([JSON.stringify({
      AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
      AGENTCC_API_KEY: 'fagi_ep_rd_race-token',
      ALK_HARNESS_MODEL: 'claude-fixture',
    })]), 'simulator-secrets.json');
    assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);
    assert.equal((await post(`/toolbox/${box.id}/process/session`, { sessionId: 'agent-reading' })).status, 200);

    const execPromise = post(`/toolbox/${box.id}/process/session/agent-reading/exec`, { command: 'read' });
    await startedPromise;

    if (modeEnv.MOCK_DAYTONA_SCALE_MODE === '1') {
      assert.equal((await fetch(`${base}/api/sandbox/${box.id}`, { method: 'DELETE' })).status, 200);
    } else {
      assert.equal((await fetch(`${base}/toolbox/${box.id}/process/session/agent-reading`, { method: 'DELETE' })).status, 200);
    }
    releaseModelCall();

    const execResp = await execPromise;
    assert.equal(execResp.status, 404, 'exec whose session vanished mid-flight must answer 404');
    const healthResp = await fetch(`${base}/health`);
    assert.equal(healthResp.status, 200, 'mock-daytona must remain alive after mid-flight delete');
  }
});

test('Daytona redacts ALK_CLAUDE_GATEWAY_API_KEY and bounds calls and journal in scale mode', async (t) => {
  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_MAX_LOG_ENTRIES: '5',
  });
  const post = async (path, data) => {
    const resp = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(resp.status, 200, await resp.clone().text());
    return resp.json();
  };

  const box = await post('/api/sandbox', { labels: { 'futureagi.job': 'job-redact' } });
  const secretVal = 'sk-claude-gw-secret-value';
  for (let i = 0; i < 8; i++) {
    await post(`/toolbox/${box.id}/process/execute`, {
      command: `ALK_CLAUDE_GATEWAY_API_KEY='${secretVal}' echo step-${i}`,
    });
  }

  const { journal } = await (await fetch(`${base}/journal`)).json();
  assert.equal(journal.length, 5, 'scale mode must bound journal length');
  assert.deepEqual(journal.map((e) => e.sequence), [3, 4, 5, 6, 7]);
  assert.ok(!JSON.stringify(journal).includes(secretVal), 'ALK_CLAUDE_GATEWAY_API_KEY must be redacted');
  assert.ok(journal.every((e) => e.command.includes('ALK_CLAUDE_GATEWAY_API_KEY=[REDACTED]')));

  const { calls } = await (await fetch(`${base}/calls`)).json();
  assert.equal(calls.length, 5, 'scale mode must bound calls length');
});

test('Daytona bounds modelCalls in scale mode', async (t) => {
  const http = await import('node:http');
  const fakeModelServer = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ id: 'chatcmpl-1', choices: [{ message: { content: 'ok' } }] }));
  });
  fakeModelServer.listen(0, '127.0.0.1');
  await once(fakeModelServer, 'listening');
  t.after(() => new Promise((resolve) => fakeModelServer.close(resolve)));
  const platformUrl = `http://127.0.0.1:${fakeModelServer.address().port}`;

  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_MAX_LOG_ENTRIES: '3',
    PLATFORM_URL: platformUrl,
  });
  const post = async (path, data) => {
    const resp = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(resp.status, 200, await resp.clone().text());
    return resp.json();
  };

  for (let i = 0; i < 5; i++) {
    const box = await post('/api/sandbox', {
      labels: { 'futureagi.job': `job-model-${i}` },
    });
    const form = new FormData();
    form.append('files[0].path', '/run/futureagi/simulator-secrets.json');
    form.append('files[0].file', new Blob([JSON.stringify({
      AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
      AGENTCC_API_KEY: `fagi_ep_rd_test_${i}`,
      ALK_HARNESS_MODEL: 'claude-fixture',
    })]), 'simulator-secrets.json');
    assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);
    await post(`/toolbox/${box.id}/process/session`, { sessionId: 'agent-reading' });
    await post(`/toolbox/${box.id}/process/session/agent-reading/exec`, { command: 'read' });
  }

  const { modelCalls } = await (await fetch(`${base}/model-calls`)).json();
  assert.equal(modelCalls.length, 3, 'scale mode must bound modelCalls to MOCK_DAYTONA_MAX_LOG_ENTRIES');
  assert.deepEqual(
    modelCalls.map((entry) => entry.labels['futureagi.job']),
    ['job-model-2', 'job-model-3', 'job-model-4'],
  );
});

test('Daytona default and SCALE_MODE=0 keep dev delete, single-file upload, and debug route semantics', async (t) => {
  for (const modeEnv of [{}, { MOCK_DAYTONA_SCALE_MODE: '0' }]) {
    const { base } = await startMockDaytona(t, modeEnv);
    const post = async (path, data) => {
      const resp = await fetch(base + path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      });
      assert.equal(resp.status, 200, await resp.clone().text());
      return resp.json();
    };

    const health = await (await fetch(`${base}/health`)).json();
    assert.deepEqual(health, { ok: true });
    assert.equal((await fetch(`${base}/_debug/sandboxes`)).status, 404);

    // Single-file upload of /work/job.json does not enable sessions outside scale mode.
    const singleBox = await post('/api/sandbox', { labels: { 'futureagi.job': 'job-single' } });
    const singleUpload = await fetch(`${base}/toolbox/${singleBox.id}/files/upload?path=/work/job.json`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ metadata: { provided_bundle: true } }),
    });
    assert.equal(singleUpload.status, 200);
    const singleSess = await fetch(`${base}/toolbox/${singleBox.id}/process/session`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sessionId: 'alk-harness' }),
    });
    assert.equal(singleSess.status, 404);
    assert.equal((await fetch(`${base}/api/sandbox/${singleBox.id}/ports/8788/signed-preview-url`)).status, 404);

    // DELETE outside scale mode preserves existing sessions and uploads (matching dev).
    const box = await post('/api/sandbox', { labels: { 'futureagi.job': 'job-keep' } });
    const form = new FormData();
    form.append('files[0].path', '/work/job.json');
    form.append('files[0].file', new Blob([JSON.stringify({ metadata: { provided_bundle: true } })]), 'job.json');
    form.append('files[1].path', '/run/futureagi/entrypoint-command-id');
    form.append('files[1].file', new Blob(['cmd-keep']), 'entrypoint-command-id');
    assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);
    await post(`/toolbox/${box.id}/process/session`, { sessionId: 'run' });
    assert.equal((await fetch(`${base}/api/sandbox/${box.id}`, { method: 'DELETE' })).status, 200);

    assert.equal((await fetch(`${base}/toolbox/${box.id}/process/session/run`)).status, 200);
    const headCmd = `test -f '/run/futureagi/entrypoint-command-id' || { echo futureagi-path-absent; exit 1;; }; head -c 1024 '/run/futureagi/entrypoint-command-id' >"$t"`;
    const headResp = await post(`/toolbox/${box.id}/process/execute`, { command: headCmd });
    assert.equal(headResp.exitCode, 0);
  }
});

test('Daytona scale mode provisions build jobs and exposes authoring snapshot archive', async (t) => {
  const received = { scenarios: [], events: [], results: [], artifacts: [], manifests: [] };
  const provisionedScenarioId = '99999999-9999-4999-8999-999999999999';
  const provisionedRunTestId = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  const http = await import('node:http');
  const platform = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const raw = Buffer.concat(chunks);
    const body = req.method === 'PUT' ? raw : JSON.parse(raw.toString('utf8') || '{}');
    if (req.url.endsWith('/scenarios/')) {
      received.scenarios.push(body);
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        result: {
          run_test_id: provisionedRunTestId,
          scenarios: (body.personas || []).map((p) => ({
            scenario_key: p.scenario_key,
            scenario_id: provisionedScenarioId,
          })),
        },
      }));
      return;
    }
    if (req.url.endsWith('/events/')) received.events.push(body);
    else if (req.url.endsWith('/results/')) received.results.push(body);
    else if (req.url.endsWith('/artifacts/manifest/')) received.manifests.push(body);
    else if (req.method === 'PUT') received.artifacts.push({ url: req.url, kind: req.headers['x-artifact-kind'] });
    res.writeHead(req.method === 'PUT' ? 201 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ accepted: true }));
  });
  platform.listen(0, '127.0.0.1');
  await once(platform, 'listening');
  t.after(() => platform.close());

  const { base } = await startMockDaytona(t, {
    MOCK_DAYTONA_SCALE_MODE: '1',
    MOCK_DAYTONA_BOOT_MIN_MS: '0',
    MOCK_DAYTONA_BOOT_MAX_MS: '0',
    PLATFORM_URL: `http://127.0.0.1:${platform.address().port}`,
  });

  const post = async (path, data) => {
    const resp = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(resp.status, 200, await resp.clone().text());
    return resp.json();
  };

  const jobId = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
  const attemptId = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';
  const box = await post('/api/sandbox', { labels: { 'futureagi.job': jobId } });

  const form = new FormData();
  form.append('files[0].path', '/work/job.json');
  form.append('files[0].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.harness-job.v1',
    job_id: jobId,
    scenario_count: 1,
    artifacts: { level: 'metadata-only' },
    metadata: { scale_journey: 'smoke' },
  })]), 'job.json');
  form.append('files[1].path', '/run/futureagi/capabilities.json');
  form.append('files[1].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.attempt-capability.v1',
    job_id: jobId,
    attempt_id: attemptId,
    attempt_number: 1,
    fence: 'fence-build',
    token: 'tok-build',
    endpoints: {
      events: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/events/`,
      results: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/results/`,
      artifacts: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/artifacts/`,
      scenarios: `https://platform.e2e.invalid/simulate/api/harness/attempts/${attemptId}/scenarios/`,
    },
  })]), 'capabilities.json');
  assert.equal((await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form })).status, 200);

  await post(`/toolbox/${box.id}/process/session`, { sessionId: 'alk-harness' });
  const { cmdId } = await post(`/toolbox/${box.id}/process/session/alk-harness/exec`, {
    command: 'python -m fi.alk.harness.hosted_entrypoint /work/job.json',
    runAsync: true,
  });

  let cmdStatus;
  for (let i = 0; i < 80; i++) {
    cmdStatus = await (await fetch(`${base}/toolbox/${box.id}/process/session/alk-harness/command/${cmdId}`)).json();
    if (cmdStatus.exitCode !== undefined) break;
    await delay(25);
  }
  assert.equal(cmdStatus.exitCode, 0);

  // Build must have provisioned 1 scenario, skipped unbegun call results, and uploaded metadata-only artifacts.
  assert.equal(received.scenarios.length, 1);
  assert.equal(received.scenarios[0].operation, 'provision');
  assert.equal(received.scenarios[0].personas.length, 1);
  assert.equal(received.results.length, 0);
  const artifactKinds = new Set(received.artifacts.map((a) => a.kind));
  assert.deepEqual(artifactKinds, new Set(['build', 'result', 'log']));

  // Authoring progress files must be readable via cappedFileHeadResponse.
  for (const path of [
    '/work/authoring/contract.json',
    '/work/bundle/manifest.json',
    '/work/authoring/scenarios.json',
    '/work/suite-scenarios.json',
  ]) {
    const headCmd = `test -f '${path}' || { echo futureagi-path-absent; exit 1;; }; head -c 65536 '${path}' >"$t"`;
    const headResp = await post(`/toolbox/${box.id}/process/execute`, { command: headCmd });
    assert.equal(headResp.exitCode, 0, `${path} must exist after build`);
    const [, b64] = headResp.result.split('\n');
    const parsed = JSON.parse(Buffer.from(b64, 'base64').toString('utf8'));
    if (path.endsWith('scenarios.json')) {
      assert.equal(Array.isArray(parsed) && parsed.length, 1, `${path} must hold 1 scenario`);
    } else {
      assert.equal(typeof parsed, 'object');
    }
  }

  // Packed authoring archive must download via /files/download and contain contract + scenario file.
  const dlResp = await fetch(`${base}/toolbox/${box.id}/files/download?path=${encodeURIComponent('/tmp/authoring-rerun.tar.gz')}`);
  assert.equal(dlResp.status, 200);
  const archiveBuf = Buffer.from(await dlResp.arrayBuffer());
  const { execFileSync } = await import('node:child_process');
  const members = execFileSync('tar', ['-tzf', '-'], { input: archiveBuf }).toString('utf8').trim().split('\n');
  assert.ok(members.includes('contract.json'), `missing contract.json in ${members}`);
  assert.ok(members.includes('scenarios.json'), `missing scenarios.json in ${members}`);
  assert.ok(
    members.some((m) => m.startsWith('scenarios/') && m.endsWith('/scenario.json')),
    `missing scenarios/*/scenario.json in ${members}`,
  );

  // Absent paths return 404 FILE_NOT_FOUND in scale mode.
  const missingDl = await fetch(`${base}/toolbox/${box.id}/files/download?path=${encodeURIComponent('/tmp/does-not-exist.tar.gz')}`);
  assert.equal(missingDl.status, 404);
  const missingBody = await missingDl.json();
  assert.equal(missingBody.code, 'FILE_NOT_FOUND');

  // Non-build jobs (e.g. simulation_only) must not invoke provision even with scenario_count > 0.
  const simBox = await post('/api/sandbox', { labels: { 'futureagi.job': 'dddddddd-dddd-4ddd-8ddd-dddddddddddd' } });
  const simForm = new FormData();
  simForm.append('files[0].path', '/work/job.json');
  simForm.append('files[0].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.harness-job.v1',
    job_id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd',
    scenario_count: 1,
    artifacts: { level: 'metadata-only' },
    scenarios: [{ scenario_key: 'sim-1', scenario_id: provisionedScenarioId }],
    metadata: { simulation_only: true },
  })]), 'job.json');
  simForm.append('files[1].path', '/run/futureagi/capabilities.json');
  simForm.append('files[1].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.attempt-capability.v1',
    job_id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd',
    attempt_id: 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee',
    attempt_number: 1,
    fence: 'fence-sim',
    token: 'tok-sim',
    endpoints: {
      events: 'https://platform.e2e.invalid/simulate/api/harness/attempts/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/events/',
      results: 'https://platform.e2e.invalid/simulate/api/harness/attempts/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/results/',
      artifacts: 'https://platform.e2e.invalid/simulate/api/harness/attempts/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/artifacts/',
      scenarios: 'https://platform.e2e.invalid/simulate/api/harness/attempts/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/scenarios/',
    },
  })]), 'capabilities.json');
  assert.equal((await fetch(`${base}/toolbox/${simBox.id}/files/bulk-upload`, { method: 'POST', body: simForm })).status, 200);
  await post(`/toolbox/${simBox.id}/process/session`, { sessionId: 'alk-harness' });
  const simExec = await post(`/toolbox/${simBox.id}/process/session/alk-harness/exec`, {
    command: 'python -m fi.alk.harness.hosted_entrypoint /work/job.json',
    runAsync: true,
  });
  let simStatus;
  for (let i = 0; i < 80; i++) {
    simStatus = await (await fetch(`${base}/toolbox/${simBox.id}/process/session/alk-harness/command/${simExec.cmdId}`)).json();
    if (simStatus.exitCode !== undefined) break;
    await delay(25);
  }
  assert.equal(simStatus.exitCode, 0);
  assert.equal(received.scenarios.length, 1, 'simulation_only job must not call provision');
  assert.equal(received.results.length, 1);
  assert.equal(received.results[0].call.transcript_artifact, null, 'artifacts.level=metadata-only must skip transcript');
  assert.ok(!received.artifacts.some((a) => a.kind === 'transcript'));

  // Non-build job with empty scenarios and simulation_only must also skip provision.
  const emptySimBox = await post('/api/sandbox', { labels: { 'futureagi.job': 'ffffffff-ffff-4fff-8fff-ffffffffffff' } });
  const emptySimForm = new FormData();
  emptySimForm.append('files[0].path', '/work/job.json');
  emptySimForm.append('files[0].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.harness-job.v1',
    job_id: 'ffffffff-ffff-4fff-8fff-ffffffffffff',
    scenario_count: 1,
    metadata: { simulation_only: true },
  })]), 'job.json');
  emptySimForm.append('files[1].path', '/run/futureagi/capabilities.json');
  emptySimForm.append('files[1].file', new Blob([JSON.stringify({
    schema_version: 'futureagi.attempt-capability.v1',
    job_id: 'ffffffff-ffff-4fff-8fff-ffffffffffff',
    attempt_id: '11111111-1111-4111-8111-111111111112',
    attempt_number: 1,
    fence: 'fence-empty-sim',
    token: 'tok-empty-sim',
    endpoints: {
      events: 'https://platform.e2e.invalid/simulate/api/harness/attempts/11111111-1111-4111-8111-111111111112/events/',
      results: 'https://platform.e2e.invalid/simulate/api/harness/attempts/11111111-1111-4111-8111-111111111112/results/',
      artifacts: 'https://platform.e2e.invalid/simulate/api/harness/attempts/11111111-1111-4111-8111-111111111112/artifacts/',
      scenarios: 'https://platform.e2e.invalid/simulate/api/harness/attempts/11111111-1111-4111-8111-111111111112/scenarios/',
    },
  })]), 'capabilities.json');
  assert.equal((await fetch(`${base}/toolbox/${emptySimBox.id}/files/bulk-upload`, { method: 'POST', body: emptySimForm })).status, 200);
  await post(`/toolbox/${emptySimBox.id}/process/session`, { sessionId: 'alk-harness' });
  const emptyExec = await post(`/toolbox/${emptySimBox.id}/process/session/alk-harness/exec`, {
    command: 'python -m fi.alk.harness.hosted_entrypoint /work/job.json',
    runAsync: true,
  });
  let emptyStatus;
  for (let i = 0; i < 80; i++) {
    emptyStatus = await (await fetch(`${base}/toolbox/${emptySimBox.id}/process/session/alk-harness/command/${emptyExec.cmdId}`)).json();
    if (emptyStatus.exitCode !== undefined) break;
    await delay(25);
  }
  assert.equal(emptyStatus.exitCode, 0);
  assert.equal(received.scenarios.length, 1, 'empty simulation_only job must not call provision');

  // Outside scale mode, GET /files/download must remain 404 (no route), even for a path present in FILES.
  const devMock = await startMockDaytona(t, { MOCK_DAYTONA_SCALE_MODE: '0' });
  const devBox = await (await fetch(`${devMock.base}/api/sandbox`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ labels: {} }),
  })).json();
  const devDl = await fetch(`${devMock.base}/toolbox/${devBox.id}/files/download?path=${encodeURIComponent('/work/reading/agents.json')}`);
  assert.equal(devDl.status, 404);
  const devDlBody = await devDl.json();
  assert.notEqual(devDlBody.code, 'FILE_NOT_FOUND');
  assert.match(devDlBody.message, /no route/);
});
