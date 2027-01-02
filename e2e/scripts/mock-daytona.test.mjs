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
