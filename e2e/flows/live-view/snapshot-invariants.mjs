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
  /(?:wss?:\/\/[^\s"'<>]*(?:listen|vapi|livekit|monitor|control|token=|auth=|sig=)|https?:\/\/[^\s"'<>]*(?:\/(?:listen|monitor|control)(?:\/|[?&#]|$)|(?:listen|monitor|control)\.[a-z0-9.-]+\/|[?&](?:listen_url|monitor_url|control_url|livekit_token|access_token|sig)=))/i;

const CAPABILITY_KEY_TEXT_PATTERN =
  /(?:^|[\s{"',])(?:listen_?url|livekit_?token|livekit_?api_?key|livekit_?api_?secret|monitor_?url|control_?url|call_?monitor_?url)(?:["']?\s*[:=])/i;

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

function containsJwtToken(text) {
  JWT_CANDIDATE_PATTERN.lastIndex = 0;
  let match;
  while ((match = JWT_CANDIDATE_PATTERN.exec(text)) !== null) {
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

export function validateNoCapabilityLeakInText(
  text,
  label = 'text',
  forbiddenSentinels = [],
  options = {},
) {
  const { checkJwt = true, checkCapabilityKeys = true } = options;
  const sentinels = forbiddenSentinels.filter(
    (sentinel) => typeof sentinel === 'string' && sentinel.length > 0,
  );
  const content = String(text ?? '');
  for (const sentinel of sentinels) {
    if (content.includes(sentinel)) {
      throw new Error(`${label}: leaked forbidden sentinel`);
    }
  }
  if (CAPABILITY_URL_PATTERN.test(content)) {
    throw new Error(`${label}: leaked capability URL`);
  }
  if (checkCapabilityKeys && CAPABILITY_KEY_TEXT_PATTERN.test(content)) {
    throw new Error(`${label}: leaked forbidden capability key`);
  }
  if (checkJwt && containsJwtToken(content)) {
    throw new Error(`${label}: leaked JWT capability token`);
  }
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
