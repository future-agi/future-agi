const VALID_TRIAL_STATES = new Set([
  'queued',
  'running',
  'grading',
  'done',
  'interrupted',
  'not_started',
]);

const FORBIDDEN_CAPABILITY_KEYS = new Set([
  'listen_url',
  'listenurl',
  'livekit_token',
  'livekittoken',
  'livekit_api_key',
  'livekitapikey',
  'livekit_api_secret',
  'livekitapisecret',
  'monitor_url',
  'monitorurl',
  'control_url',
  'controlurl',
  'call_monitor_url',
  'callmonitorurl',
]);

const CAPABILITY_URL_PATTERN =
  /(?:wss?:\/\/[^\s"'`<>\]\)};]*(?:listen|vapi|livekit|monitor|control|token=|auth=|sig=)[^\s"'`<>\]\)};]*|https?:\/\/[^\s"'`<>\]\)};]*(?:\/(?:listen|monitor|control)(?=[/?#"'`\s<>\]\)},;]|$)|(?:listen|monitor|control)\.[a-z0-9.-]+\/|[?&](?:listen_url|monitor_url|control_url|livekit_token|access_token|sig)=)[^\s"'`<>\]\)};]*)/i;
const CAPABILITY_URL_SCAN_PATTERN = new RegExp(CAPABILITY_URL_PATTERN.source, 'gi');
const STATIC_ASSET_PLACEHOLDER_URLS = new Set([
  'wss://your-project.livekit.cloud',
  'https://api.grayswan.ai/cygnal/monitor',
  'https://steel.dev/docs/control/mcp-server.md',
]);

const CAPABILITY_KEY_NAMES_SOURCE =
  'listen_?url|livekit_?token|livekit_?api_?key|livekit_?api_?secret|monitor_?url|control_?url|call_?monitor_?url';
const JS_WS_OR_COMMENT_SOURCE = '(?:\\s|/\\*[\\s\\S]*?\\*/|//[^\\n]*\\n)*';

const CAPABILITY_KEY_TEXT_PATTERN = new RegExp(
  `(?:^|[\\s{"',])(?:${CAPABILITY_KEY_NAMES_SOURCE})(?:["']?\\s*[:=])`,
  'i',
);
const CAPABILITY_KEY_STRING_LITERAL_SCAN_PATTERN = new RegExp(
  `(?:^|[\\s{"',;(.\`\\[])(?:${CAPABILITY_KEY_NAMES_SOURCE})(?:["'\`]?(?:${JS_WS_OR_COMMENT_SOURCE}\\])?${JS_WS_OR_COMMENT_SOURCE}[:=]${JS_WS_OR_COMMENT_SOURCE})(?:\`([^\`]*)\`|"([^"]*)"|'([^']*)')`,
  'gi',
);
const STATIC_ASSET_HARMLESS_KEY_LABELS = new Set([
  'livekit api key',
  'livekit api secret',
]);

function isAllowedStaticPlaceholderUrlMatch(text, matchStart, matchText) {
  const normalized = matchText.endsWith('\\') ? matchText.slice(0, -1) : matchText;
  if (!STATIC_ASSET_PLACEHOLDER_URLS.has(normalized.toLowerCase())) {
    return false;
  }
  const before = matchStart > 0 ? text[matchStart - 1] : '';
  const after = text[matchStart + normalized.length] ?? '';
  if ((before === '"' || before === "'" || before === '`') && after === before) {
    return true;
  }
  if (
    before === '"' &&
    matchStart >= 2 &&
    text[matchStart - 2] === '\\' &&
    after === '\\' &&
    text[matchStart + normalized.length + 1] === '"'
  ) {
    return true;
  }
  return before === ' ' && after === ')';
}

function containsCapabilityUrl(text, allowStaticPlaceholders = false) {
  if (!allowStaticPlaceholders) {
    return CAPABILITY_URL_PATTERN.test(text);
  }
  CAPABILITY_URL_SCAN_PATTERN.lastIndex = 0;
  let match;
  while ((match = CAPABILITY_URL_SCAN_PATTERN.exec(text)) !== null) {
    if (!isAllowedStaticPlaceholderUrlMatch(text, match.index, match[0])) {
      return true;
    }
  }
  return false;
}

function containsCapabilityKeyLeak(text, staticAssetSourceMode = false) {
  if (!staticAssetSourceMode) {
    return CAPABILITY_KEY_TEXT_PATTERN.test(text);
  }
  CAPABILITY_KEY_STRING_LITERAL_SCAN_PATTERN.lastIndex = 0;
  let match;
  while ((match = CAPABILITY_KEY_STRING_LITERAL_SCAN_PATTERN.exec(text)) !== null) {
    const literalValue = match[1] ?? match[2] ?? match[3] ?? '';
    const trimmed = literalValue.trim();
    if (!trimmed) {
      continue;
    }
    if (STATIC_ASSET_HARMLESS_KEY_LABELS.has(trimmed.toLowerCase())) {
      continue;
    }
    return true;
  }
  return false;
}

const JWT_CANDIDATE_PATTERN =
  /(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,})(?![A-Za-z0-9_-])/g;

function decodeBase64UrlJsonObject(segment) {
  try {
    const normalized = segment.replace(/-/g, '+').replace(/_/g, '/');
    const padded = normalized + '='.repeat((4 - (normalized.length % 4)) % 4);
    const decoded = JSON.parse(Buffer.from(padded, 'base64').toString('utf8'));
    return decoded && typeof decoded === 'object' && !Array.isArray(decoded) ? decoded : null;
  } catch {
    return null;
  }
}

function containsJwtToken(text, exemptJwtSet = null) {
  JWT_CANDIDATE_PATTERN.lastIndex = 0;
  let match;
  while ((match = JWT_CANDIDATE_PATTERN.exec(text)) !== null) {
    if (exemptJwtSet && exemptJwtSet.has(match[1])) {
      continue;
    }
    const [headerSeg, payloadSeg] = match[1].split('.');
    const header = decodeBase64UrlJsonObject(headerSeg);
    const payload = decodeBase64UrlJsonObject(payloadSeg);
    if (header && payload && typeof header.alg === 'string' && header.alg.trim().length > 0) {
      return true;
    }
  }
  return false;
}

function normalizeKey(key) {
  return String(key).trim().toLowerCase().replace(/[^a-z0-9_]/g, '');
}

export function validateLiveCountsInvariant(counts, sampleLabel = 'snapshot') {
  if (!counts || typeof counts !== 'object') {
    throw new Error(`${sampleLabel}: missing counts object`);
  }
  const fields = [
    'total',
    'queued',
    'running',
    'grading',
    'done',
    'passed',
    'failed',
    'not_scored',
    'interrupted',
    'not_started',
  ];
  for (const field of fields) {
    const value = counts[field];
    if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) {
      throw new Error(
        `${sampleLabel}: counts.${field} must be a non-negative integer, got ${String(value)}`,
      );
    }
  }
  const doneSum = counts.passed + counts.failed + counts.not_scored;
  if (counts.done !== doneSum) {
    throw new Error(
      `${sampleLabel}: done (${counts.done}) != passed+failed+not_scored (${doneSum})`,
    );
  }
  const totalSum =
    counts.queued +
    counts.running +
    counts.grading +
    counts.done +
    counts.interrupted +
    counts.not_started;
  if (counts.total !== totalSum) {
    throw new Error(
      `${sampleLabel}: total (${counts.total}) != queued+running+grading+done+interrupted+not_started (${totalSum})`,
    );
  }
}

export function validateSnapshotInvariants(snapshot, sampleLabel = 'snapshot') {
  if (!snapshot || typeof snapshot !== 'object' || !snapshot.run) {
    throw new Error(`${sampleLabel}: malformed snapshot payload`);
  }
  validateLiveCountsInvariant(snapshot.run.counts, sampleLabel);
  const critical = snapshot.run.critical;
  if (!critical || typeof critical !== 'object') {
    throw new Error(`${sampleLabel}: missing run.critical object`);
  }
  const criticalSum = critical.passed + critical.failed;
  if (criticalSum > critical.total) {
    throw new Error(
      `${sampleLabel}: critical.passed+failed (${criticalSum}) > critical.total (${critical.total})`,
    );
  }
  if (!Array.isArray(snapshot.trials)) {
    throw new Error(`${sampleLabel}: trials must be an array`);
  }
  for (const trial of snapshot.trials) {
    if (!VALID_TRIAL_STATES.has(trial.state)) {
      throw new Error(`${sampleLabel}: invalid trial state ${String(trial.state)}`);
    }
    if (trial.verdict !== null && trial.state === 'running') {
      throw new Error(
        `${sampleLabel}: trial ${trial.scenario_key} has verdict ${trial.verdict} and must not be running`,
      );
    }
  }
}

export function validateNoListenUrlLeaked(payload, label = 'payload', forbiddenSentinels = []) {
  const sentinels = forbiddenSentinels.filter(
    (sentinel) => typeof sentinel === 'string' && sentinel.length > 0,
  );

  const inspectString = (value, path) => {
    if (CAPABILITY_URL_PATTERN.test(value)) {
      throw new Error(`${label} (${path}): leaked capability URL`);
    }
    if (containsJwtToken(value)) {
      throw new Error(`${label} (${path}): leaked JWT capability token`);
    }
    for (const sentinel of sentinels) {
      if (value.includes(sentinel)) {
        throw new Error(`${label} (${path}): leaked forbidden sentinel`);
      }
    }
  };

  const walk = (node, path) => {
    if (node === null || node === undefined) return;
    if (typeof node === 'string') {
      inspectString(node, path);
      return;
    }
    if (Array.isArray(node)) {
      for (let index = 0; index < node.length; index += 1) {
        walk(node[index], `${path}[${index}]`);
      }
      return;
    }
    if (typeof node === 'object') {
      for (const [key, value] of Object.entries(node)) {
        const normalized = normalizeKey(key);
        if (FORBIDDEN_CAPABILITY_KEYS.has(normalized)) {
          throw new Error(`${label} (${path}.${key}): forbidden capability key exposed`);
        }
        walk(value, `${path}.${key}`);
      }
    }
  };

  walk(payload, '$');
  const serialized = JSON.stringify(payload) ?? '';
  inspectString(serialized, '$serialized');
}

const AUTH_TOKEN_STORAGE_KEYS = new Set(['accessToken', 'refreshToken']);

function isStaticFrontendAssetPath(pathname) {
  return (
    pathname.startsWith('/assets/') ||
    pathname.startsWith('/src/') ||
    pathname.startsWith('/node_modules/')
  );
}

export function validateNoCapabilityLeakInText(
  text,
  label = 'text',
  forbiddenSentinels = [],
  options = {},
) {
  const {
    checkJwt = true,
    checkCapabilityKeys = true,
    checkCapabilityUrls = true,
    staticAssetSourceMode = false,
    exemptJwtValues = [],
  } = options;
  const sentinels = forbiddenSentinels.filter(
    (sentinel) => typeof sentinel === 'string' && sentinel.length > 0,
  );
  const exemptJwtSet =
    exemptJwtValues.length > 0
      ? new Set(exemptJwtValues.filter((val) => typeof val === 'string' && val.length > 0))
      : null;
  const content = String(text ?? '');
  for (const sentinel of sentinels) {
    if (content.includes(sentinel)) {
      throw new Error(`${label}: leaked forbidden sentinel`);
    }
  }
  if (checkCapabilityUrls && containsCapabilityUrl(content, staticAssetSourceMode)) {
    throw new Error(`${label}: leaked capability URL`);
  }
  if (checkCapabilityKeys && containsCapabilityKeyLeak(content, staticAssetSourceMode)) {
    throw new Error(`${label}: leaked forbidden capability key`);
  }
  if (checkJwt && containsJwtToken(content, exemptJwtSet)) {
    throw new Error(`${label}: leaked JWT capability token`);
  }
}

export function auditBrowserT17Capture(capture, options) {
  const {
    label = 'browser-t17',
    executionId,
    sentinel,
    allowAuthorizedTrialPath = false,
  } = options;
  const authorizedTrialPrefix = `/simulate/v3/test-executions/${executionId}/live/trials/`;
  const domHtml = String(capture.domHtml ?? '');
  const consoleMessages = capture.consoleMessages ?? [];
  const localStorageEntries = capture.localStorage ?? [];
  const sessionStorageEntries = capture.sessionStorage ?? [];
  const capturedResponses = capture.responses ?? [];
  const capturedWsFrames = capture.wsFrames ?? [];

  const exemptJwtValues = [];
  for (const [key, value] of [...localStorageEntries, ...sessionStorageEntries]) {
    if (AUTH_TOKEN_STORAGE_KEYS.has(key) && typeof value === 'string' && value.trim()) {
      exemptJwtValues.push(value.trim());
    }
  }

  validateNoCapabilityLeakInText(domHtml, `${label}:dom`, [sentinel], {
    checkJwt: true,
    checkCapabilityKeys: true,
    checkCapabilityUrls: true,
    exemptJwtValues,
  });

  for (let index = 0; index < consoleMessages.length; index += 1) {
    validateNoCapabilityLeakInText(consoleMessages[index], `${label}:console[${index}]`, [sentinel], {
      checkJwt: true,
      checkCapabilityKeys: true,
      checkCapabilityUrls: true,
      exemptJwtValues,
    });
  }

  for (const [key, value] of localStorageEntries) {
    validateNoCapabilityLeakInText(`${key}=${value}`, `${label}:localStorage.${key}`, [sentinel], {
      checkJwt: !AUTH_TOKEN_STORAGE_KEYS.has(key),
      checkCapabilityKeys: true,
      checkCapabilityUrls: true,
      exemptJwtValues,
    });
  }
  for (const [key, value] of sessionStorageEntries) {
    validateNoCapabilityLeakInText(`${key}=${value}`, `${label}:sessionStorage.${key}`, [sentinel], {
      checkJwt: !AUTH_TOKEN_STORAGE_KEYS.has(key),
      checkCapabilityKeys: true,
      checkCapabilityUrls: true,
      exemptJwtValues,
    });
  }

  let authorizedTrialResponsesChecked = 0;
  for (const entry of capturedResponses) {
    const pathname = String(entry.pathname ?? '');
    const contentType = String(entry.contentType ?? '').toLowerCase();
    const cacheControl = String(entry.cacheControl ?? '');
    const bodyText = String(entry.bodyText ?? '');
    const isAuthorizedTrialEndpoint =
      allowAuthorizedTrialPath && pathname.startsWith(authorizedTrialPrefix);

    if (isAuthorizedTrialEndpoint) {
      authorizedTrialResponsesChecked += 1;
      if (contentType.includes('application/json')) {
        if (!cacheControl.toLowerCase().includes('no-store')) {
          throw new Error(
            `${label}: authorized trial response ${pathname} must carry Cache-Control: no-store`,
          );
        }
        let parsed;
        try {
          parsed = JSON.parse(bodyText);
        } catch {
          parsed = null;
        }
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          const sanitized = { ...parsed };
          if (sanitized.listen && typeof sanitized.listen === 'object') {
            const listenObj = { ...sanitized.listen };
            delete listenObj.url;
            delete listenObj.livekit_url;
            delete listenObj.livekit_token;
            delete listenObj.token;
            sanitized.listen = listenObj;
          }
          validateNoListenUrlLeaked(
            sanitized,
            `${label}:authorized-trial-non-listen:${pathname}`,
            [sentinel],
          );
        } else {
          validateNoCapabilityLeakInText(
            bodyText,
            `${label}:authorized-trial-raw:${pathname}`,
            [sentinel],
            { exemptJwtValues },
          );
        }
        continue;
      }
      validateNoCapabilityLeakInText(
        bodyText,
        `${label}:authorized-trial-non-json:${pathname}`,
        [sentinel],
        { exemptJwtValues },
      );
      continue;
    }

    const isAuthTokenEndpoint =
      pathname.startsWith('/accounts/token') || pathname.startsWith('/accounts/e2e/');
    const isStaticAssetSource =
      isStaticFrontendAssetPath(pathname) &&
      !contentType.includes('json') &&
      !pathname.toLowerCase().endsWith('.json');

    // Authenticated RunTest detail embeds AgentDefinitionResponseSerializer, which always
    // emits an empty livekitApiKey schema field for non-LiveKit agents. Strip only that
    // empty/null field on authenticated pages while still rejecting any populated key or secret.
    if (
      allowAuthorizedTrialPath &&
      contentType.includes('json') &&
      /^\/simulate\/run-tests\/[^/]+\/$/.test(pathname)
    ) {
      let parsed;
      try {
        parsed = JSON.parse(bodyText);
      } catch {
        parsed = null;
      }
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        const sanitized = { ...parsed };
        for (const detailKey of ['agentDefinitionDetail', 'agent_definition_detail']) {
          const detail = sanitized[detailKey];
          if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
            const detailCopy = { ...detail };
            for (const apiKeyField of ['livekitApiKey', 'livekit_api_key']) {
              if (detailCopy[apiKeyField] === '' || detailCopy[apiKeyField] === null) {
                delete detailCopy[apiKeyField];
              }
            }
            sanitized[detailKey] = detailCopy;
          }
        }
        validateNoCapabilityLeakInText(
          JSON.stringify(sanitized),
          `${label}:http-text:${pathname}`,
          [sentinel],
          {
            checkJwt: true,
            checkCapabilityKeys: true,
            checkCapabilityUrls: true,
            exemptJwtValues,
          },
        );
        validateNoListenUrlLeaked(sanitized, `${label}:http:${pathname}`, [sentinel]);
        continue;
      }
    }

    validateNoCapabilityLeakInText(bodyText, `${label}:http-text:${pathname}`, [sentinel], {
      checkJwt: !isAuthTokenEndpoint,
      checkCapabilityKeys: true,
      checkCapabilityUrls: true,
      staticAssetSourceMode: isStaticAssetSource,
      exemptJwtValues,
    });

    if (contentType.includes('json') && !isAuthTokenEndpoint) {
      let parsed;
      try {
        parsed = JSON.parse(bodyText);
      } catch {
        continue;
      }
      validateNoListenUrlLeaked(parsed, `${label}:http:${pathname}`, [sentinel]);
    }
  }

  for (let index = 0; index < capturedWsFrames.length; index += 1) {
    const frame = capturedWsFrames[index] ?? {};
    const pathname = String(frame.pathname ?? frame.url ?? 'ws');
    const payloadText = String(frame.payloadText ?? '');
    validateNoCapabilityLeakInText(
      payloadText,
      `${label}:ws-text:${pathname}[${index}]`,
      [sentinel],
      {
        checkJwt: true,
        checkCapabilityKeys: true,
        checkCapabilityUrls: true,
        exemptJwtValues,
      },
    );
    const trimmed = payloadText.trim();
    if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
      let parsed = null;
      try {
        parsed = JSON.parse(trimmed);
      } catch {
        parsed = null;
      }
      if (parsed !== null) {
        validateNoListenUrlLeaked(parsed, `${label}:ws:${pathname}[${index}]`, [sentinel]);
      }
    }
  }

  return {
    domBytes: domHtml.length,
    consoleMessagesChecked: consoleMessages.length,
    localStorageKeysChecked: localStorageEntries.length,
    sessionStorageKeysChecked: sessionStorageEntries.length,
    responsesChecked: capturedResponses.length,
    authorizedTrialResponsesChecked,
    wsFramesChecked: capturedWsFrames.length,
  };
}

export function createSnapshotMonitorController(expectedPath) {
  const samples = [];
  const failures = [];
  const pendingChecks = new Set();

  const handleResponse = (response) => {
    if (response.request().method() !== 'GET' || response.status() !== 200) return;
    let pathname = '';
    try {
      pathname = new URL(response.url()).pathname;
    } catch {
      return;
    }
    if (pathname !== expectedPath) return;

    const checkPromise = (async () => {
      let parsed;
      try {
        parsed = await response.json();
      } catch {
        // Ignore aborted responses during page reload or navigation teardown.
        return;
      }
      const sampleIndex = samples.length + 1;
      try {
        validateSnapshotInvariants(parsed, `sample-${sampleIndex}`);
        samples.push(parsed);
      } catch (err) {
        failures.push(err instanceof Error ? err : new Error(String(err)));
      }
    })();

    pendingChecks.add(checkPromise);
    checkPromise.finally(() => {
      pendingChecks.delete(checkPromise);
    });
  };

  const flush = async () => {
    while (pendingChecks.size > 0) {
      await Promise.allSettled(Array.from(pendingChecks));
    }
  };

  const assertClean = async ({ minSamples = 1 } = {}) => {
    await flush();
    if (failures.length > 0) {
      const details = failures.map((failure) => failure.message).join('; ');
      throw new Error(
        `Snapshot monitor detected ${failures.length} invariant failure(s): ${details}`,
      );
    }
    if (samples.length < minSamples) {
      throw new Error(
        `Snapshot monitor expected at least ${minSamples} sample(s) for ${expectedPath}, observed ${samples.length}`,
      );
    }
    return samples;
  };

  return {
    samples,
    failures,
    handleResponse,
    flush,
    assertClean,
  };
}
