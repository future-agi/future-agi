import http from 'node:http';
import { createHash, randomUUID } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const PORT = Number(process.env.PORT || 8080);
const TOOLBOX = process.env.TOOLBOX_URL || `http://mock-daytona:${PORT}/toolbox`;
const READING_DIR = '/work/reading';

const SCAN = {
  schema_version: 'futureagi.agent-scan.v1',
  status: 'found',
  commit_sha: null,
  truncated: false,
  error: null,
  agents: [{
    name: 'support_agent',
    subfolder: '',
    entry: 'main.py',
    framework: { name: 'langgraph', version: null, label: null },
    confidence: 'high',
    evidence: ['main.py'],
    env_names: ['ACME_API_KEY'],
    estimates: { tools: 0, prompt_files: 0 },
  }],
};

const AGENT = {
  sdk_version: 'e2e-mock',
  agent: {
    schema_version: '1.0',
    type: 'chat',
    kind: 'source',
    name: 'support_agent',
    provider_ref: null,
    behaviour: [{ id: 'main', shape: 'external', instructions: 'You answer support questions.',
      tools: [], transitions: [] }],
    tools: [],
    model: null,
    voice: null,
    telephony: [],
    supports: [],
    direction_answer: null,
    gaps: ['flow_not_described'],
    instrumentation: 'traceai',
    extension: {},
    setup_hash: `sh1:${'e'.repeat(64)}`,
  },
};

const FILES = {
  [`${READING_DIR}/agents.json`]: SCAN,
  [`${READING_DIR}/agent.json`]: AGENT,
  [`${READING_DIR}/contract.json`]: {},
  [`${READING_DIR}/cost.json`]: {},
};

const sandboxes = new Map();
const calls = [];

function reply(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(body));
}

async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return Buffer.concat(chunks);
}

function sandbox(id, labels = {}, state = 'started') {
  return {
    id, organizationId: 'e2e-org', name: id, user: 'svc-control', env: {}, labels, public: false,
    networkBlockAll: false, target: 'e2e', cpu: 1, gpu: 0, memory: 1, disk: 1, state,
    toolboxProxyUrl: TOOLBOX,
  };
}

// Only this pinned, two-task subset has guest output fixtures. A different job
// (including a different subset of the same benchmark) still has no session routes.
const BENCHMARK = { benchmark_id: 'bfcl-v3-simple', upstream_revision: 'bfcl-v3.0' };
const TASKS = ['bfcl-simple-1', 'bfcl-simple-kf'];
const SESSION = 'alk-harness';
const COMMAND_FILE = '/run/futureagi/entrypoint-command-id';
const OUTPUT_FILE = '/tmp/benchmark-output.tar.gz';

async function receiveUpload(box, body, contentType) {
  // Ignore archives and secret uploads; retain neither the job document nor command input.
  if (!contentType?.startsWith('multipart/form-data') ||
      !(body.includes('job.json') || (box.cmdId && body.includes('entrypoint-command-id')))) return;
  try {
    const form = await new Response(body, { headers: { 'content-type': contentType } }).formData();
    for (const [field, file] of form) {
      if (typeof file === 'string') continue;
      if (box.cmdId && (field === COMMAND_FILE || [COMMAND_FILE, 'entrypoint-command-id'].includes(file.name))) {
        if (await file.text() === box.cmdId) box.files.set(COMMAND_FILE, Buffer.from(box.cmdId));
      } else if (field === '/work/job.json' || ['/work/job.json', 'job.json'].includes(file.name)) {
        const job = JSON.parse(await file.text()).metadata?.benchmark_job;
        if (job?.schema_version === 'futureagi.benchmark-job.v1'
            && job.benchmark_id === BENCHMARK.benchmark_id && job.upstream_revision === BENCHMARK.upstream_revision
            && job.is_subset && JSON.stringify(job.selected_task_ids) === JSON.stringify(TASKS)
            && ['parity', 'seal'].includes(job.action)) box.action = job.action;
      }
    }
  } catch {
    // Uploads not recognized as this fixture are accepted and discarded as before.
  }
}

// Pack only the constant fixture members below, never uploaded bytes, filenames or commands.
function tarGz(files) {
  const dir = mkdtempSync(join(tmpdir(), 'benchmark-output-'));
  try {
    for (const [name, bytes] of Object.entries(files)) writeFileSync(join(dir, name), bytes);
    return execFileSync('tar', ['-czf', '-', '-C', dir, ...Object.keys(files)]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function canonical(value) {
  return Buffer.from(JSON.stringify(value, (_, item) =>
    item && typeof item === 'object' && !Array.isArray(item)
      ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item));
}

function sealedRelease(manifestName, core, memberName, document) {
  const bytes = canonical(document);
  const record = { path: memberName, size: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex') };
  const encoded = canonical(record);
  const length = Buffer.alloc(8);
  length.writeBigUInt64BE(BigInt(encoded.length));
  const digest = 'sha256:' + createHash('sha256').update(canonical(core)).update(length).update(encoded).digest('hex');
  const manifest = { ...core, files: [record], digest };
  return { digest, archive: tarGz({ [manifestName]: canonical(manifest), [memberName]: bytes }) };
}

function benchmarkOutput(action) {
  const result = { schema_version: 'futureagi.benchmark-job-result.v1', status: 'completed', action, ...BENCHMARK };
  const rows = TASKS.map((task, i) => ({ task, upstream: i ? 'fail' : 'pass', hosted: i ? 'fail' : 'pass',
    match: true, known_failure: i === 1 }));
  const parity = { is_matched: true, matched: rows.length, total: rows.length, known_failures: 1,
    known_failure_task: TASKS[1], known_failure_matched: true, verification_mode: 'bundled_reference_suite',
    source_mode: 'bundled_reference_suite', world_runtime: 'function_calling_world',
    fixture_digest: 'sha256:' + createHash('sha256').update(canonical(rows)).digest('hex') };
  if (action === 'parity') {
    const parity_report = { ...BENCHMARK, ...parity, rows, reference_agent: 'fixture-reference', mismatch: null,
      determinism: 'deterministic', deterministic_checks: ['ast_function_name', 'ast_argument_equivalence'],
      llm_judged_checks: [], determinism_note: '', non_deterministic_pinning: null };
    return tarGz({ 'result.json': canonical({ ...result, parity_report }) });
  }
  const release = { ...BENCHMARK, release_id: 'bfcl-v3-simple-2', source: 'public_benchmark', is_subset: true };
  const env = sealedRelease('release.json', { ...release, schema_version: 'futureagi.environment-release.v1',
    is_locked: true, parity }, 'tools.json', []);
  const personas = TASKS.map(task => ({ scenario_key: task, name: task, split: 'test',
    situation: 'Select the requested function.', outcome: 'The function matches the reference.' }));
  const suite = sealedRelease('suite.json', {
    ...release, schema_version: 'futureagi.suite-release.v1', environment: { digest: env.digest },
    scenarios: TASKS.map(key => ({ key, origin: 'base', split: 'test' })),
  }, 'provision.json', { personas });
  return tarGz({
    'result.json': canonical({ ...result, environment_archive: 'environment_release.tar.gz', suite_archive: 'suite_release.tar.gz' }),
    'environment_release.tar.gz': env.archive,
    'suite_release.tar.gz': suite.archive,
  });
}

function multipart(paths, files) {
  const boundary = `e2e-${randomUUID()}`;
  const parts = [];
  for (const path of paths) {
    const content = files?.get(path) ?? (Object.hasOwn(FILES, path) ? Buffer.from(JSON.stringify(FILES[path])) : undefined);
    const type = content === undefined ? 'error' : 'file';
    const mime = content === undefined ? 'application/json' : 'application/octet-stream';
    parts.push(Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${type}"; filename="${path}"\r\n`
      + `Content-Type: ${mime}\r\n\r\n`));
    parts.push(content ?? Buffer.from(JSON.stringify({ message: `no such file: ${path}`, statusCode: 404, code: 'FILE_NOT_FOUND' })));
    parts.push(Buffer.from('\r\n'));
  }
  parts.push(Buffer.from(`--${boundary}--\r\n`));
  return { boundary, body: Buffer.concat(parts) };
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://localhost:${PORT}`);
  const path = url.pathname;
  calls.push(`${req.method} ${path}`);
  if (path === '/health') return reply(res, 200, { ok: true });
  if (path === '/calls' && req.method === 'GET') return reply(res, 200, { calls });

  if (path === '/api/sandbox' && req.method === 'POST') {
    const body = JSON.parse((await readBody(req)).toString() || '{}');
    const id = `e2e-${randomUUID()}`;
    sandboxes.set(id, { labels: body.labels || {}, files: new Map() });
    return reply(res, 200, sandbox(id, body.labels));
  }
  const control = path.match(/^\/api\/sandbox\/([^/]+)(\/toolbox-proxy-url)?$/);
  if (control) {
    const [, id, proxy] = control;
    if (proxy) return reply(res, 200, { url: TOOLBOX });
    if (req.method === 'DELETE') {
      sandboxes.delete(id);
      return reply(res, 200, sandbox(id, {}, 'destroyed'));
    }
    if (!sandboxes.has(id)) return reply(res, 404, { message: 'sandbox not found', statusCode: 404 });
    return reply(res, 200, sandbox(id, sandboxes.get(id).labels));
  }

  const toolbox = path.match(/^\/toolbox\/([^/]+)(\/.*)$/);
  if (toolbox) {
    const [, id, route] = toolbox;
    const box = sandboxes.get(id);
    if (route === '/files/bulk-upload' && req.method === 'POST') {
      const body = await readBody(req);
      if (box?.labels['futureagi.job']) await receiveUpload(box, body, req.headers['content-type']);
      return reply(res, 200, {});
    }
    if (box?.action && route === '/process/session' && req.method === 'POST') {
      const { sessionId } = JSON.parse((await readBody(req)).toString());
      if (sessionId === SESSION) {
        box.session = sessionId;
        return reply(res, 200, { sessionId, commands: [] });
      }
    }
    if (box?.session && route === `/process/session/${SESSION}/exec` && req.method === 'POST') {
      const { command } = JSON.parse((await readBody(req)).toString());
      if (command?.includes('python -m fi.alk.bench.hosted_benchmark_entrypoint ')) {
        box.cmdId = randomUUID();
        return reply(res, 200, { cmdId: box.cmdId, output: '' });
      }
    }
    if (box?.cmdId && route === `/process/session/${SESSION}/command/${box.cmdId}` && req.method === 'GET') {
      // The guest has exited. Its packed output is now readable by the gateway.
      try {
        if (!box.files.has(OUTPUT_FILE)) box.files.set(OUTPUT_FILE, benchmarkOutput(box.action));
      } catch {
        return reply(res, 500, { message: 'could not pack benchmark fixture', statusCode: 500 });
      }
      return reply(res, 200, { id: box.cmdId, command: 'benchmark', exitCode: 0 });
    }
    if (route === '/process/execute' && req.method === 'POST') {
      await readBody(req);
      return reply(res, 200, { exitCode: 0, result: '' });
    }
    if (route === '/files/bulk-download' && req.method === 'POST') {
      const { paths = [] } = JSON.parse((await readBody(req)).toString() || '{}');
      const { boundary, body } = multipart(paths, box?.files);
      res.writeHead(200, { 'content-type': `multipart/form-data; boundary=${boundary}` });
      return res.end(body);
    }
  }
  return reply(res, 404, { message: `mock-daytona has no route ${req.method} ${path}`, statusCode: 404 });
});

server.listen(PORT, '0.0.0.0');
