import http from 'node:http';
import { createHash, randomUUID } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const PORT = Number(process.env.PORT || 8080);
const TOOLBOX = process.env.TOOLBOX_URL || `http://mock-daytona:${PORT}/toolbox`;
const READING_DIR = '/work/reading';
// Only the agent-reading session (plus pinned benchmark / uploaded-bundle sessions below)
// is served here; other harness launch sessions intentionally 404 for SIM-E2E-067 parity.
const READING_SESSION = 'agent-reading';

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
    entry_options: [
      { path: 'main.py', reason: 'picked' },
      { path: 'server.py', reason: 'start_command' },
    ],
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
const journal = [];
const sessions = new Map();
// The gateway reads back the entrypoint's command id to poll it (hosted_harness_gateway.py);
// keep only that small file, never uploaded bundles.
const COMMAND_ID_FILE = '/run/futureagi/entrypoint-command-id';
const SOURCE_REQUEST_FILE = '/work/source-request.json';
const SOURCE_RESPONSE_FILE = '/work/source-response.json';
const SOURCE_RESPONSE_VERSION = 'environment-sources.response.v1';
const uploads = new Map();
// Sandboxes whose /work/job.json is an uploaded-bundle job. Every other launch, except the
// pinned benchmark job below, keeps failing at create_session (404), which SIM-E2E-067's
// parity check relies on.
const bundleSandboxes = new Set();
// A reading sandbox's model material (agent_reading_sandbox.py SIMULATOR_SECRETS_PATH): the
// platform's model endpoint and the run's token. Kept in memory for the reading session's
// one model call below, never journaled or served.
const SIMULATOR_FILE = '/run/futureagi/simulator-secrets.json';
const SECRETS_FILE = '/run/futureagi/secrets.json';
const DIRECT_URL_ENV = 'ALK_READING_DIRECT_GATEWAY_URL';
const DIRECT_KEY_ENV = 'ALK_READING_DIRECT_GATEWAY_API_KEY';
const modelGrants = new Map();
const directModelGrants = new Map();
const readingSecrets = new Map();
const readingJobNames = new Map();
const uploadedValueHashesBySandbox = new Map();
// Redacted reading launch metadata (GET /reading-inspections, loopback only; never raw secrets).
const readingInspections = [];
// One-shot holds armed by reading-route tests before starting a scan, keyed by /work/job.json metadata.name.
const readingRouteHolds = new Map();
const heldCommands = new Map();
// Each reading sandbox's model call, by sandbox: its labels, the kind of key it was handed,
// the HTTP status and the start of the reply (GET /model-calls, loopback only).
const modelCalls = [];
// Agent versions whose reading session stays in flight until released (loopback only).
// Bounded by a safety TTL so an interrupted test never leaves a worker stuck forever.
const READING_HOLD_TTL_MS = 5 * 60_000;
const heldReadings = new Map();

function isReadingHeld(versionId) {
  if (typeof versionId !== 'string' || !heldReadings.has(versionId)) return false;
  if (Date.now() < heldReadings.get(versionId)) return true;
  heldReadings.delete(versionId);
  return false;
}
// The backend as the compose network reaches it; the material names the public base URL.
const PLATFORM_URL = process.env.PLATFORM_URL || '';
const READING_ROUTE_URL = process.env.READING_ROUTE_URL || '';
const GATEWAY_URL = process.env.GATEWAY_URL || '';
const HOLD_TIMEOUT_MS = Number(process.env.HOLD_TIMEOUT_MS || 300_000);
const MODEL_PROBE = 'e2e reading sandbox model probe';

const sha256 = (value) => createHash('sha256').update(String(value)).digest('hex');

function addValueHashes(sandboxId, value) {
  let set = uploadedValueHashesBySandbox.get(sandboxId);
  if (!set) {
    set = new Set();
    uploadedValueHashesBySandbox.set(sandboxId, set);
  }
  const visit = (item) => {
    if (typeof item === 'string' && item.length > 0) {
      set.add(sha256(item));
      return;
    }
    if (Array.isArray(item)) {
      for (const child of item) visit(child);
      return;
    }
    if (item && typeof item === 'object') {
      for (const child of Object.values(item)) visit(child);
    }
  };
  visit(value);
}

function tokenizeShell(text) {
  const tokens = [];
  let cur = '';
  let quote = null;
  let started = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'") quote = null;
      else cur += ch;
      continue;
    }
    if (quote === '"') {
      if (ch === '"') quote = null;
      else if (ch === '\\' && i + 1 < text.length) cur += text[++i];
      else cur += ch;
      continue;
    }
    if (ch === "'" || ch === '"') { quote = ch; started = true; continue; }
    if (ch === '\\' && i + 1 < text.length) { cur += text[++i]; started = true; continue; }
    if (/\s/.test(ch)) {
      if (started) { tokens.push(cur); cur = ''; started = false; }
      continue;
    }
    if (ch === ';') {
      if (started) { tokens.push(cur); cur = ''; started = false; }
      tokens.push(';');
      continue;
    }
    cur += ch;
    started = true;
  }
  if (started) tokens.push(cur);
  return tokens;
}

function parseCommandExports(command) {
  const raw = typeof command === 'string' ? command : '';
  const cut = raw.indexOf('&&');
  if (cut < 0) return {};
  const tokens = tokenizeShell(raw.slice(0, cut));
  const out = {};
  let inExport = false;
  for (const token of tokens) {
    if (token === ';') { inExport = false; continue; }
    if (token === 'export') { inExport = true; continue; }
    if (!inExport) continue;
    const eq = token.indexOf('=');
    if (eq <= 0) continue;
    const name = token.slice(0, eq);
    if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) out[name] = token.slice(eq + 1);
  }
  return out;
}

// One Anthropic Messages call on the run's token, as the reading harness makes. Never throws.
async function callModel(grant) {
  const result = { status: null, reply: '' };
  try {
    const endpoint = new URL(grant.url).pathname.replace(/\/$/, '');
    const response = await fetch(`${PLATFORM_URL}${endpoint}/v1/messages`, {
      method: 'POST',
      headers: { authorization: `Bearer ${grant.token}`, 'content-type': 'application/json', 'anthropic-version': '2023-06-01' },
      body: JSON.stringify({ model: grant.model, max_tokens: 16, messages: [{ role: 'user', content: MODEL_PROBE }] }),
      signal: AbortSignal.timeout(20_000),
    });
    result.status = response.status;
    result.reply = (await response.text()).slice(0, 400);
  } catch (error) {
    result.error = error?.name || 'error';
  }
  return result;
}

// One Anthropic Messages call on the temporary gateway key directly against the gateway. Never throws.
async function callDirectModel(grant) {
  const result = { status: null, reply: '' };
  try {
    const base = (GATEWAY_URL || grant.url || '').replace(/\/$/, '');
    const response = await fetch(`${base}/v1/messages`, {
      method: 'POST',
      headers: { authorization: `Bearer ${grant.token}`, 'content-type': 'application/json', 'anthropic-version': '2023-06-01' },
      body: JSON.stringify({ model: grant.model, max_tokens: 16, messages: [{ role: 'user', content: MODEL_PROBE }] }),
      signal: AbortSignal.timeout(20_000),
    });
    result.status = response.status;
    result.reply = (await response.text()).replaceAll(grant.token, '[redacted]').slice(0, 400);
  } catch (error) {
    result.error = error?.name || 'error';
  }
  return result;
}

async function startReadingRouteSession(sandboxId, secrets, command, hold) {
  try {
    const payload = {
      sandboxId,
      secrets,
      command,
      swapDeadDirectGateway: Boolean(hold?.swapDeadDirectGateway),
      swapStalledDirectGateway: Boolean(hold?.swapStalledDirectGateway),
      ...(hold?.connectTimeoutSeconds !== undefined
        ? { connectTimeoutSeconds: hold.connectTimeoutSeconds }
        : {}),
    };
    const response = await fetch(`${READING_ROUTE_URL.replace(/\/$/, '')}/sessions`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30_000),
    });
    const text = await response.text();
    try { return { httpStatus: response.status, ...JSON.parse(text) }; }
    catch { return { httpStatus: response.status, error: text.slice(0, 300) }; }
  } catch (error) {
    return { httpStatus: null, error: error?.name || 'error' };
  }
}

async function releaseHeldSandbox(sandboxId, { timedOut = false } = {}) {
  const held = heldCommands.get(sandboxId);
  if (held) {
    heldCommands.delete(sandboxId);
    clearTimeout(held.timer);
    const list = sessions.get(held.sessionKey);
    const cmd = list?.find((one) => one.id === held.cmdId);
    const versionHeld = isReadingHeld(sandboxes.get(sandboxId)?.labels?.['futureagi.agent_version']);
    if (cmd && cmd.exitCode === undefined && !versionHeld) cmd.exitCode = timedOut ? 124 : 0;
    if (timedOut) {
      const insp = readingInspections.find((one) => one.sandboxId === sandboxId);
      if (insp) insp.holdTimedOut = true;
    }
  }
  if (READING_ROUTE_URL) {
    try {
      await fetch(`${READING_ROUTE_URL.replace(/\/$/, '')}/sessions/${encodeURIComponent(sandboxId)}`, {
        method: 'DELETE', signal: AbortSignal.timeout(10_000),
      });
    } catch { /* best-effort teardown */ }
  }
  return Boolean(held);
}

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

// Only this pinned, two-task subset has guest output fixtures. A different benchmark job
// (including a different subset of the same benchmark) still has no session routes.
const BENCHMARK = { benchmark_id: 'bfcl-v3-simple', upstream_revision: 'bfcl-v3.0' };
const TASKS = ['bfcl-simple-1', 'bfcl-simple-kf'];
const SESSION = 'alk-harness';
const OUTPUT_FILE = '/tmp/benchmark-output.tar.gz';

// Recognizes the pinned benchmark job from its /work/job.json and retains no part of it.
// The command id read-back and uploaded-bundle jobs are kept by the bulk-upload route itself.
async function receiveUpload(box, body, contentType) {
  // Ignore archives and secret uploads.
  if (!contentType?.startsWith('multipart/form-data') || !body.includes('job.json')) return;
  try {
    const form = await new Response(body, { headers: { 'content-type': contentType } }).formData();
    for (const [field, file] of form) {
      if (typeof file === 'string') continue;
      if (field === '/work/job.json' || ['/work/job.json', 'job.json'].includes(file.name)) {
        const job = JSON.parse(await file.text()).metadata?.benchmark_job;
        if (job?.schema_version === 'futureagi.benchmark-job.v1'
            && job.benchmark_id === BENCHMARK.benchmark_id && job.upstream_revision === BENCHMARK.upstream_revision
            && job.is_subset && JSON.stringify(job.selected_task_ids) === JSON.stringify(TASKS)
            && ['parity', 'seal'].includes(job.action)) box.action = job.action;
      }
    }
  } catch {
    // Not this fixture's job document.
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

function buildSourceResponse(request) {
  if (!request || typeof request !== 'object') return null;
  if (request.operation === 'prepare' && Array.isArray(request.sources)) {
    const draftSources = request.sources.map((src) => {
      const rawBytes = Buffer.from(String(src.content_base64 || ''), 'base64');
      const sourceSha = 'sha256:' + createHash('sha256').update(rawBytes).digest('hex');
      const decoded = rawBytes.toString('utf8').replace(/\s+/g, ' ').trim();
      const text = (decoded && !decoded.includes('\uFFFD')
        ? decoded
        : `Source guidance from ${src.filename || src.source_id}`).slice(0, 240);
      return {
        pin: {
          source_id: String(src.source_id || ''),
          source_sha256: sourceSha,
          parser_revision: 'e2e-mock-v1',
          role: String(src.role || 'policy'),
        },
        filename: String(src.filename || ''),
        media_type: String(src.media_type || 'application/octet-stream'),
        statements: [{ statement_id: `stmt-${src.source_id}-1`, text }],
      };
    });
    const schema = request.destination_schema && typeof request.destination_schema === 'object'
      ? request.destination_schema : null;
    const draftDigest = 'sha256:' + createHash('sha256')
      .update(canonical({ sources: draftSources, destination_schema: schema }))
      .digest('hex');
    return {
      version: SOURCE_RESPONSE_VERSION,
      ok: true,
      operation: 'prepare',
      result: {
        draft: {
          draft_digest: draftDigest,
          sources: draftSources,
          proposals: { policy_rules: [] },
          diagnostics: [],
          ...(schema ? { destination_schema: schema } : {}),
        },
      },
    };
  }
  if (request.operation === 'accept' && request.draft && typeof request.draft === 'object') {
    const draftSources = Array.isArray(request.draft.sources) ? request.draft.sources : [];
    const snapshotDigest = 'sha256:' + createHash('sha256')
      .update(canonical({ draft_digest: request.draft.draft_digest || '', sources: draftSources }))
      .digest('hex');
    const schema = request.draft.destination_schema;
    const simulationSchemaDigest = schema && typeof schema === 'object' && schema.origin === 'simulation'
      ? 'sha256:' + createHash('sha256').update(canonical(schema)).digest('hex')
      : null;
    return {
      version: SOURCE_RESPONSE_VERSION,
      ok: true,
      operation: 'accept',
      result: {
        snapshot: {
          version: 'environment-inputs.snapshot.v2',
          digest: snapshotDigest,
          data: {
            snapshot_digest: snapshotDigest,
            snapshot_id: `snapshot-${snapshotDigest.slice(7, 19)}`,
            sources: draftSources.map((src) => ({ pin: src.pin })),
            diagnostics: [],
            ...(simulationSchemaDigest ? { simulation_schema_digest: simulationSchemaDigest } : {}),
          },
        },
        compiled: {
          agent_environments: [],
          evaluator_inputs: {
            policies: [],
            records: [],
            references: draftSources.map((src) => ({
              source_id: src.pin?.source_id || '',
              documents: (src.statements || []).map((st) => st.text),
            })),
            rules: [],
          },
        },
      },
    };
  }
  return null;
}

function lookupFile(sandboxId, path) {
  const files = sandboxes.get(sandboxId)?.files;
  const kept = uploads.get(`${sandboxId}:${path}`);
  return files?.get(path)
    ?? (kept === undefined ? undefined : Buffer.from(kept))
    ?? (Object.hasOwn(FILES, path) ? Buffer.from(JSON.stringify(FILES[path])) : undefined);
}

function unquoteShellWord(word) {
  if (!word.startsWith("'")) return word;
  return word.slice(1, -1).replace(/'"'"'/g, "'");
}

function cappedFileHeadResponse(sandboxId, command) {
  if (typeof command !== 'string' || !command.includes('echo futureagi-path-absent; exit 1;;')) return null;
  const match = command.match(/head -c (\d+) ('(?:[^']|'"'"')*'|[^\s>]+) >"\$t"/);
  if (!match) return null;
  const cutLimit = Number(match[1]);
  const path = unquoteShellWord(match[2]);
  const content = lookupFile(sandboxId, path);
  if (content === undefined) return { exitCode: 1, result: 'futureagi-path-absent\n' };
  const cut = content.subarray(0, cutLimit);
  return { exitCode: 0, result: `${cut.length}\n${cut.toString('base64')}\n` };
}

// Bytes, not strings: the benchmark fixture output is a binary archive.
function multipart(sandboxId, paths) {
  const boundary = `e2e-${randomUUID()}`;
  const parts = [];
  for (const path of paths) {
    // The benchmark fixture's own files, then a kept command id, then the reading files.
    const content = lookupFile(sandboxId, path);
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
  // Published only on loopback by docker-compose.e2e.yml.
  if (path === '/journal' && req.method === 'GET') return reply(res, 200, { journal });
  if (path === '/calls' && req.method === 'GET') return reply(res, 200, { calls });
  if (path === '/model-calls' && req.method === 'GET') return reply(res, 200, { modelCalls });
  if (path === '/reading-inspections' && req.method === 'GET') {
    return reply(res, 200, { inspections: readingInspections });
  }
  // The same call again on a reading sandbox's token, e.g. after its run ended.
  if (path === '/model-calls/replay' && req.method === 'POST') {
    const { sandboxId } = JSON.parse((await readBody(req)).toString() || '{}');
    const grant = modelGrants.get(sandboxId);
    if (!grant) return reply(res, 404, { message: 'no model call for that sandbox' });
    return reply(res, 200, await callModel(grant));
  }
  if (path === '/model-calls/replay-direct' && req.method === 'POST') {
    const { sandboxId } = JSON.parse((await readBody(req)).toString() || '{}');
    const grant = directModelGrants.get(sandboxId);
    if (!grant) return reply(res, 404, { message: 'no direct gateway key for that sandbox' });
    return reply(res, 200, await callDirectModel(grant));
  }
  if (path === '/reading-route/hold' && req.method === 'POST') {
    const body = JSON.parse((await readBody(req)).toString() || '{}');
    const name = String(body.name || '').trim();
    if (!name) return reply(res, 400, { message: 'name is required' });
    const swapDeadDirectGateway = Boolean(body.swapDeadDirectGateway);
    const swapStalledDirectGateway = Boolean(body.swapStalledDirectGateway);
    const rawTimeout = body.connectTimeoutSeconds;
    const connectTimeoutSeconds = (
      typeof rawTimeout === 'number' && Number.isFinite(rawTimeout) && rawTimeout > 0
        ? rawTimeout
        : undefined
    );
    readingRouteHolds.set(name, {
      swapDeadDirectGateway,
      swapStalledDirectGateway,
      connectTimeoutSeconds,
    });
    return reply(res, 200, {
      armed: true,
      name,
      swapDeadDirectGateway,
      swapStalledDirectGateway,
      ...(connectTimeoutSeconds !== undefined ? { connectTimeoutSeconds } : {}),
    });
  }
  if (path === '/reading-route/release' && req.method === 'POST') {
    const { sandboxId } = JSON.parse((await readBody(req)).toString() || '{}');
    if (!sandboxId) return reply(res, 400, { message: 'sandboxId is required' });
    const id = String(sandboxId);
    const released = await releaseHeldSandbox(id);
    const insp = readingInspections.find((one) => one.sandboxId === id);
    return reply(res, 200, { released, sandboxId: id, holdTimedOut: Boolean(insp?.holdTimedOut) });
  }
  // Hold a specific agent version's reading command in flight while a flow inspects its live logs.
  if (path === '/reading-hold' && req.method === 'POST') {
    const { versionId } = JSON.parse((await readBody(req)).toString() || '{}');
    if (typeof versionId !== 'string' || !versionId) {
      return reply(res, 400, { message: 'versionId is required' });
    }
    heldReadings.set(versionId, Date.now() + READING_HOLD_TTL_MS);
    return reply(res, 200, { held: true, versionId });
  }
  if (path === '/reading-hold' && req.method === 'DELETE') {
    const raw = (await readBody(req)).toString();
    const versionId = url.searchParams.get('versionId') || (raw ? JSON.parse(raw).versionId : '');
    if (typeof versionId !== 'string' || !versionId) {
      return reply(res, 400, { message: 'versionId is required' });
    }
    heldReadings.delete(versionId);
    return reply(res, 200, { held: false, versionId });
  }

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
      if (heldCommands.has(id)) await releaseHeldSandbox(id);
      sandboxes.delete(id);
      return reply(res, 200, sandbox(id, {}, 'destroyed'));
    }
    if (!sandboxes.has(id)) return reply(res, 404, { message: 'sandbox not found', statusCode: 404 });
    return reply(res, 200, sandbox(id, sandboxes.get(id).labels));
  }

  const toolbox = path.match(/^\/toolbox\/([^/]+)(\/.*)$/);
  if (toolbox) {
    const [, sandboxId, route] = toolbox;
    const box = sandboxes.get(sandboxId);
    const record = (body) => journal.push({
      sandboxId, jobId: box?.labels['futureagi.job'] ?? null,
      command: body.command, sequence: journal.length,
    });
    if (route === '/process/session' && req.method === 'POST') {
      const body = JSON.parse((await readBody(req)).toString() || '{}');
      const isReading = body.sessionId === READING_SESSION;
      if (!isReading && !bundleSandboxes.has(sandboxId) && !box?.action) {
        return reply(res, 404, { message: 'process sessions are not mocked' });
      }
      // The pinned benchmark job gets only its entrypoint session.
      if (!isReading && !bundleSandboxes.has(sandboxId) && body.sessionId !== SESSION) {
        return reply(res, 404, { message: 'process sessions are not mocked' });
      }
      sessions.set(`${sandboxId}:${body.sessionId}`, []);
      return reply(res, 200, { sessionId: body.sessionId });
    }
    const session = route.match(/^\/process\/session\/([^/]+)(?:\/(.*))?$/);
    if (session) {
      const [, sessionId, action] = session;
      const key = `${sandboxId}:${sessionId}`;
      if (!sessions.has(key)) return reply(res, 404, { message: 'session not found' });
      if (action === 'exec' && req.method === 'POST') {
        const body = JSON.parse((await readBody(req)).toString());
        record(body);
        const cmdId = randomUUID();
        const isReading = sessionId === READING_SESSION;
        let holdActive = false;
        if (isReading) {
          const secrets = readingSecrets.get(sandboxId) ?? {};
          const directGrant = directModelGrants.get(sandboxId);
          const grant = modelGrants.get(sandboxId);
          const cmdExports = parseCommandExports(body.command);
          addValueHashes(sandboxId, cmdExports);
          const rawCmd = String(body.command || '');
          const jobName = readingJobNames.get(sandboxId) ?? null;
          const hold = jobName ? readingRouteHolds.get(jobName) : undefined;
          const existingInspection = readingInspections.find((one) => one.sandboxId === sandboxId);
          const inspection = existingInspection ?? {
            sandboxId,
            labels: box?.labels ?? {},
            jobName,
            secretsKeys: Object.keys(secrets).sort(),
            commandExportNames: Object.keys(cmdExports).sort(),
            commandContainsDirectNames: rawCmd.includes(DIRECT_URL_ENV) || rawCmd.includes(DIRECT_KEY_ENV),
            commandContainsDirectKeyValue: Boolean(directGrant?.token && rawCmd.includes(directGrant.token)),
            keyKind: grant?.token ? (grant.token.startsWith('fagi_ep_rd_') ? 'run-token' : 'other') : 'none',
            directKeyKind: directGrant?.token ? 'gateway-key' : 'none',
            runTokenHash: grant?.token ? sha256(grant.token) : null,
            directKeyHash: directGrant?.token ? sha256(directGrant.token) : null,
            uploadedValueHashes: [...(uploadedValueHashesBySandbox.get(sandboxId) ?? [])].sort(),
            directLiveCall: null,
            held: false,
            holdTimedOut: false,
            routeSession: null,
          };
          if (!existingInspection) readingInspections.push(inspection);

          if (hold && READING_ROUTE_URL) {
            readingRouteHolds.delete(jobName);
            holdActive = true;
            inspection.held = true;
            inspection.routeSession = await startReadingRouteSession(
              sandboxId, secrets, rawCmd, hold,
            );
            const timer = setTimeout(() => { releaseHeldSandbox(sandboxId, { timedOut: true }); }, HOLD_TIMEOUT_MS);
            timer.unref?.();
            heldCommands.set(sandboxId, { sessionKey: key, cmdId, timer });
          } else {
            // The reading harness reaches its model on the run's token; make one such call
            // before the command reports done, while the run (and so the token) is live.
            if (PLATFORM_URL && grant && !grant.called) {
              grant.called = true;
              modelCalls.push({
                sandboxId, labels: box?.labels ?? {},
                keyKind: grant.token.startsWith('fagi_ep_rd_') ? 'run-token' : 'other',
                ...(await callModel(grant)),
              });
            }
            if ((GATEWAY_URL || directGrant?.url) && directGrant && !directGrant.called) {
              directGrant.called = true;
              inspection.directLiveCall = await callDirectModel(directGrant);
            }
          }
        }
        const held = isReading && isReadingHeld(box?.labels['futureagi.agent_version']);
        sessions.get(key).push(
          isReading && !holdActive && !held
            ? { id: cmdId, command: body.command, exitCode: 0 }
            : { id: cmdId, command: body.command }
        );
        // No guest runs in this mock: leave non-reading commands pending, never invent certification success.
        // Only the pinned benchmark job's entrypoint ends, with its constant fixture output (command/ below).
        if (box?.action && sessionId === SESSION
            && body.command?.includes('python -m fi.alk.bench.hosted_benchmark_entrypoint ')) box.cmdId = cmdId;
        return reply(res, 200, { cmdId, output: '', stdout: '', stderr: '' });
      }
      if (req.method === 'GET') {
        if (action?.endsWith('/logs')) return reply(res, 200, { output: '', stdout: '', stderr: '' });
        if (action?.startsWith('command/')) {
          const command = sessions.get(key).find((one) => one.id === action.split('/')[1]);
          if (command && box?.cmdId && command.id === box.cmdId) {
            // The benchmark guest has exited. Its packed output is now readable by the gateway.
            try {
              if (!box.files.has(OUTPUT_FILE)) box.files.set(OUTPUT_FILE, benchmarkOutput(box.action));
            } catch {
              return reply(res, 500, { message: 'could not pack benchmark fixture', statusCode: 500 });
            }
            return reply(res, 200, { id: box.cmdId, command: 'benchmark', exitCode: 0 });
          }
          if (
            command
            && sessionId === READING_SESSION
            && command.exitCode === undefined
            && !heldCommands.has(sandboxId)
            && !isReadingHeld(box?.labels['futureagi.agent_version'])
          ) {
            command.exitCode = 0;
          }
          return command ? reply(res, 200, command) : reply(res, 404, { message: 'command not found' });
        }
        return reply(res, 200, { sessionId, commands: sessions.get(key) });
      }
      if (req.method === 'DELETE') { sessions.delete(key); return reply(res, 200, {}); }
    }
    if (route === '/files/upload' && req.method === 'POST') {
      const body = await readBody(req);
      if (box && url.searchParams.get('path') === SOURCE_REQUEST_FILE) {
        let payloadBuf = body;
        const contentType = req.headers['content-type'] || '';
        if (contentType.startsWith('multipart/form-data')) {
          try {
            const form = await new Response(body, { headers: { 'content-type': contentType } }).formData();
            for (const [, file] of form) {
              if (typeof file !== 'string') {
                payloadBuf = Buffer.from(await file.arrayBuffer());
                break;
              }
            }
          } catch { /* keep raw body */ }
        }
        box.files.set(SOURCE_REQUEST_FILE, payloadBuf);
      }
      return reply(res, 200, {});
    }
    if (route === '/files/bulk-upload' && req.method === 'POST') {
      // The body is read once: the benchmark fixture and the bundle-job reading below both parse it.
      const body = await readBody(req);
      if (box?.labels['futureagi.job']) await receiveUpload(box, body, req.headers['content-type']);
      try {
        const form = await new Response(body, { headers: { 'content-type': req.headers['content-type'] } }).formData();
        for (const [key, value] of form) {
          const index = key.match(/^files\[(\d+)\]\.path$/)?.[1];
          if (index !== undefined && value === COMMAND_ID_FILE) {
            const text = await form.get(`files[${index}].file`).text();
            uploads.set(`${sandboxId}:${value}`, text);
            addValueHashes(sandboxId, text);
          }
          if (index !== undefined && value === SECRETS_FILE) {
            try {
              addValueHashes(sandboxId, JSON.parse(await form.get(`files[${index}].file`).text()));
            } catch { /* not JSON */ }
          }
          if (index !== undefined && value === SIMULATOR_FILE) {
            try {
              const material = JSON.parse(await form.get(`files[${index}].file`).text());
              readingSecrets.set(sandboxId, material);
              addValueHashes(sandboxId, material);
              modelGrants.set(sandboxId, {
                url: String(material.AGENTCC_BASE_URL ?? ''), token: String(material.AGENTCC_API_KEY ?? ''),
                model: String(material.ALK_HARNESS_MODEL ?? ''),
              });
              if (material[DIRECT_URL_ENV] && material[DIRECT_KEY_ENV]) {
                directModelGrants.set(sandboxId, {
                  url: String(material[DIRECT_URL_ENV]),
                  token: String(material[DIRECT_KEY_ENV]),
                  model: String(material.ALK_HARNESS_MODEL ?? ''),
                });
              }
            } catch { /* not the model material */ }
          }
          if (index !== undefined && value === '/work/job.json') {
            try {
              const job = JSON.parse(await form.get(`files[${index}].file`).text());
              addValueHashes(sandboxId, job);
              if (job?.metadata?.provided_bundle === true) bundleSandboxes.add(sandboxId);
              if (typeof job?.metadata?.name === 'string' && job.metadata.name) {
                readingJobNames.set(sandboxId, job.metadata.name);
              }
            } catch { /* not a job document */ }
          }
          if (box && index !== undefined && value === SOURCE_REQUEST_FILE) {
            box.files.set(SOURCE_REQUEST_FILE, Buffer.from(await form.get(`files[${index}].file`).arrayBuffer()));
          }
        }
      } catch {
        // An upload that is not a readable form is accepted and kept nowhere; a throw here would stop the mock.
      }
      return reply(res, 200, {});
    }
    if (route === '/process/execute' && req.method === 'POST') {
      const body = JSON.parse((await readBody(req)).toString());
      record(body);
      const fileHead = cappedFileHeadResponse(sandboxId, body.command);
      if (fileHead !== null) return reply(res, 200, fileHead);
      if (box && typeof body.command === 'string' && body.command.includes('fi.alk.studio.environment_sources')) {
        box.files.delete(SOURCE_RESPONSE_FILE);
        const reqBuf = box.files.get(SOURCE_REQUEST_FILE);
        if (reqBuf) {
          try {
            const response = buildSourceResponse(JSON.parse(reqBuf.toString('utf8')));
            if (response !== null) {
              box.files.set(SOURCE_RESPONSE_FILE, Buffer.from(JSON.stringify(response)));
            }
          } catch { /* leave response absent on malformed request */ }
        }
      }
      return reply(res, 200, { exitCode: 0, result: '' });
    }
    if (route === '/files/bulk-download' && req.method === 'POST') {
      const { paths = [] } = JSON.parse((await readBody(req)).toString() || '{}');
      const { boundary, body } = multipart(sandboxId, paths);
      res.writeHead(200, { 'content-type': `multipart/form-data; boundary=${boundary}` });
      return res.end(body);
    }
  }
  return reply(res, 404, { message: `mock-daytona has no route ${req.method} ${path}`, statusCode: 404 });
});

server.listen(PORT, '0.0.0.0');
