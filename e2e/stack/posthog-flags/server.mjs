// Test-only stand-in for the PostHog endpoints posthog-js calls from the
// browser (e2e/lib/posthog-flags.ts; e2e/README.md, "PostHog feature flags").
// Pages reach it only in the one Skills cohort that runs with PostHog on,
// through the frontend's same-origin /ingest/ route
// (e2e/stack/posthog-flags/nginx-ingest.conf), which strips the prefix.
// It answers the SDK's flag requests with the flags a flow set through the
// control API, accepts and drops events, and keeps every value in memory.
// Nothing is forwarded to PostHog.
//
// Wire shapes are those of posthog-js 1.360.2 (frontend/package-lock.json):
//   flags   POST /flags/?v=2&_=<ms>&ver=<version>&compression=base64 with the
//           form body data=<base64 of UTF-8 JSON>; the JSON holds distinct_id
//           and groups (posthog-featureflags.js _callFlagsEndpoint, request.js
//           encodePostData). The SDK reads each flag's value as
//           `variant ?? enabled` from the answer's `flags` map and replaces
//           every stored flag with that map (normalizeFlagsResponse,
//           parseFlagsResponse), so an empty map clears them.
//   config  GET /array/<key>/config (JSON) or /array/<key>/config.js (a
//           script), read before the first flag request (remote-config.js).
//   events  any other POST (/e/, /i/v0/e/, /batch/, /s/, ...): 200, dropped.
//
// The routes the SDK calls never answer 4xx or 5xx: a page sees "no flags
// set", never an SDK error. Control routes live under /__e2e/, accept JSON
// only, carry no CORS headers (a page on another origin can neither read nor
// preflight them) and fail closed. The frontend's /ingest/ route answers
// /ingest/__e2e with 404 itself, so a page on the app's origin cannot reach
// them either.
import { createServer } from 'node:http';
import { pathToFileURL } from 'node:url';

const MAX_SDK_BODY = 1024 * 1024;
const MAX_CONTROL_BODY = 64 * 1024;
const MAX_TARGETS = 1024;
const MAX_FLAGS = 100;
const MAX_LOG = 200;
const FLAG_KEY = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$/;
const VARIANT = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$/;
const TARGET_ID = /^[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,199}$/;
const TOKEN = /^[A-Za-z0-9_-]{1,200}$/;

/** Remote config with every lazily loaded SDK feature off, so the SDK has no
 * script to fetch for them, and flags on (remote-config.js `hasFeatureFlags`).
 * An absent key leaves a feature at its default: `sessionRecording` and
 * `surveys` are therefore sent as false, not omitted. */
export const REMOTE_CONFIG = Object.freeze({
  hasFeatureFlags: true,
  sessionRecording: false,
  surveys: false,
  productTours: false,
  heatmaps: false,
  conversations: false,
  capturePerformance: false,
  autocaptureExceptions: false,
  captureDeadClicks: false,
  siteApps: [],
});

// The app enables web vitals in its own init options, so the SDK loads this
// script whatever the remote config says (web-vitals/index.js isEnabled).
// These callbacks record nothing.
const WEB_VITALS_SCRIPT = `(function () {
  var extensions = (window.__PosthogExtensions__ = window.__PosthogExtensions__ || {});
  var ignore = function () {};
  extensions.postHogWebVitalsCallbacks = { onLCP: ignore, onCLS: ignore, onFCP: ignore, onINP: ignore };
})();
`;

const remoteConfigScript = (token) => `(function () {
  window._POSTHOG_REMOTE_CONFIG = window._POSTHOG_REMOTE_CONFIG || {};
  window._POSTHOG_REMOTE_CONFIG[${JSON.stringify(token)}] = ${JSON.stringify({ config: REMOTE_CONFIG, siteApps: [] })};
})();
`;

class ControlError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);

function send(res, status, body, headers = {}) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers });
  res.end(JSON.stringify(body));
}

function script(res, body, headers) {
  // nosniff on the app's pages refuses a script served with any other type.
  res.writeHead(200, { 'Content-Type': 'application/javascript', 'Cache-Control': 'no-store', ...headers });
  res.end(body);
}

/** The page's origin echoed back, so both fetch and credentialed XHR (the
 * SDK's fallback transport sets withCredentials) may read the answer. */
function corsHeaders(req) {
  const origin = req.headers.origin;
  if (typeof origin !== 'string' || !origin) return {};
  return { 'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Credentials': 'true', Vary: 'Origin' };
}

/** The body, or null when it is larger than `limit`. The rest is drained either way. */
async function readBody(req, limit) {
  const chunks = [];
  let size = 0;
  let over = false;
  for await (const chunk of req) {
    if (over) continue;
    size += chunk.length;
    if (size > limit) {
      over = true;
      chunks.length = 0;
      continue;
    }
    chunks.push(chunk);
  }
  return over ? null : Buffer.concat(chunks);
}

async function drain(req) {
  for await (const _chunk of req) {
    // Dropped unread.
  }
}

/** The JSON object a posthog-js request carries: a JSON body, or a form body
 * whose `data` field is base64 of UTF-8 JSON (Compression.Base64) or plain
 * JSON. Null when the body is neither. */
export function decodeSdkBody(raw) {
  const text = Buffer.isBuffer(raw) ? raw.toString('utf8').trim() : String(raw ?? '').trim();
  if (!text) return {};
  try {
    let json = text;
    if (!text.startsWith('{')) {
      const data = new URLSearchParams(text).get('data');
      if (data === null) return null;
      const value = data.trim();
      // encodeURIComponent keeps '+' as %2B; a bare '+' read as a space is restored.
      json = value.startsWith('{') ? value : Buffer.from(value.replace(/ /g, '+'), 'base64').toString('utf8');
    }
    const parsed = JSON.parse(json);
    return isObject(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/** Who a flag request is for: its distinct_id and string-valued groups. */
function identity(body) {
  const distinctId = typeof body?.distinct_id === 'string' ? body.distinct_id : null;
  const groups = {};
  if (isObject(body?.groups)) {
    for (const [type, key] of Object.entries(body.groups)) {
      if (typeof key === 'string' || typeof key === 'number') groups[type] = String(key);
    }
  }
  return { distinctId, groups, organization: groups.organization ?? null };
}

/** The flag answer for these values. A flag set to false is sent as disabled,
 * so the SDK reads false rather than undefined. `featureFlags` and
 * `featureFlagPayloads` repeat the values for SDKs that read the older shape;
 * 1.360.2 rebuilds both from `flags` (posthog-featureflags.js
 * normalizeFlagsResponse). No payloads are served. */
export function flagsAnswer(values) {
  const flags = {};
  const featureFlags = {};
  for (const [key, value] of Object.entries(values)) {
    const enabled = value !== false;
    flags[key] = {
      key,
      enabled,
      ...(typeof value === 'string' ? { variant: value } : {}),
      reason: {
        code: enabled ? 'condition_match' : 'no_condition_match',
        description: 'Set by the E2E flags mock',
      },
      metadata: { id: 0, version: 0 },
    };
    featureFlags[key] = value;
  }
  return { flags, featureFlags, featureFlagPayloads: {} };
}

function parseTarget(target) {
  if (target === 'default') return { kind: 'default', id: null };
  if (isObject(target)) {
    const keys = Object.keys(target);
    if (keys.length === 1 && keys[0] === 'distinctId' && typeof target.distinctId === 'string' && TARGET_ID.test(target.distinctId)) {
      return { kind: 'distinctId', id: target.distinctId };
    }
    if (keys.length === 1 && keys[0] === 'organization' && typeof target.organization === 'string' && TARGET_ID.test(target.organization)) {
      return { kind: 'organization', id: target.organization };
    }
  }
  throw new ControlError(400, 'target must be "default", {"distinctId": id} or {"organization": id}');
}

function parseFlags(flags) {
  if (!isObject(flags)) throw new ControlError(400, 'flags must be an object of flag key to true, false or a variant');
  const entries = Object.entries(flags);
  if (entries.length > MAX_FLAGS) throw new ControlError(400, `at most ${MAX_FLAGS} flags per target`);
  for (const [key, value] of entries) {
    if (!FLAG_KEY.test(key)) throw new ControlError(400, `invalid flag key ${JSON.stringify(key)}`);
    if (typeof value !== 'boolean' && !(typeof value === 'string' && VARIANT.test(value))) {
      throw new ControlError(400, `flag ${key} must be true, false or a variant name`);
    }
  }
  return Object.fromEntries(entries);
}

function requireKeys(body, required, optional = []) {
  const allowed = new Set([...required, ...optional]);
  if (!required.every((key) => key in body) || !Object.keys(body).every((key) => allowed.has(key))) {
    throw new ControlError(400, `expected exactly the fields ${[...allowed].join(', ')}`);
  }
}

export function createFlagsHandler() {
  const state = { defaults: {}, distinctIds: new Map(), organizations: new Map(), requests: [], seq: 0 };

  const resolve = ({ distinctId, organization }) => {
    const matched = ['default'];
    const values = { ...state.defaults };
    if (organization !== null && state.organizations.has(organization)) {
      Object.assign(values, state.organizations.get(organization));
      matched.push('organization');
    }
    if (distinctId !== null && state.distinctIds.has(distinctId)) {
      Object.assign(values, state.distinctIds.get(distinctId));
      matched.push('distinctId');
    }
    return { values, matched };
  };

  const setTarget = (target, flags) => {
    if (target.kind === 'default') {
      state.defaults = flags;
      return;
    }
    const map = target.kind === 'distinctId' ? state.distinctIds : state.organizations;
    if (Object.keys(flags).length === 0) {
      map.delete(target.id);
      return;
    }
    if (!map.has(target.id) && state.distinctIds.size + state.organizations.size >= MAX_TARGETS) {
      throw new ControlError(429, `at most ${MAX_TARGETS} distinct ids and organizations; reset the ones a flow set`);
    }
    map.set(target.id, flags);
  };

  const resetTarget = (target) => {
    if (target.kind === 'default') state.defaults = {};
    else (target.kind === 'distinctId' ? state.distinctIds : state.organizations).delete(target.id);
  };

  const snapshot = () => ({
    defaults: state.defaults,
    distinctIds: Object.fromEntries(state.distinctIds),
    organizations: Object.fromEntries(state.organizations),
    requests: state.requests,
  });

  async function sdk(req, res, url) {
    const headers = corsHeaders(req);
    if (req.method === 'OPTIONS') {
      res.writeHead(204, {
        ...headers,
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers': req.headers['access-control-request-headers'] || 'Content-Type',
        'Access-Control-Max-Age': '600',
      });
      return res.end();
    }
    const path = url.pathname;
    const flagsRoute = path.match(/^\/(flags|decide)\/?$/);
    if (req.method === 'POST' && flagsRoute) {
      const raw = await readBody(req, MAX_SDK_BODY);
      const body = raw === null ? null : decodeSdkBody(raw);
      const who = identity(body);
      const { values, matched } = resolve(who);
      state.seq += 1;
      // Identity only: person and group properties may hold an email address.
      state.requests.push({ seq: state.seq, at: new Date().toISOString(), endpoint: flagsRoute[1],
        decoded: body !== null, distinctId: who.distinctId, groups: who.groups, matched, flags: values });
      if (state.requests.length > MAX_LOG) state.requests.splice(0, state.requests.length - MAX_LOG);
      return send(res, 200, flagsAnswer(values), headers);
    }
    if (req.method === 'POST') {
      await drain(req);
      return send(res, 200, { status: 1 }, headers);
    }
    await drain(req);
    if (path === '/health') return send(res, 200, { ok: true }, headers);
    const config = path.match(/^\/array\/([^/]+)\/config(\.js)?$/);
    if (config) {
      if (!config[2]) return send(res, 200, REMOTE_CONFIG, headers);
      return script(res, remoteConfigScript(TOKEN.test(config[1]) ? config[1] : ''), headers);
    }
    if (/^\/static\/web-vitals(?:-with-attribution)?\.js$/.test(path)) return script(res, WEB_VITALS_SCRIPT, headers);
    if (path.startsWith('/static/') && path.endsWith('.js')) {
      return script(res, '// Not served by the E2E flags mock.\n', headers);
    }
    return send(res, 200, {}, headers);
  }

  async function control(req, res, path) {
    try {
      if (path === '/__e2e/state') {
        await drain(req);
        if (req.method !== 'GET') throw new ControlError(405, 'use GET');
        return send(res, 200, snapshot());
      }
      if (path !== '/__e2e/flags' && path !== '/__e2e/reset') {
        await drain(req);
        throw new ControlError(404, 'unknown control route');
      }
      if (req.method !== 'POST') {
        await drain(req);
        throw new ControlError(405, 'use POST');
      }
      if (!/^application\/json\s*(?:;|$)/i.test(req.headers['content-type'] ?? '')) {
        await drain(req);
        throw new ControlError(415, 'expected application/json');
      }
      const raw = await readBody(req, MAX_CONTROL_BODY);
      if (raw === null) throw new ControlError(413, 'control body too large');
      let body;
      try {
        body = raw.length ? JSON.parse(raw.toString('utf8')) : {};
      } catch {
        throw new ControlError(400, 'invalid JSON');
      }
      if (!isObject(body)) throw new ControlError(400, 'expected a JSON object');
      if (path === '/__e2e/flags') {
        requireKeys(body, ['target', 'flags']);
        const target = parseTarget(body.target);
        const flags = parseFlags(body.flags);
        setTarget(target, flags);
        return send(res, 200, { target: body.target, flags });
      }
      if (Object.keys(body).length === 0) {
        state.defaults = {};
        state.distinctIds.clear();
        state.organizations.clear();
        state.requests = [];
        return send(res, 200, { reset: 'all' });
      }
      requireKeys(body, ['target']);
      resetTarget(parseTarget(body.target));
      return send(res, 200, { reset: body.target });
    } catch (error) {
      if (error instanceof ControlError) return send(res, error.status, { error: error.message });
      throw error;
    }
  }

  return async (req, res) => {
    let url;
    try {
      url = new URL(req.url ?? '/', 'http://posthog-flags.invalid');
    } catch {
      url = new URL('http://posthog-flags.invalid/');
    }
    const isControl = url.pathname === '/__e2e' || url.pathname.startsWith('/__e2e/');
    // Control routes answer only to their literal path. A backslash, an encoded
    // character or a dot segment that URL parsing turns into /__e2e is one the
    // frontend's /ingest/__e2e refusal never saw, so it is refused here too.
    const raw = req.url ?? '/';
    const rawIsControl = raw === '/__e2e' || raw.startsWith('/__e2e/') || raw.startsWith('/__e2e?');
    if (isControl && !rawIsControl) return send(res, 404, { error: 'not found' });
    try {
      if (isControl) return await control(req, res, url.pathname);
      return await sdk(req, res, url);
    } catch {
      if (res.headersSent) return res.destroy();
      if (isControl) return send(res, 500, { error: 'flags mock failure' });
      return send(res, 200, {}, corsHeaders(req));
    }
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  // Every interface inside its container, the control API included. That
  // reaches no further than the stack's internal Compose network (the
  // frontend's /ingest/ route refuses /ingest/__e2e) and the port
  // docker-compose.e2e.yml publishes on 127.0.0.1 only, for the test process.
  // Run by hand (`PORT=28086 node server.mjs`), it listens on all of the
  // host's interfaces: do that only on a machine nothing else can reach.
  createServer(createFlagsHandler()).listen(Number(process.env.PORT ?? 8080));
  // PID 1 in its container: without this, `docker compose down` waits 10 s.
  process.on('SIGTERM', () => process.exit(0));
}
