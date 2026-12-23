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

test('mock-daytona records redacted reading inspections, replays direct keys, and hands held readings to reading-route', async (t) => {
  const http = await import('node:http');
  const gatewayCalls = [];
  const gateway = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    gatewayCalls.push({ path: req.url, auth: req.headers.authorization, body: JSON.parse(body) });
    const status = gatewayCalls.length === 1 ? 200 : 401;
    res.writeHead(status, { 'content-type': 'application/json' });
    res.end(JSON.stringify(
      status === 200
        ? { content: [{ type: 'text', text: 'echo: e2e reading sandbox model probe' }] }
        : { type: 'error', error: { type: 'authentication_error', code: 'invalid_api_key', message: 'revoked' } },
    ));
  });
  gateway.listen(0, '127.0.0.1');
  await once(gateway, 'listening');
  t.after(() => gateway.close());

  const routeSessions = [];
  const routeDeletes = [];
  const readingRoute = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    if (req.method === 'POST' && req.url === '/sessions') {
      const parsed = JSON.parse(body);
      routeSessions.push(parsed);
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({
        sandboxId: parsed.sandboxId,
        ready: true,
        routeActive: true,
        directEnvAbsent: true,
        commandHasFourNames: true,
        commandHasDirectNames: false,
      }));
    }
    if (req.method === 'DELETE' && req.url.startsWith('/sessions/')) {
      routeDeletes.push(req.url.slice('/sessions/'.length));
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({ closed: true }));
    }
    res.writeHead(404);
    res.end('{}');
  });
  readingRoute.listen(0, '127.0.0.1');
  await once(readingRoute, 'listening');
  t.after(() => readingRoute.close());

  const platform = http.createServer(async (req, res) => {
    for await (const _chunk of req) { /* drain */ }
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ content: [{ type: 'text', text: 'echo: e2e reading sandbox model probe' }] }));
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
    cwd: new URL('../../', import.meta.url),
    stdio: 'pipe',
    env: {
      ...process.env,
      PORT: String(port),
      PLATFORM_URL: `http://127.0.0.1:${platform.address().port}`,
      GATEWAY_URL: `http://127.0.0.1:${gateway.address().port}`,
      READING_ROUTE_URL: `http://127.0.0.1:${readingRoute.address().port}`,
    },
  });
  t.after(async () => { const ended = once(child, 'exit'); child.kill(); await ended; });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; ; attempt++) {
    try { await fetch(`${base}/health`); break; } catch { assert.ok(attempt < 100); await delay(25); }
  }
  const post = async (path, data) => (await fetch(base + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  })).json();

  const runToken = 'fagi_ep_rd_unit-run-token';
  const directKey = 'fagi_direct_unit-ephemeral-key';
  const sharedKey = 'shared-platform-key-never-uploaded';
  const sharedHash = createHash('sha256').update(sharedKey).digest('hex');

  // 1. Unheld reading with direct key: live call hits gateway, replay returns 401, no secret served.
  const box1 = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-d-1' } });
  const form1 = new FormData();
  form1.append('files[0].path', '/run/futureagi/simulator-secrets.json');
  form1.append('files[0].file', new Blob([JSON.stringify({
    AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    AGENTCC_API_KEY: runToken,
    ALK_CLAUDE_GATEWAY_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    ALK_CLAUDE_GATEWAY_API_KEY: runToken,
    ALK_HARNESS_MODEL: 'gpt-4o',
    ALK_READING_DIRECT_GATEWAY_URL: 'http://agentcc-gateway:8080',
    ALK_READING_DIRECT_GATEWAY_API_KEY: directKey,
  })]), 'simulator-secrets.json');
  form1.append('files[1].path', '/work/job.json');
  form1.append('files[1].file', new Blob([JSON.stringify({ metadata: { name: 'unheld-scan' } })]), 'job.json');
  await fetch(`${base}/toolbox/${box1.id}/files/bulk-upload`, { method: 'POST', body: form1 });
  await post(`/toolbox/${box1.id}/process/session`, { sessionId: 'agent-reading' });
  const daytonaCmd = `export AGENTCC_API_KEY='${runToken}' AGENTCC_BASE_URL='https://platform.e2e.invalid/simulate/api/agent-reading-model' ALK_CLAUDE_GATEWAY_API_KEY='${runToken}' ALK_CLAUDE_GATEWAY_URL='https://platform.e2e.invalid/simulate/api/agent-reading-model' && python -m fi.alk.harness.hosted_authoring_entrypoint`;
  await post(`/toolbox/${box1.id}/process/session/agent-reading/exec`, { command: daytonaCmd });

  const { inspections } = await (await fetch(`${base}/reading-inspections`)).json();
  assert.equal(inspections.length, 1);
  assert.equal(inspections[0].sandboxId, box1.id);
  assert.ok(inspections[0].secretsKeys.includes('ALK_READING_DIRECT_GATEWAY_URL'));
  assert.ok(inspections[0].secretsKeys.includes('ALK_READING_DIRECT_GATEWAY_API_KEY'));
  assert.deepEqual(inspections[0].commandExportNames, [
    'AGENTCC_API_KEY', 'AGENTCC_BASE_URL', 'ALK_CLAUDE_GATEWAY_API_KEY', 'ALK_CLAUDE_GATEWAY_URL',
  ]);
  assert.equal(inspections[0].commandContainsDirectNames, false);
  assert.equal(inspections[0].commandContainsDirectKeyValue, false);
  assert.equal(inspections[0].keyKind, 'run-token');
  assert.equal(inspections[0].directKeyKind, 'gateway-key');
  assert.equal(inspections[0].directLiveCall.status, 200);
  const runTokenHash = createHash('sha256').update(runToken).digest('hex');
  const directKeyHash = createHash('sha256').update(directKey).digest('hex');
  assert.equal(inspections[0].runTokenHash, runTokenHash);
  assert.equal(inspections[0].directKeyHash, directKeyHash);
  assert.ok(inspections[0].uploadedValueHashes.includes(runTokenHash));
  assert.ok(inspections[0].uploadedValueHashes.includes(directKeyHash));
  assert.ok(!inspections[0].uploadedValueHashes.includes(sharedHash));

  // Positive leak-detection check: if the shared platform key is uploaded, its hash appears.
  const leakBox = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-leak-check' } });
  const leakForm = new FormData();
  leakForm.append('files[0].path', '/run/futureagi/simulator-secrets.json');
  leakForm.append('files[0].file', new Blob([JSON.stringify({
    AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    AGENTCC_API_KEY: runToken,
    LEAKED_KEY: sharedKey,
  })]), 'simulator-secrets.json');
  await fetch(`${base}/toolbox/${leakBox.id}/files/bulk-upload`, { method: 'POST', body: leakForm });
  await post(`/toolbox/${leakBox.id}/process/session`, { sessionId: 'agent-reading' });
  await post(`/toolbox/${leakBox.id}/process/session/agent-reading/exec`, { command: daytonaCmd });
  const { inspections: afterLeak } = await (await fetch(`${base}/reading-inspections`)).json();
  const leakInspection = afterLeak.find((one) => one.sandboxId === leakBox.id);
  assert.ok(leakInspection.uploadedValueHashes.includes(sharedHash));

  const replayDirect = await post('/model-calls/replay-direct', { sandboxId: box1.id });
  assert.equal(replayDirect.status, 401);
  assert.equal(JSON.parse(replayDirect.reply).error.code, 'invalid_api_key');

  const safeText = JSON.stringify([inspections, replayDirect]);
  assert.ok(!safeText.includes(runToken), 'run token must never appear in inspection/replay output');
  assert.ok(!safeText.includes(directKey), 'direct gateway key must never appear in inspection/replay output');

  // 2. Held reading: hands secrets + command to reading-route and stays pending until released.
  await post('/reading-route/hold', { name: 'held-scan-1', swapDeadDirectGateway: true });
  const box2 = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-c-1' } });
  const form2 = new FormData();
  form2.append('files[0].path', '/run/futureagi/simulator-secrets.json');
  form2.append('files[0].file', new Blob([JSON.stringify({
    AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    AGENTCC_API_KEY: runToken,
    ALK_READING_DIRECT_GATEWAY_URL: 'http://agentcc-gateway:8080',
    ALK_READING_DIRECT_GATEWAY_API_KEY: directKey,
  })]), 'simulator-secrets.json');
  form2.append('files[1].path', '/work/job.json');
  form2.append('files[1].file', new Blob([JSON.stringify({ metadata: { name: 'held-scan-1' } })]), 'job.json');
  await fetch(`${base}/toolbox/${box2.id}/files/bulk-upload`, { method: 'POST', body: form2 });
  await post(`/toolbox/${box2.id}/process/session`, { sessionId: 'agent-reading' });
  const exec2 = await post(`/toolbox/${box2.id}/process/session/agent-reading/exec`, { command: daytonaCmd });
  assert.equal(routeSessions.length, 1);
  assert.equal(routeSessions[0].sandboxId, box2.id);
  assert.equal(routeSessions[0].swapDeadDirectGateway, true);
  assert.equal(routeSessions[0].secrets.ALK_READING_DIRECT_GATEWAY_API_KEY, directKey);
  assert.equal(routeSessions[0].command, daytonaCmd);

  const pendingStatus = await (await fetch(`${base}/toolbox/${box2.id}/process/session/agent-reading/command/${exec2.cmdId}`)).json();
  assert.equal(pendingStatus.exitCode, undefined);

  await post('/reading-route/release', { sandboxId: box2.id });
  assert.deepEqual(routeDeletes, [box2.id]);
  const doneStatus = await (await fetch(`${base}/toolbox/${box2.id}/process/session/agent-reading/command/${exec2.cmdId}`)).json();
  assert.equal(doneStatus.exitCode, 0);

  // 3. Held reading with stalled-connect timeout options forwarded to reading-route.
  await post('/reading-route/hold', {
    name: 'held-scan-stalled',
    swapStalledDirectGateway: true,
    connectTimeoutSeconds: 1.5,
  });
  const box3 = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-c-2' } });
  const form3 = new FormData();
  form3.append('files[0].path', '/run/futureagi/simulator-secrets.json');
  form3.append('files[0].file', new Blob([JSON.stringify({
    AGENTCC_BASE_URL: 'https://platform.e2e.invalid/simulate/api/agent-reading-model',
    AGENTCC_API_KEY: runToken,
    ALK_READING_DIRECT_GATEWAY_URL: 'http://agentcc-gateway:8080',
    ALK_READING_DIRECT_GATEWAY_API_KEY: directKey,
  })]), 'simulator-secrets.json');
  form3.append('files[1].path', '/work/job.json');
  form3.append('files[1].file', new Blob([JSON.stringify({ metadata: { name: 'held-scan-stalled' } })]), 'job.json');
  await fetch(`${base}/toolbox/${box3.id}/files/bulk-upload`, { method: 'POST', body: form3 });
  await post(`/toolbox/${box3.id}/process/session`, { sessionId: 'agent-reading' });
  await post(`/toolbox/${box3.id}/process/session/agent-reading/exec`, { command: daytonaCmd });
  assert.equal(routeSessions.length, 2);
  assert.equal(routeSessions[1].sandboxId, box3.id);
  assert.equal(routeSessions[1].swapDeadDirectGateway, false);
  assert.equal(routeSessions[1].swapStalledDirectGateway, true);
  assert.equal(routeSessions[1].connectTimeoutSeconds, 1.5);
  await post('/reading-route/release', { sandboxId: box3.id });
  assert.deepEqual(routeDeletes, [box2.id, box3.id]);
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

test('Daytona /reading-hold and /reading-route/hold stay isolated across sandboxes and on one dual-held sandbox', async (t) => {
  const http = await import('node:http');
  const routeDeletes = [];
  const readingRoute = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    if (req.method === 'POST' && req.url === '/sessions') {
      const parsed = JSON.parse(body);
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({ sandboxId: parsed.sandboxId, ready: true, routeActive: true }));
    }
    if (req.method === 'DELETE' && req.url.startsWith('/sessions/')) {
      routeDeletes.push(req.url.slice('/sessions/'.length));
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({ closed: true }));
    }
    res.writeHead(404);
    res.end('{}');
  });
  readingRoute.listen(0, '127.0.0.1');
  await once(readingRoute, 'listening');
  t.after(() => readingRoute.close());

  const listener = net.createServer();
  listener.listen(0, '127.0.0.1');
  await once(listener, 'listening');
  const port = listener.address().port;
  await new Promise((resolve) => listener.close(resolve));
  const child = spawn(process.execPath, ['e2e/stack/mock-daytona/server.mjs'], {
    cwd: new URL('../../', import.meta.url),
    stdio: 'pipe',
    env: {
      ...process.env,
      PORT: String(port),
      READING_ROUTE_URL: `http://127.0.0.1:${readingRoute.address().port}`,
    },
  });
  t.after(async () => { const ended = once(child, 'exit'); child.kill(); await ended; });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; ; attempt++) {
    try { await fetch(`${base}/health`); break; } catch { assert.ok(attempt < 100); await delay(25); }
  }
  const post = async (path, data) => {
    const response = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  };
  const pollCommand = async (sandboxId, cmdId) => (
    await fetch(`${base}/toolbox/${sandboxId}/process/session/agent-reading/command/${cmdId}`)
  ).json();

  // 1. Separate sandboxes: releasing /reading-hold leaves /reading-route/hold pending, and vice versa.
  await post('/reading-hold', { versionId: 'ver-iso' });
  await post('/reading-route/hold', { name: 'job-iso' });
  const verBox = await post('/api/sandbox', { labels: { 'futureagi.agent_version': 'ver-iso' } });
  const routeBox = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-iso' } });
  const routeForm = new FormData();
  routeForm.append('files[0].path', '/work/job.json');
  routeForm.append('files[0].file', new Blob([JSON.stringify({ metadata: { name: 'job-iso' } })]), 'job.json');
  await fetch(`${base}/toolbox/${routeBox.id}/files/bulk-upload`, { method: 'POST', body: routeForm });
  for (const box of [verBox, routeBox]) {
    await post(`/toolbox/${box.id}/process/session`, { sessionId: 'agent-reading' });
  }
  const verCmd = await post(`/toolbox/${verBox.id}/process/session/agent-reading/exec`, { command: 'read' });
  const routeCmd = await post(`/toolbox/${routeBox.id}/process/session/agent-reading/exec`, { command: 'read' });

  // Calling /reading-route/release on the /reading-hold-only sandbox leaves it pending.
  assert.deepEqual(
    await post('/reading-route/release', { sandboxId: verBox.id }),
    { released: false, sandboxId: verBox.id, holdTimedOut: false },
  );
  assert.equal((await pollCommand(verBox.id, verCmd.cmdId)).exitCode, undefined);
  assert.equal((await pollCommand(routeBox.id, routeCmd.cmdId)).exitCode, undefined);

  // Releasing /reading-hold finishes verBox but leaves routeBox pending until /reading-route/release.
  const relVer = await fetch(`${base}/reading-hold`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ versionId: 'ver-iso' }),
  });
  assert.equal(relVer.status, 200);
  assert.equal((await pollCommand(verBox.id, verCmd.cmdId)).exitCode, 0);
  assert.equal((await pollCommand(routeBox.id, routeCmd.cmdId)).exitCode, undefined);
  await post('/reading-route/release', { sandboxId: routeBox.id });
  assert.equal((await pollCommand(routeBox.id, routeCmd.cmdId)).exitCode, 0);

  // 2. Single sandbox carrying BOTH holds stays pending until both are released (regardless of order).
  await post('/reading-hold', { versionId: 'ver-both' });
  await post('/reading-route/hold', { name: 'job-both' });
  const bothBox = await post('/api/sandbox', { labels: { 'futureagi.agent_version': 'ver-both' } });
  const bothForm = new FormData();
  bothForm.append('files[0].path', '/work/job.json');
  bothForm.append('files[0].file', new Blob([JSON.stringify({ metadata: { name: 'job-both' } })]), 'job.json');
  await fetch(`${base}/toolbox/${bothBox.id}/files/bulk-upload`, { method: 'POST', body: bothForm });
  await post(`/toolbox/${bothBox.id}/process/session`, { sessionId: 'agent-reading' });
  const bothCmd = await post(`/toolbox/${bothBox.id}/process/session/agent-reading/exec`, { command: 'read' });

  assert.equal((await pollCommand(bothBox.id, bothCmd.cmdId)).exitCode, undefined);
  await post('/reading-route/release', { sandboxId: bothBox.id });
  assert.equal((await pollCommand(bothBox.id, bothCmd.cmdId)).exitCode, undefined);

  const relBoth = await fetch(`${base}/reading-hold`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ versionId: 'ver-both' }),
  });
  assert.equal(relBoth.status, 200);
  assert.equal((await pollCommand(bothBox.id, bothCmd.cmdId)).exitCode, 0);
  assert.ok(routeDeletes.includes(routeBox.id));
  assert.ok(routeDeletes.includes(bothBox.id));
});

test('Daytona expired /reading-route/hold records timeout and exits non-zero (124)', async (t) => {
  const http = await import('node:http');
  const routeDeletes = [];
  const readingRoute = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    if (req.method === 'POST' && req.url === '/sessions') {
      const parsed = JSON.parse(body);
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({ sandboxId: parsed.sandboxId, ready: true, routeActive: true }));
    }
    if (req.method === 'DELETE' && req.url.startsWith('/sessions/')) {
      routeDeletes.push(req.url.slice('/sessions/'.length));
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end(JSON.stringify({ closed: true }));
    }
    res.writeHead(404);
    res.end('{}');
  });
  readingRoute.listen(0, '127.0.0.1');
  await once(readingRoute, 'listening');
  t.after(() => readingRoute.close());

  const listener = net.createServer();
  listener.listen(0, '127.0.0.1');
  await once(listener, 'listening');
  const port = listener.address().port;
  await new Promise((resolve) => listener.close(resolve));
  const child = spawn(process.execPath, ['e2e/stack/mock-daytona/server.mjs'], {
    cwd: new URL('../../', import.meta.url),
    stdio: 'pipe',
    env: {
      ...process.env,
      PORT: String(port),
      READING_ROUTE_URL: `http://127.0.0.1:${readingRoute.address().port}`,
      HOLD_TIMEOUT_MS: '80',
    },
  });
  t.after(async () => { const ended = once(child, 'exit'); child.kill(); await ended; });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; ; attempt++) {
    try { await fetch(`${base}/health`); break; } catch { assert.ok(attempt < 100); await delay(25); }
  }
  const post = async (path, data) => {
    const response = await fetch(base + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  };

  await post('/reading-route/hold', { name: 'expiring-scan' });
  const box = await post('/api/sandbox', { labels: { 'futureagi.agent_scan': 'scan-expire' } });
  const form = new FormData();
  form.append('files[0].path', '/work/job.json');
  form.append('files[0].file', new Blob([JSON.stringify({ metadata: { name: 'expiring-scan' } })]), 'job.json');
  await fetch(`${base}/toolbox/${box.id}/files/bulk-upload`, { method: 'POST', body: form });
  await post(`/toolbox/${box.id}/process/session`, { sessionId: 'agent-reading' });
  const exec = await post(`/toolbox/${box.id}/process/session/agent-reading/exec`, { command: 'read' });

  let status;
  for (let attempt = 0; attempt < 40; attempt++) {
    status = await (await fetch(`${base}/toolbox/${box.id}/process/session/agent-reading/command/${exec.cmdId}`)).json();
    if (status.exitCode !== undefined) break;
    await delay(25);
  }
  assert.equal(status.exitCode, 124);
  const { inspections } = await (await fetch(`${base}/reading-inspections`)).json();
  const insp = inspections.find((one) => one.sandboxId === box.id);
  assert.equal(insp.holdTimedOut, true);
  assert.deepEqual(
    await post('/reading-route/release', { sandboxId: box.id }),
    { released: false, sandboxId: box.id, holdTimedOut: true },
  );
  assert.ok(routeDeletes.includes(box.id));
});
