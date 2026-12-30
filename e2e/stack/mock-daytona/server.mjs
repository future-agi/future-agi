import http from 'node:http';
import https from 'node:https';
import { createHash, randomUUID } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

const PORT = Number(process.env.PORT || 8080);
const TOOLBOX = process.env.TOOLBOX_URL || `http://mock-daytona:${PORT}/toolbox`;
const SCALE_MODE = process.env.MOCK_DAYTONA_SCALE_MODE === '1';
const BOOT_MIN_MS = Math.max(0, Math.floor(Number(process.env.MOCK_DAYTONA_BOOT_MIN_MS) || 0));
const BOOT_MAX_MS = Math.max(BOOT_MIN_MS, Math.floor(Number(process.env.MOCK_DAYTONA_BOOT_MAX_MS) || 0));
const ORS_MIN_MS = Math.max(0, Math.floor(Number(process.env.MOCK_DAYTONA_ORS_MIN_MS) || 0));
const ORS_MAX_MS = Math.max(ORS_MIN_MS, Math.floor(Number(process.env.MOCK_DAYTONA_ORS_MAX_MS) || 0));
const TLS_PORT = Number(process.env.MOCK_DAYTONA_TLS_PORT || 8443);
const TLS_CERT = process.env.MOCK_DAYTONA_TLS_CERT || '';
const TLS_KEY = process.env.MOCK_DAYTONA_TLS_KEY || '';
const PREVIEW_ORIGIN = (process.env.MOCK_DAYTONA_PREVIEW_ORIGIN || `https://mock-daytona:${TLS_PORT}`).replace(/\/$/, '');
const MAX_SCALE_LOG_ENTRIES = Math.max(1, Math.floor(Number(process.env.MOCK_DAYTONA_MAX_LOG_ENTRIES) || 10000));
const READING_DIR = '/work/reading';
// Only the agent-reading session (plus pinned benchmark / uploaded-bundle sessions below)
// is served here; other harness launch sessions intentionally 404 for SIM-E2E-067 parity.
const READING_SESSION = 'agent-reading';
const RL_SERVE_SESSION = 'rl-serve';
const CAPABILITIES_FILE = '/run/futureagi/capabilities.json';

function createPrng(rawSeed) {
  let state = 2166136261 >>> 0;
  const text = String(rawSeed ?? '0');
  for (let i = 0; i < text.length; i++) {
    state ^= text.charCodeAt(i);
    state = Math.imul(state, 16777619) >>> 0;
  }
  if (!state) state = 1;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const scaleRng = createPrng(process.env.MOCK_DAYTONA_SEED ?? 'scale');
const nextDelayMs = (minMs, maxMs) => (maxMs <= 0 ? 0 : minMs + Math.floor(scaleRng() * (maxMs - minMs + 1)));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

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
let journalSeq = 0;
const sessions = new Map();

function appendBounded(list, item) {
  list.push(item);
  if (SCALE_MODE && list.length > MAX_SCALE_LOG_ENTRIES) {
    list.splice(0, list.length - MAX_SCALE_LOG_ENTRIES);
  }
}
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
const modelGrants = new Map();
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
const MODEL_PROBE = 'e2e reading sandbox model probe';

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

// Sensitive capabilities and job metadata stay in memory only and are never journaled.
const scaleJobs = new Map();
const scaleCapabilities = new Map();
const scaleTimers = new Map();

const SHELL_VALUE_RE = `(?:'(?:[^']|'"'"')*'|"(?:[^"\\\\]|\\\\.)*"|\\S+)`;
const REDACT_ENV_RE = new RegExp(
  `(ALK_SANDBOX_TOKEN|AGENTCC_API_KEY|ALK_AUTHORING_GATEWAY_API_KEY|ALK_CLAUDE_GATEWAY_API_KEY)=(${SHELL_VALUE_RE})`,
  'g',
);
const RL_TOKEN_RE = new RegExp(`ALK_SANDBOX_TOKEN=(${SHELL_VALUE_RE})`);
const MAX_EVENT_BATCH = 100;

function redactCommandForJournal(command) {
  if (typeof command !== 'string') return command;
  return command.replace(REDACT_ENV_RE, '$1=[REDACTED]');
}

function platformUrlFor(rawUrl) {
  const parsed = new URL(rawUrl);
  return `${PLATFORM_URL.replace(/\/$/, '')}${parsed.pathname}${parsed.search}`;
}

function canonicalDigest(value) {
  return 'sha256:' + createHash('sha256').update(canonical(value)).digest('hex');
}

function parseJobScenarios(job) {
  const raw = Array.isArray(job?.metadata?.execution_manifest)
    ? job.metadata.execution_manifest
    : Array.isArray(job?.scenarios)
      ? job.scenarios
      : Array.isArray(job?.executions)
        ? job.executions
        : [];
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const scenarioKey = String(item.execution_key ?? item.scenario_key ?? item.key ?? '').trim();
    const scenarioId = String(item.scenario_id ?? item.id ?? '').trim();
    if (scenarioKey && scenarioId) out.push({ scenario_key: scenarioKey, scenario_id: scenarioId });
  }
  return out;
}

function addScaleTimer(sandboxId, cancelFn) {
  let set = scaleTimers.get(sandboxId);
  if (!set) {
    set = new Set();
    scaleTimers.set(sandboxId, set);
  }
  set.add(cancelFn);
}

function removeScaleTimer(sandboxId, cancelFn) {
  const set = scaleTimers.get(sandboxId);
  if (!set) return;
  set.delete(cancelFn);
  if (set.size === 0) scaleTimers.delete(sandboxId);
}

async function runScaleHarnessLifecycle(sandboxId, cmdEntry) {
  const cap = scaleCapabilities.get(sandboxId);
  const job = scaleJobs.get(sandboxId) || {};
  const delayMs = nextDelayMs(BOOT_MIN_MS, BOOT_MAX_MS);
  if (delayMs > 0) {
    const aborted = await new Promise((resolve) => {
      let cancelFn;
      const timer = setTimeout(() => {
        removeScaleTimer(sandboxId, cancelFn);
        resolve(false);
      }, delayMs);
      cancelFn = () => {
        clearTimeout(timer);
        removeScaleTimer(sandboxId, cancelFn);
        resolve(true);
      };
      addScaleTimer(sandboxId, cancelFn);
    });
    if (aborted || !sandboxes.has(sandboxId)) return;
  }
  if (!sandboxes.has(sandboxId)) return;
  if (!cap || !PLATFORM_URL) {
    cmdEntry.exitCode = 0;
    return;
  }
  const authHeaders = {
    Authorization: `Bearer ${cap.token}`,
    'X-Harness-Fence': cap.fence,
  };
  const postJson = async (url, payload) => {
    const resp = await fetch(platformUrlFor(url), {
      method: 'POST',
      headers: { ...authHeaders, 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(20_000),
    });
    if (!resp.ok) throw new Error(`callback ${resp.status} for ${url}`);
    return resp;
  };
  const putArtifact = async (kind, bytes, contentType, scenarioKey = null) => {
    const buf = Buffer.isBuffer(bytes) ? bytes : Buffer.from(bytes, 'utf8');
    const hex = createHash('sha256').update(buf).digest('hex');
    const baseArtifacts = cap.endpoints.artifacts.replace(/\/$/, '');
    const headers = {
      ...authHeaders,
      'Content-Type': contentType,
      'X-Artifact-Kind': kind,
      'X-Artifact-Size': String(buf.length),
      ...(scenarioKey ? { 'X-Scenario-Key': scenarioKey } : {}),
    };
    const resp = await fetch(platformUrlFor(`${baseArtifacts}/${hex}/`), {
      method: 'PUT',
      headers,
      body: buf,
      signal: AbortSignal.timeout(20_000),
    });
    if (!resp.ok) throw new Error(`artifact PUT ${resp.status} for ${kind}`);
    return {
      artifact_id: `sha256:${hex}`,
      kind,
      size: buf.length,
      ...(scenarioKey ? { scenario_key: scenarioKey } : {}),
    };
  };

  try {
    let scenarios = parseJobScenarios(job);
    const meta = job.metadata && typeof job.metadata === 'object' ? job.metadata : {};
    const nonBuildMeta = Boolean(
      meta.simulation_only
      || meta.certify_only
      || meta.adaptation
      || meta.design
      || meta.customization
      || meta.benchmark_job,
    );
    const rawScenarioCount = Number(job.scenario_count);
    let isBuildJob = false;
    if (
      scenarios.length === 0
      && !nonBuildMeta
      && cap.endpoints?.scenarios
      && Number.isFinite(rawScenarioCount)
      && rawScenarioCount > 0
    ) {
      isBuildJob = true;
      const scenarioCount = Math.max(1, Math.floor(rawScenarioCount));
      const personas = Array.from({ length: scenarioCount }, (_, idx) => ({
        scenario_key: `scale-scenario-${idx + 1}`,
        name: `Scale Scenario ${idx + 1}`,
        role: 'customer',
        situation: `Customer asks synthetic scale question ${idx + 1}.`,
        outcome: 'Agent answers clearly and accurately.',
      }));
      const provResp = await postJson(cap.endpoints.scenarios, {
        operation: 'provision',
        name: `scale-build-${String(cap.job_id || sandboxId).slice(0, 8)}`,
        modality: 'text',
        description: 'Synthetic scale harness build',
        agent_name: 'scale-agent',
        personas,
      });
      const provBody = await provResp.json();
      const provisioned = Array.isArray(provBody?.result?.scenarios) ? provBody.result.scenarios : [];
      scenarios = provisioned
        .map((sc) => ({
          scenario_key: String(sc.scenario_key || '').trim(),
          scenario_id: String(sc.scenario_id || '').trim(),
        }))
        .filter((sc) => sc.scenario_key && sc.scenario_id);
      if (scenarios.length !== scenarioCount) {
        throw new Error(`provision returned ${scenarios.length} scenarios, expected ${scenarioCount}`);
      }
      const box = sandboxes.get(sandboxId);
      if (!box) return;
      const contractDoc = {
        schema_version: '1.0',
        agent_name: 'scale-agent',
        modality: 'text',
        type: 'chat',
        summary: 'Synthetic scale harness agent',
      };
      const scenarioDocs = personas.map((p) => ({
        scenario_key: p.scenario_key,
        name: p.name,
        role: p.role,
        situation: p.situation,
        outcome: p.outcome,
        instruction: p.situation,
        tests: p.outcome,
      }));
      const bundleManifest = {
        schema_version: 'futureagi.bundle.v2',
        status: 'ready',
        digest: canonicalDigest({ contract: contractDoc, scenarios: scenarioDocs }),
      };
      const contractBytes = Buffer.from(JSON.stringify(contractDoc), 'utf8');
      const scenariosBytes = Buffer.from(JSON.stringify(scenarioDocs), 'utf8');
      const bundleBytes = Buffer.from(JSON.stringify(bundleManifest), 'utf8');
      const archiveEntries = {
        'contract.json': contractBytes,
        'scenarios.json': scenariosBytes,
      };
      for (const doc of scenarioDocs) {
        archiveEntries[`scenarios/${doc.scenario_key}/scenario.json`] = Buffer.from(
          JSON.stringify(doc),
          'utf8',
        );
      }
      box.files.set('/work/authoring/contract.json', contractBytes);
      box.files.set('/work/bundle/manifest.json', bundleBytes);
      box.files.set('/work/authoring/scenarios.json', scenariosBytes);
      box.files.set('/work/suite-scenarios.json', scenariosBytes);
      box.files.set('/tmp/authoring-rerun.tar.gz', tarGz(archiveEntries));
    }
    const artifactLevel = String(job.artifact_level || job.artifacts?.level || job.metadata?.artifact_level || 'traces');
    let seq = 1;
    const makeEvent = (stage, type, payload) => ({
      event_id: `evt_${cap.attempt_id.replace(/-/g, '').slice(0, 12)}_${seq}`,
      job_id: cap.job_id,
      attempt_id: cap.attempt_id,
      attempt_number: cap.attempt_number,
      sequence: seq++,
      emitted_at: new Date().toISOString(),
      stage,
      type,
      payload,
      digest: canonicalDigest(payload),
    });

    const startEvents = [
      makeEvent('running', 'stage_changed', { from: 'queued', to: 'running' }),
      ...scenarios.map((sc) => makeEvent('running', 'scenario_started', { scenario_key: sc.scenario_key })),
    ];
    for (let i = 0; i < startEvents.length; i += MAX_EVENT_BATCH) {
      if (!sandboxes.has(sandboxId)) return;
      await postJson(cap.endpoints.events, {
        schema_version: 'futureagi.harness-event.v1',
        events: startEvents.slice(i, i + MAX_EVENT_BATCH),
      });
    }

    if (!sandboxes.has(sandboxId)) return;
    const manifestEntries = [
      await putArtifact('build', JSON.stringify({ status: 'ok', synthetic: true }), 'application/json'),
      await putArtifact('result', JSON.stringify({ status: 'completed', synthetic: true }), 'application/json'),
      await putArtifact('log', 'mock-daytona scale run completed\n', 'text/plain'),
    ];

    if (!isBuildJob) {
      for (const sc of scenarios) {
        if (!sandboxes.has(sandboxId)) return;
        let transcriptArtifactId = null;
        if (artifactLevel !== 'metadata-only') {
          const transcriptEntry = await putArtifact(
            'transcript',
            JSON.stringify([
              { role: 'user', content: `Scale test prompt for ${sc.scenario_key}` },
              { role: 'assistant', content: `Scale test response for ${sc.scenario_key}` },
            ]),
            'application/json',
            sc.scenario_key,
          );
          manifestEntries.push(transcriptEntry);
          transcriptArtifactId = transcriptEntry.artifact_id;
        }
        const endedAt = new Date();
        const startedAt = new Date(endedAt.getTime() - Math.max(10, delayMs));
        const receiptUnsigned = {
          schema_version: 'futureagi.harness-result.v1',
          job_id: cap.job_id,
          attempt_id: cap.attempt_id,
          attempt_number: cap.attempt_number,
          scenario_key: sc.scenario_key,
          scenario_id: sc.scenario_id,
          scenario_attempt: 1,
          world_index: 0,
          status: 'passed',
          sub_goals: [],
          evaluations: [],
          call: {
            started_at: startedAt.toISOString(),
            ended_at: endedAt.toISOString(),
            duration_ms: Math.max(10, endedAt.getTime() - startedAt.getTime()),
            turns: 2,
            transcript_artifact: transcriptArtifactId,
            recording_artifacts: [],
            stop_reason: 'completed',
            script_completed: true,
          },
          failure: null,
        };
        await postJson(cap.endpoints.results, {
          ...receiptUnsigned,
          digest: canonicalDigest(receiptUnsigned),
        });
      }
    }

    if (!sandboxes.has(sandboxId)) return;
    await postJson(cap.endpoints.events, {
      schema_version: 'futureagi.harness-event.v1',
      events: [makeEvent('completed', 'terminal', { stage: 'completed', reason: null })],
    });

    const manifestUnsigned = {
      schema_version: 'futureagi.harness-manifest.v1',
      job_id: cap.job_id,
      attempt_id: cap.attempt_id,
      attempt_number: cap.attempt_number,
      entries: manifestEntries,
      complete: true,
    };
    const manifestUrl = `${cap.endpoints.artifacts.replace(/\/$/, '')}/manifest/`;
    await postJson(manifestUrl, {
      ...manifestUnsigned,
      digest: canonicalDigest(manifestUnsigned),
    });
    cmdEntry.exitCode = 0;
  } catch (error) {
    console.error(`scale harness lifecycle failed for ${sandboxId}: ${error?.message || error}`);
    cmdEntry.exitCode = 1;
  }
}

function reply(res, status, body, extraHeaders = {}) {
  res.writeHead(status, { 'content-type': 'application/json', ...extraHeaders });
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
  const names = Object.keys(files);
  for (const name of names) {
    if (
      !name
      || name.startsWith('/')
      || name.startsWith('-')
      || name.includes('\\')
      || name.split('/').includes('..')
    ) {
      throw new Error(`unsafe tar member name: ${name}`);
    }
  }
  const dir = mkdtempSync(join(tmpdir(), 'benchmark-output-'));
  try {
    for (const [name, bytes] of Object.entries(files)) {
      const target = join(dir, name);
      mkdirSync(dirname(target), { recursive: true });
      writeFileSync(target, bytes);
    }
    return execFileSync('tar', ['-czf', '-', '-C', dir, '--', ...names]);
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
  if (word.startsWith("'") && word.endsWith("'")) {
    return word.slice(1, -1).replace(/'"'"'/g, "'");
  }
  if (word.startsWith('"') && word.endsWith('"')) {
    return word.slice(1, -1).replace(/\\(.)/g, '$1');
  }
  return word;
}

function cappedFileHeadResponse(sandboxId, command) {
  if (typeof command !== 'string' || !command.includes('echo futureagi-path-absent; exit 1;;')) return null;
  const match = command.match(/head -c (\d+) ('(?:[^']|'"'"')*'|[^\s>]+) >"\$t"/);
  if (!match) return null;
  const cutLimit = Number(match[1]);
  const rawPath = match[2];
  const path = SCALE_MODE
    ? unquoteShellWord(rawPath)
    : (rawPath.startsWith("'") && rawPath.endsWith("'") ? rawPath.slice(1, -1).replace(/'"'"'/g, "'") : rawPath);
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
  appendBounded(calls, `${req.method} ${path}`);
  if (path === '/health') return reply(res, 200, SCALE_MODE ? { ok: true, scale_mode: true } : { ok: true });
  if (SCALE_MODE && path === '/_debug/sandboxes' && req.method === 'GET') {
    const ids = [...sandboxes.keys()];
    return reply(res, 200, { count: ids.length, sandboxes: ids });
  }
  // Published only on loopback by docker-compose.e2e.yml.
  if (path === '/journal' && req.method === 'GET') return reply(res, 200, { journal });
  if (path === '/calls' && req.method === 'GET') return reply(res, 200, { calls });
  if (path === '/model-calls' && req.method === 'GET') return reply(res, 200, { modelCalls });
  // The same call again on a reading sandbox's token, e.g. after its run ended.
  if (path === '/model-calls/replay' && req.method === 'POST') {
    const { sandboxId } = JSON.parse((await readBody(req)).toString() || '{}');
    const grant = modelGrants.get(sandboxId);
    if (!grant) return reply(res, 404, { message: 'no model call for that sandbox' });
    return reply(res, 200, await callModel(grant));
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
    sandboxes.set(id, { labels: body.labels || {}, files: new Map(), ors: { environment: '', roster: {}, sessionId: '', token: '', moveCount: 0 } });
    return reply(res, 200, sandbox(id, body.labels));
  }
  const signedPreview = path.match(/^\/api\/sandbox\/([^/]+)\/ports\/(\d+)\/signed-preview-url$/);
  if (SCALE_MODE && signedPreview && req.method === 'GET') {
    const [, id, rawPort] = signedPreview;
    if (!sandboxes.has(id)) return reply(res, 404, { message: 'sandbox not found', statusCode: 404 });
    return reply(res, 200, {
      sandboxId: id,
      port: Number(rawPort),
      token: `scale-preview-${id}`,
      url: `${PREVIEW_ORIGIN}/preview/${id}`,
    });
  }
  const control = path.match(/^\/api\/sandbox\/([^/]+)(\/toolbox-proxy-url)?$/);
  if (control) {
    const [, id, proxy] = control;
    if (proxy) return reply(res, 200, { url: TOOLBOX });
    if (req.method === 'DELETE') {
      sandboxes.delete(id);
      if (SCALE_MODE) {
        const timers = scaleTimers.get(id);
        if (timers) {
          for (const cancel of [...timers]) cancel();
          scaleTimers.delete(id);
        }
        scaleJobs.delete(id);
        scaleCapabilities.delete(id);
        bundleSandboxes.delete(id);
        modelGrants.delete(id);
        const prefix = `${id}:`;
        for (const k of [...sessions.keys()]) {
          if (k.startsWith(prefix)) sessions.delete(k);
        }
        for (const k of [...uploads.keys()]) {
          if (k.startsWith(prefix)) uploads.delete(k);
        }
      }
      return reply(res, 200, sandbox(id, {}, 'destroyed'));
    }
    if (!sandboxes.has(id)) return reply(res, 404, { message: 'sandbox not found', statusCode: 404 });
    return reply(res, 200, sandbox(id, sandboxes.get(id).labels));
  }

  const toolbox = path.match(/^\/toolbox\/([^/]+)(\/.*)$/);
  if (toolbox) {
    const [, sandboxId, route] = toolbox;
    const box = sandboxes.get(sandboxId);
    const record = (body) => appendBounded(journal, {
      sandboxId, jobId: box?.labels['futureagi.job'] ?? null,
      command: redactCommandForJournal(body.command), sequence: journalSeq++,
    });
    if (route === '/process/session' && req.method === 'POST') {
      const body = JSON.parse((await readBody(req)).toString() || '{}');
      const isReading = body.sessionId === READING_SESSION;
      const allowScaleSession = SCALE_MODE && (body.sessionId === RL_SERVE_SESSION || body.sessionId === SESSION || bundleSandboxes.has(sandboxId));
      if (!allowScaleSession && !isReading && !bundleSandboxes.has(sandboxId) && !box?.action) {
        return reply(res, 404, { message: 'process sessions are not mocked' });
      }
      // The pinned benchmark job gets only its entrypoint session.
      if (!allowScaleSession && !isReading && !bundleSandboxes.has(sandboxId) && body.sessionId !== SESSION) {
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
        // The reading harness reaches its model on the run's token; make one such call
        // before the command reports done, while the run (and so the token) is live.
        const grant = isReading && PLATFORM_URL ? modelGrants.get(sandboxId) : undefined;
        if (grant && !grant.called) {
          grant.called = true;
          appendBounded(modelCalls, {
            sandboxId, labels: box?.labels ?? {},
            keyKind: grant.token.startsWith('fagi_ep_rd_') ? 'run-token' : 'other',
            ...(await callModel(grant)),
          });
        }
        const held = isReading && isReadingHeld(box?.labels['futureagi.agent_version']);
        const cmdEntry = isReading && !held
          ? { id: cmdId, command: redactCommandForJournal(body.command), exitCode: 0 }
          : { id: cmdId, command: redactCommandForJournal(body.command) };
        const sessionCmds = sessions.get(key);
        if (!sessionCmds) return reply(res, 404, { message: 'session not found' });
        sessionCmds.push(cmdEntry);
        if (SCALE_MODE && box && sessionId === RL_SERVE_SESSION && typeof body.command === 'string') {
          const tokenMatch = body.command.match(RL_TOKEN_RE);
          if (tokenMatch) box.ors.token = unquoteShellWord(tokenMatch[1]);
        }
        // No guest runs in this mock: leave non-reading commands pending, never invent certification success.
        // Only the pinned benchmark job's entrypoint ends, with its constant fixture output (command/ below),
        // or in opt-in scale mode where a synthetic J1 callback lifecycle runs in the background.
        if (box?.action && sessionId === SESSION
            && body.command?.includes('python -m fi.alk.bench.hosted_benchmark_entrypoint ')) box.cmdId = cmdId;
        else if (SCALE_MODE && box && sessionId === SESSION && (scaleCapabilities.has(sandboxId) || bundleSandboxes.has(sandboxId))) {
          void runScaleHarnessLifecycle(sandboxId, cmdEntry);
        }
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
      const uploadPath = url.searchParams.get('path');
      const allowedPaths = SCALE_MODE
        ? [SOURCE_REQUEST_FILE, '/work/job.json', CAPABILITIES_FILE]
        : [SOURCE_REQUEST_FILE];
      if (box && allowedPaths.includes(uploadPath)) {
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
        if (uploadPath === SOURCE_REQUEST_FILE) box.files.set(SOURCE_REQUEST_FILE, payloadBuf);
        else if (SCALE_MODE && uploadPath === '/work/job.json') {
          try {
            const parsedJob = JSON.parse(payloadBuf.toString('utf8'));
            if (parsedJob?.metadata?.provided_bundle === true) bundleSandboxes.add(sandboxId);
            scaleJobs.set(sandboxId, parsedJob);
          } catch { /* not a job document */ }
        } else if (SCALE_MODE && uploadPath === CAPABILITIES_FILE) {
          try { scaleCapabilities.set(sandboxId, JSON.parse(payloadBuf.toString('utf8'))); } catch { /* ignore */ }
        }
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
            uploads.set(`${sandboxId}:${value}`, await form.get(`files[${index}].file`).text());
          }
          if (index !== undefined && value === SIMULATOR_FILE) {
            try {
              const material = JSON.parse(await form.get(`files[${index}].file`).text());
              modelGrants.set(sandboxId, {
                url: String(material.AGENTCC_BASE_URL ?? ''), token: String(material.AGENTCC_API_KEY ?? ''),
                model: String(material.ALK_HARNESS_MODEL ?? ''),
              });
            } catch { /* not the model material */ }
          }
          if (index !== undefined && value === '/work/job.json') {
            try {
              const parsedJob = JSON.parse(await form.get(`files[${index}].file`).text());
              if (parsedJob?.metadata?.provided_bundle === true) bundleSandboxes.add(sandboxId);
              if (SCALE_MODE) scaleJobs.set(sandboxId, parsedJob);
            } catch { /* not a job document */ }
          }
          if (SCALE_MODE && index !== undefined && value === CAPABILITIES_FILE) {
            try {
              scaleCapabilities.set(sandboxId, JSON.parse(await form.get(`files[${index}].file`).text()));
            } catch { /* not a capability document */ }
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
    if (SCALE_MODE && route === '/files/download' && req.method === 'GET') {
      const dlPath = url.searchParams.get('path') || '';
      const content = lookupFile(sandboxId, dlPath);
      if (content === undefined) {
        return reply(res, 404, { message: `no such file: ${dlPath}`, statusCode: 404, code: 'FILE_NOT_FOUND' });
      }
      res.writeHead(200, { 'content-type': 'application/octet-stream' });
      return res.end(content);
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

async function handleOrsPreviewRequest(req, res) {
  const parsedUrl = new URL(req.url, `https://localhost:${TLS_PORT}`);
  const match = parsedUrl.pathname.match(/^\/preview\/([^/]+)(\/.*)?$/);
  if (!match) return reply(res, 404, { detail: 'preview route not found' });
  const [, sandboxId, rawSubPath = '/'] = match;
  const subPath = rawSubPath.replace(/\/+$/, '') || '/';
  const box = sandboxes.get(sandboxId);
  if (!box) return reply(res, 404, { detail: 'sandbox not found' });
  const ors = box.ors;

  if (subPath === '/health' && req.method === 'GET') {
    return reply(res, 200, { status: 'ok', isolation: 'per_user' });
  }
  if (!ors.token || req.headers.authorization !== `Bearer ${ors.token}`) {
    return reply(res, 401, { detail: 'unauthorized' });
  }
  const rawBody = req.method === 'POST' ? (await readBody(req)).toString('utf8') : '';
  let body = {};
  if (rawBody) {
    try { body = JSON.parse(rawBody); } catch { body = {}; }
  }

  if (subPath === '/rl/serve' && req.method === 'POST') {
    ors.environment = String(body.environment || 'scale-env');
    ors.roster = body.roster && typeof body.roster === 'object' ? body.roster : {};
    return reply(res, 200, {
      environment: ors.environment,
      status: 'serving',
      unserved: {},
      speech_tool: 'say',
    });
  }
  if (subPath === '/create_session' && req.method === 'POST') {
    ors.sessionId = `ors-${randomUUID()}`;
    res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
    return res.end(`event: task_id\ndata: ${ors.sessionId}\n\nevent: end\ndata: \n\n`);
  }
  if (subPath === '/ping' && req.method === 'POST') {
    return reply(res, 200, { status: 'ok' });
  }
  if (subPath === '/episode_log' && req.method === 'GET') {
    return reply(res, 200, { rows: [{ level: 'info', message: 'synthetic scale episode log' }] });
  }
  if ((subPath === '/tasks' || subPath.endsWith('/tasks')) && ['GET', 'POST'].includes(req.method)) {
    const keys = Object.keys(ors.roster);
    return reply(res, 200, {
      tasks: keys.length ? keys : ['scale-task-1'],
      env_name: ors.environment || 'scale-env',
    });
  }
  if ((subPath.endsWith('/tools') || subPath.endsWith('/task_tools')) && req.method === 'GET') {
    return reply(res, 200, {
      tools: [{
        name: 'say',
        description: 'Send a response message in the synthetic scale environment.',
        inputSchema: { type: 'object', properties: { text: { type: 'string' } } },
      }],
    });
  }
  if (subPath === '/create' && req.method === 'POST') {
    ors.moveCount = 0;
    ors.activeTask = body.task_spec || 'scale-task-1';
    return reply(res, 200, { sid: req.headers['x-session-id'] || ors.sessionId || sandboxId, status: 'created' });
  }
  if ((subPath === '/prompt' || subPath.endsWith('/prompt')) && ['GET', 'POST'].includes(req.method)) {
    const delayMs = nextDelayMs(ORS_MIN_MS, ORS_MAX_MS);
    if (delayMs > 0) await sleep(delayMs);
    return reply(
      res,
      200,
      { blocks: [{ type: 'text', text: 'Hello, I need help with my scale test order.' }] },
      { 'X-Mock-Delay-Ms': String(delayMs) },
    );
  }
  if ((subPath === '/call' || subPath.endsWith('/call')) && req.method === 'POST') {
    const delayMs = nextDelayMs(ORS_MIN_MS, ORS_MAX_MS);
    if (delayMs > 0) await sleep(delayMs);
    ors.moveCount += 1;
    const finished = Boolean(body.finish) || ors.moveCount >= 5;
    const answer = {
      ok: true,
      output: {
        blocks: [{ type: 'text', text: `Synthetic tool response (step ${ors.moveCount})` }],
        finished,
        ...(finished ? { reward: 1.0, metadata: { futureagi_grading: { graded: true, score: 1.0 } } } : { metadata: {} }),
      },
    };
    res.writeHead(200, {
      'content-type': 'text/event-stream',
      'cache-control': 'no-cache',
      'X-Mock-Delay-Ms': String(delayMs),
    });
    return res.end(`event: end\ndata: ${JSON.stringify(answer)}\n\n`);
  }
  if (subPath === '/delete' && req.method === 'POST') {
    ors.activeTask = null;
    ors.moveCount = 0;
    return reply(res, 200, { status: 'deleted' });
  }
  return reply(res, 404, { detail: `mock-daytona preview has no route ${req.method} ${subPath}` });
}

if (SCALE_MODE && TLS_CERT && TLS_KEY) {
  const tlsServer = https.createServer(
    { cert: readFileSync(TLS_CERT), key: readFileSync(TLS_KEY) },
    (req, res) => {
      handleOrsPreviewRequest(req, res).catch((err) => {
        console.error(`mock-daytona preview error: ${err?.message || err}`);
        if (!res.headersSent) res.writeHead(500, { 'content-type': 'application/json' });
        if (!res.writableEnded) res.end(JSON.stringify({ detail: 'internal preview error' }));
      });
    },
  );
  tlsServer.listen(TLS_PORT, '0.0.0.0');
}
