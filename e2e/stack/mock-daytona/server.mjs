import http from 'node:http';
import { randomUUID } from 'node:crypto';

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
const journal = [];
const sessions = new Map();
// The gateway reads back the entrypoint's command id to poll it (hosted_harness_gateway.py);
// keep only that small file, never uploaded bundles.
const COMMAND_ID_FILE = '/run/futureagi/entrypoint-command-id';
const uploads = new Map();
// Sandboxes whose /work/job.json is an uploaded-bundle job. Every other launch keeps
// failing at create_session (404), which SIM-E2E-067's parity check relies on.
const bundleSandboxes = new Set();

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

function multipart(sandboxId, paths) {
  const boundary = `e2e-${randomUUID()}`;
  const parts = paths.map((path) => {
    const content = uploads.get(`${sandboxId}:${path}`) ?? (path in FILES ? JSON.stringify(FILES[path]) : undefined);
    if (content === undefined) {
      return `--${boundary}\r\nContent-Disposition: form-data; name="error"; filename="${path}"\r\n`
        + 'Content-Type: application/json\r\n\r\n'
        + JSON.stringify({ message: `no such file: ${path}`, statusCode: 404, code: 'FILE_NOT_FOUND' }) + '\r\n';
    }
    return `--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="${path}"\r\n`
      + 'Content-Type: application/octet-stream\r\n\r\n' + content + '\r\n';
  });
  return { boundary, body: Buffer.from(parts.join('') + `--${boundary}--\r\n`) };
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://localhost:${PORT}`);
  const path = url.pathname;
  calls.push(`${req.method} ${path}`);
  if (path === '/health') return reply(res, 200, { ok: true });
  // Published only on loopback by docker-compose.e2e.yml.
  if (path === '/journal' && req.method === 'GET') return reply(res, 200, { journal });
  if (path === '/calls' && req.method === 'GET') return reply(res, 200, { calls });

  if (path === '/api/sandbox' && req.method === 'POST') {
    const body = JSON.parse((await readBody(req)).toString() || '{}');
    const id = `e2e-${randomUUID()}`;
    sandboxes.set(id, body.labels || {});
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
    return reply(res, 200, sandbox(id, sandboxes.get(id)));
  }

  const toolbox = path.match(/^\/toolbox\/([^/]+)(\/.*)$/);
  if (toolbox) {
    const [, sandboxId, route] = toolbox;
    const record = (body) => journal.push({
      sandboxId, jobId: sandboxes.get(sandboxId)?.['futureagi.job'] ?? null,
      command: body.command, sequence: journal.length,
    });
    if (route === '/process/session' && req.method === 'POST') {
      if (!bundleSandboxes.has(sandboxId)) return reply(res, 404, { message: 'process sessions are not mocked' });
      const body = JSON.parse((await readBody(req)).toString());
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
        sessions.get(key).push({ id: cmdId, command: body.command });
        // No guest runs in this mock: leave the command pending, never invent certification success.
        return reply(res, 200, { cmdId, output: '' });
      }
      if (req.method === 'GET') {
        if (action?.endsWith('/logs')) return reply(res, 200, { output: '' });
        if (action?.startsWith('command/')) {
          const command = sessions.get(key).find((one) => one.id === action.split('/')[1]);
          return command ? reply(res, 200, command) : reply(res, 404, { message: 'command not found' });
        }
        return reply(res, 200, { sessionId, commands: sessions.get(key) });
      }
      if (req.method === 'DELETE') { sessions.delete(key); return reply(res, 200, {}); }
    }
    if (route === '/files/upload' && req.method === 'POST') {
      await readBody(req);
      return reply(res, 200, {});
    }
    if (route === '/files/bulk-upload' && req.method === 'POST') {
      const form = await new Response(await readBody(req), { headers: { 'content-type': req.headers['content-type'] } }).formData();
      for (const [key, value] of form) {
        const index = key.match(/^files\[(\d+)\]\.path$/)?.[1];
        if (index !== undefined && value === COMMAND_ID_FILE) {
          uploads.set(`${sandboxId}:${value}`, await form.get(`files[${index}].file`).text());
        }
        if (index !== undefined && value === '/work/job.json') {
          try {
            if (JSON.parse(await form.get(`files[${index}].file`).text())?.metadata?.provided_bundle === true) bundleSandboxes.add(sandboxId);
          } catch { /* not a job document */ }
        }
      }
      return reply(res, 200, {});
    }
    if (route === '/process/execute' && req.method === 'POST') {
      const body = JSON.parse((await readBody(req)).toString());
      record(body);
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
