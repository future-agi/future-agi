import http from "node:http";
import { randomUUID } from "node:crypto";

const PORT = Number(process.env.PORT || 8080);
const TOOLBOX =
  process.env.TOOLBOX_URL || `http://mock-daytona:${PORT}/toolbox`;
const READING_DIR = "/work/reading";
// Only the agent-reading session is served here; harness launch sessions
// (e.g. alk-entrypoint in SIM-E2E-067) intentionally 404 so parity launches
// settle deterministically as sandbox_launch_failed on the mock stack.
const READING_SESSION = "agent-reading";

const SCAN = {
  schema_version: "futureagi.agent-scan.v1",
  status: "found",
  commit_sha: null,
  truncated: false,
  error: null,
  agents: [
    {
      name: "support_agent",
      subfolder: "",
      entry: "main.py",
      framework: { name: "langgraph", version: null, label: null },
      confidence: "high",
      evidence: ["main.py"],
      env_names: ["ACME_API_KEY"],
      estimates: { tools: 0, prompt_files: 0 },
    },
  ],
};

const AGENT = {
  sdk_version: "e2e-mock",
  agent: {
    schema_version: "1.0",
    type: "chat",
    kind: "source",
    name: "support_agent",
    provider_ref: null,
    behaviour: [
      {
        id: "main",
        shape: "external",
        instructions: "You answer support questions.",
        tools: [],
        transitions: [],
      },
    ],
    tools: [],
    model: null,
    voice: null,
    telephony: [],
    supports: [],
    direction_answer: null,
    gaps: ["flow_not_described"],
    instrumentation: "traceai",
    extension: {},
    setup_hash: `sh1:${"e".repeat(64)}`,
  },
};

const FILES = {
  [`${READING_DIR}/agents.json`]: SCAN,
  [`${READING_DIR}/agent.json`]: AGENT,
  [`${READING_DIR}/contract.json`]: {},
  [`${READING_DIR}/cost.json`]: {},
};

const sandboxes = new Map();
const sessions = new Map();
const calls = [];

function reply(res, status, body) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

function errorReply(res, status, message, path) {
  return reply(res, status, {
    message,
    path,
    statusCode: status,
    timestamp: new Date().toISOString(),
  });
}

function empty(res, status) {
  res.writeHead(status);
  res.end();
}

async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return Buffer.concat(chunks);
}

async function readJson(req) {
  const raw = (await readBody(req)).toString();
  if (!raw) return {};
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

function decodeSegment(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return null;
  }
}

function sandbox(id, labels = {}, state = "started") {
  return {
    id,
    organizationId: "e2e-org",
    name: id,
    user: "svc-control",
    env: {},
    labels,
    public: false,
    networkBlockAll: false,
    target: "e2e",
    cpu: 1,
    gpu: 0,
    memory: 1,
    disk: 1,
    state,
    toolboxProxyUrl: TOOLBOX,
  };
}

function multipart(paths) {
  const boundary = `e2e-${randomUUID()}`;
  const parts = paths.map((path) => {
    const content = FILES[path];
    if (content === undefined) {
      return (
        `--${boundary}\r\nContent-Disposition: form-data; name="error"; filename="${path}"\r\n` +
        "Content-Type: application/json\r\n\r\n" +
        JSON.stringify({
          message: `no such file: ${path}`,
          statusCode: 404,
          code: "FILE_NOT_FOUND",
        }) +
        "\r\n"
      );
    }
    return (
      `--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="${path}"\r\n` +
      "Content-Type: application/octet-stream\r\n\r\n" +
      JSON.stringify(content) +
      "\r\n"
    );
  });
  return {
    boundary,
    body: Buffer.from(parts.join("") + `--${boundary}--\r\n`),
  };
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://localhost:${PORT}`);
  const path = url.pathname;
  calls.push(`${req.method} ${path}`);
  if (path === "/health") return reply(res, 200, { ok: true });
  if (path === "/calls" && req.method === "GET")
    return reply(res, 200, { calls });

  if (path === "/api/sandbox" && req.method === "POST") {
    const body = await readJson(req);
    if (body === null) return errorReply(res, 400, "invalid json body", path);
    const id = `e2e-${randomUUID()}`;
    sandboxes.set(id, body.labels || {});
    return reply(res, 200, sandbox(id, body.labels));
  }
  const control = path.match(/^\/api\/sandbox\/([^/]+)(\/toolbox-proxy-url)?$/);
  if (control) {
    const id = decodeSegment(control[1]);
    if (id === null) return errorReply(res, 400, "invalid sandbox id", path);
    const proxy = control[2];
    if (proxy) return reply(res, 200, { url: TOOLBOX });
    if (req.method === "DELETE") {
      sandboxes.delete(id);
      sessions.delete(id);
      return reply(res, 200, sandbox(id, {}, "destroyed"));
    }
    if (!sandboxes.has(id))
      return errorReply(res, 404, "sandbox not found", path);
    return reply(res, 200, sandbox(id, sandboxes.get(id)));
  }

  const toolbox = path.match(/^\/toolbox\/([^/]+)(\/.*)$/);
  if (toolbox) {
    const sandboxId = decodeSegment(toolbox[1]);
    if (sandboxId === null)
      return errorReply(res, 400, "invalid sandbox id", path);
    const route = toolbox[2];
    if (route === "/files/bulk-upload" && req.method === "POST") {
      await readBody(req);
      return reply(res, 200, {});
    }
    if (route === "/process/execute" && req.method === "POST") {
      await readBody(req);
      return reply(res, 200, { exitCode: 0, result: "" });
    }
    if (route === "/process/session" && req.method === "POST") {
      if (!sandboxes.has(sandboxId))
        return errorReply(res, 404, "sandbox not found", path);
      const body = await readJson(req);
      if (body === null) return errorReply(res, 400, "invalid json body", path);
      const { sessionId } = body;
      if (typeof sessionId !== "string" || !sessionId) {
        return errorReply(res, 400, "sessionId is required", path);
      }
      if (sessionId !== READING_SESSION) {
        return errorReply(
          res,
          404,
          `mock-daytona does not serve session ${sessionId}`,
          path,
        );
      }
      let sandboxSessions = sessions.get(sandboxId);
      if (!sandboxSessions) {
        sandboxSessions = new Map();
        sessions.set(sandboxId, sandboxSessions);
      }
      if (sandboxSessions.has(sessionId)) {
        return errorReply(
          res,
          409,
          `session already exists: ${sessionId}`,
          path,
        );
      }
      sandboxSessions.set(sessionId, new Map());
      return empty(res, 201);
    }
    const sessionRoute = route.match(/^\/process\/session\/([^/]+)$/);
    if (sessionRoute) {
      if (!sandboxes.has(sandboxId))
        return errorReply(res, 404, "sandbox not found", path);
      const sessionId = decodeSegment(sessionRoute[1]);
      if (sessionId === null)
        return errorReply(res, 400, "invalid session id", path);
      const sandboxSessions = sessions.get(sandboxId);
      const session = sandboxSessions?.get(sessionId);
      if (!session) {
        return errorReply(res, 404, `session not found: ${sessionId}`, path);
      }
      if (req.method === "GET") {
        const commands = Array.from(
          session.values(),
          ({ id, command, exitCode }) => ({
            id,
            command,
            exitCode,
          }),
        );
        return reply(res, 200, { sessionId, commands });
      }
      if (req.method === "DELETE") {
        sandboxSessions.delete(sessionId);
        return empty(res, 204);
      }
    }
    const sessionExec = route.match(/^\/process\/session\/([^/]+)\/exec$/);
    if (sessionExec && req.method === "POST") {
      if (!sandboxes.has(sandboxId))
        return errorReply(res, 404, "sandbox not found", path);
      const sessionId = decodeSegment(sessionExec[1]);
      if (sessionId === null)
        return errorReply(res, 400, "invalid session id", path);
      const session = sessions.get(sandboxId)?.get(sessionId);
      if (!session) {
        return errorReply(res, 404, `session not found: ${sessionId}`, path);
      }
      const body = await readJson(req);
      if (body === null) return errorReply(res, 400, "invalid json body", path);
      if (typeof body.command !== "string") {
        return errorReply(res, 400, "command is required", path);
      }
      const isAsync = Boolean(body.runAsync ?? body.async);
      const cmdId = `cmd-${randomUUID()}`;
      session.set(cmdId, {
        id: cmdId,
        command: body.command,
        exitCode: 0,
        output: "",
        stdout: "",
        stderr: "",
      });
      return reply(res, isAsync ? 202 : 200, {
        cmdId,
        exitCode: isAsync ? null : 0,
        output: "",
        stdout: "",
        stderr: "",
      });
    }
    const sessionCommand = route.match(
      /^\/process\/session\/([^/]+)\/command\/([^/]+)(\/logs)?$/,
    );
    if (sessionCommand && req.method === "GET") {
      if (!sandboxes.has(sandboxId))
        return errorReply(res, 404, "sandbox not found", path);
      const sessionId = decodeSegment(sessionCommand[1]);
      const commandId = decodeSegment(sessionCommand[2]);
      if (sessionId === null || commandId === null) {
        return errorReply(res, 400, "invalid session or command id", path);
      }
      const wantsLogs = Boolean(sessionCommand[3]);
      const cmd = sessions.get(sandboxId)?.get(sessionId)?.get(commandId);
      if (!cmd) {
        return errorReply(res, 404, `command not found: ${commandId}`, path);
      }
      if (wantsLogs) {
        return reply(res, 200, {
          output: cmd.output,
          stdout: cmd.stdout,
          stderr: cmd.stderr,
        });
      }
      return reply(res, 200, {
        id: cmd.id,
        command: cmd.command,
        exitCode: cmd.exitCode,
      });
    }
    if (route === "/files/bulk-download" && req.method === "POST") {
      const bodyJson = await readJson(req);
      if (bodyJson === null)
        return errorReply(res, 400, "invalid json body", path);
      const { paths = [] } = bodyJson;
      const { boundary, body } = multipart(paths);
      res.writeHead(200, {
        "content-type": `multipart/form-data; boundary=${boundary}`,
      });
      return res.end(body);
    }
  }
  return errorReply(
    res,
    404,
    `mock-daytona has no route ${req.method} ${path}`,
    path,
  );
});

server.listen(PORT, "0.0.0.0");
