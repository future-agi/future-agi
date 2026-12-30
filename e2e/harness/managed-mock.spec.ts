import { test, expect } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, statSync, symlinkSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { parse, stringify } from 'yaml';
import { E2E } from '../lib/env';
import { inspectManagedMock, managedMockInspectionError, MOCK_BASE, MOCK_MODEL, registerMockModel, validateApplicationMounts, validateBackgroundMockMounts, validateMockEnvironment, validateMockRouting } from '../lib/managed-mock';
import { validateStandaloneAppEnvironment } from '../lib/managed-mock-standalone';
import { test as isolatedTest } from '../lib/mock-model-fixtures';
import type { TestActor } from '../lib/provisioning';
import type { StateProbe } from '../lib/state-probe';

const source = readFileSync(new URL('../stack/gateway.e2e.yaml', import.meta.url), 'utf8');

test('managed mock inspection errors expose bounded process diagnostics, never arbitrary output', () => {
  const secret = 'private-provider-credential';
  expect(managedMockInspectionError({ code: 'ETIMEDOUT', status: null, signal: 'SIGTERM', stderr: secret }).message)
    .toBe('STOP: managed mock read-only Docker inspection failed (code=ETIMEDOUT, status=unknown, signal=SIGTERM)');
  expect(managedMockInspectionError({ code: 'ETIMEDOUT', status: 0, stderr: secret, stdout: '{"passed":true}' }).message)
    .toBe('STOP: managed mock read-only Docker inspection failed (code=ETIMEDOUT, status=0, signal=unknown)');
  const timedOut = { code: 'ETIMEDOUT', signal: 'SIGKILL', stderr: 'STOP: managed mock background attestation failed' };
  expect(managedMockInspectionError(timedOut).message)
    .toBe('STOP: managed mock read-only Docker inspection failed (code=ETIMEDOUT, status=unknown, signal=SIGKILL)');
  expect(managedMockInspectionError(timedOut, 'Probe in fixture-backend').message).toBe('Probe in fixture-backend timed out after 30000 ms');
  const probe = managedMockInspectionError({ code: 'ETIMEDOUT', signal: 'SIGKILL', stderr: secret }, 'Probe in fixture-backend');
  expect(probe.message).toBe('Probe in fixture-backend timed out after 30000 ms');
  expect(probe.cause).toBeInstanceOf(Error);
  expect((probe.cause as Error).message).toContain('signal=SIGKILL');
  expect((probe.cause as Error).message).not.toContain(secret);
  expect(managedMockInspectionError({ code: secret, status: 137, signal: secret, stderr: secret, stdout: secret }).message)
    .toBe('STOP: managed mock read-only Docker inspection failed (code=unknown, status=137, signal=unknown)');
  expect(managedMockInspectionError({ stderr: 'STOP: managed mock background attestation failed\n' }).message)
    .toBe('STOP: managed mock background attestation failed');
});

// These doubles do not contact the API/DB. In particular, an unsafe preflight
// must fail before custom_model.py's registration-time live completion.
function registrationDouble() {
  const calls: { path: string; body: unknown }[] = [];
  let reads = 0;
  const row = { id: 'model-id', provider: 'openai', workspace_id: 'workspace-id', key_config: 'encrypted-dummy-route' };
  const actor = { organizationId: 'org-id', workspaceId: 'workspace-id', api: {
    post: async (path: string, body: unknown) => { calls.push({ path, body }); return { result: { data: { id: row.id } } }; },
  } } as unknown as TestActor;
  const probe = { pg: async () => ++reads === 1 ? [] : [row] } as unknown as StateProbe;
  return { calls, actor, probe, row, readCount: () => reads };
}

test('managed mock safety accepts the exact configured route and registration wire', async () => {
  const fake = registrationDouble();
  const model = await registerMockModel(fake.actor, fake.probe, () => validateMockRouting(source));
  expect(model.id).toBe('model-id');
  expect(fake.calls).toEqual([{ path: '/model-hub/custom_models/create/', body: {
    model_provider: 'openai', model_name: 'gpt-4o', input_token_cost: 0, output_token_cost: 0,
    config_json: { key: E2E.gatewayInternalKey, api_base: 'http://agentcc-gateway:8080/v1' },
  } }]);
  fake.row.key_config = 'changed-route';
  await expect(model.assertReady()).rejects.toThrow('custom-model identity, credentials or route changed');
});

const unsafeRoutes: [string, (cfg: any) => void][] = [
  ['external upstream', c => { c.providers.openai.base_url = 'https://provider.invalid'; }],
  ['extra provider', c => { c.providers.other = structuredClone(c.providers.openai); }],
  ['real key', c => { c.providers.openai.api_key = 'not-the-dummy-key'; }],
  ['provider preset', c => { c.providers.openai.type = 'openai'; }],
  ['model map', c => { c.model_map = { 'gpt-4o': 'other' }; }],
  ['fallback routing', c => { c.routing = { model_fallbacks: { 'gpt-4o': ['other'] } }; }],
  ['control plane', c => { c.control_plane = { url: 'http://other.invalid' }; }],
  ['env expansion', c => { c.providers.openai.base_url = '${UNTRUSTED_UPSTREAM}'; }],
  ['unknown model', c => { c.providers.openai.models.push('another-model'); }],
  ['decision external upstream', c => { c.providers.openrouter.base_url = 'https://openrouter.ai'; }],
  ['decision wrong format', c => { c.providers.typesafe.api_format = 'openai'; }],
  ['decision real key', c => { c.providers.perplexity.api_key = 'not-a-synthetic-key'; }],
  ['decision unknown model', c => { c.providers.openrouter.models.push('unknown/model'); }],
  ['missing decision connection', c => { delete c.providers.openrouter; }],
];
for (const [name, mutate] of unsafeRoutes) {
  test(`managed mock rejects ${name} before registration`, async () => {
    const cfg = parse(source); mutate(cfg);
    const fake = registrationDouble();
    await expect(registerMockModel(fake.actor, fake.probe, () => validateMockRouting(stringify(cfg))))
      .rejects.toThrow('STOP: managed mock');
    expect(fake.calls).toEqual([]);
    expect(fake.readCount()).toBe(0);
  });
}

test('managed mock accepts the committed local exact-cache fixture in both capability modes', () => {
  expect(parse(source).cache).toEqual({ enabled: true, backend: 'memory', default_ttl: '30m', max_entries: 10000,
    semantic: { enabled: false }, edge: { enabled: false } });
  for (const background of [false, true]) {
    validateMockRouting(source, background);
    // YAML mapping order is not part of the safety contract.
    const cfg = parse(source);
    cfg.cache = Object.fromEntries(Object.entries(cfg.cache).reverse());
    validateMockRouting(stringify(cfg), background);
  }
});

// CacheConfig/SemanticCacheConfig/CacheEdgeConfig in internal/config/config.go:
// even disabled external-backend options are outside this exact local fixture.
const unsafeCaches: [string, (cfg: any) => void][] = [
  ['null section', c => { c.cache = null; }],
  ['empty section', c => { c.cache = {}; }],
  ['array section', c => { c.cache = []; }],
  ['scalar section', c => { c.cache = 'memory'; }],
  ['Redis backend', c => { c.cache.backend = 'redis'; }],
  ['disk backend', c => { c.cache.backend = 'disk'; }],
  ['external Redis address', c => { c.cache.redis = { address: 'redis.invalid:6379' }; }],
  ['external Redis cluster', c => { c.cache.redis = { addresses: ['redis.invalid:6379'] }; }],
  ['address field', c => { c.cache.address = 'cache.invalid:6379'; }],
  ['unknown field', c => { c.cache.unknown = false; }],
  ['disabled exact cache', c => { c.cache.enabled = false; }],
  ['string enabled', c => { c.cache.enabled = 'true'; }],
  ['non-string backend', c => { c.cache.backend = ['memory']; }],
  ['changed TTL', c => { c.cache.default_ttl = '60m'; }],
  ['equivalent but unpinned TTL', c => { c.cache.default_ttl = '1800s'; }],
  ['numeric TTL', c => { c.cache.default_ttl = 1800; }],
  ['changed capacity', c => { c.cache.max_entries = 10001; }],
  ['string capacity', c => { c.cache.max_entries = '10000'; }],
  ['semantic backend', c => { c.cache.semantic.backend = 'qdrant'; }],
  ['semantic address', c => { c.cache.semantic.qdrant = { url: 'https://vector.invalid' }; }],
  ['edge model routes', c => { c.cache.edge.cacheable_models = ['gpt-4o']; }],
  ['edge opt-in override', c => { c.cache.edge.require_opt_in = false; }],
];
for (const key of ['enabled', 'backend', 'default_ttl', 'max_entries', 'semantic', 'edge']) {
  unsafeCaches.push([`missing ${key}`, c => { delete c.cache[key]; }],
    [`env-expanded ${key}`, c => { c.cache[key] = '${UNTRUSTED_CACHE}'; }]);
}
for (const key of ['semantic', 'edge']) {
  for (const [name, value] of Object.entries({ enabled: { enabled: true }, string: { enabled: 'false' },
    numeric: { enabled: 0 }, empty: {}, null: null, array: [], scalar: false,
    unknown: { enabled: false, unknown: false }, env: { enabled: '${UNTRUSTED_CACHE}' } })) {
    unsafeCaches.push([`${key} ${name}`, c => { c.cache[key] = value; }]);
  }
}
for (const [name, mutate] of unsafeCaches) {
  test(`managed mock rejects cache ${name} before registration`, async () => {
    const cfg = parse(source); mutate(cfg);
    for (const background of [false, true]) {
      const fake = registrationDouble();
      await expect(registerMockModel(fake.actor, fake.probe, () => validateMockRouting(stringify(cfg), background)))
        .rejects.toThrow('STOP: managed mock unexpected cache configuration');
      expect(fake.calls).toEqual([]);
      expect(fake.readCount()).toBe(0);
    }
  });
}

for (const [name, mutate] of [
  // Both stack recipes mount this same cache-bearing fixture; no no-cache variant.
  ['missing cache', (c: any) => { delete c.cache; }],
  ['unknown root', (c: any) => { c.unknown = {}; }],
  ['root Redis', (c: any) => { c.redis = { enabled: true, address: 'redis.invalid:6379' }; }],
  ['root edge', (c: any) => { c.edge = { enabled: true }; }],
] as const) {
  test(`managed mock rejects ${name} sections`, () => {
    const cfg = parse(source); mutate(cfg);
    expect(() => validateMockRouting(stringify(cfg))).toThrow('STOP: managed mock unexpected gateway sections');
  });
}

test('managed mock expects exactly the guardrail engine switch org checks need', () => {
  expect(parse(source).guardrails).toEqual({ enabled: true, fail_open: true, default_timeout: '5s' });
  validateMockRouting(source);
  validateMockRouting(source, true);
});

// Anything beyond that switch is refused, with the reason, before registration.
const unsafeGuardrails: [string, (cfg: any) => void, string][] = [
  ['static guardrail rule', c => { c.guardrails.rules = [{ name: 'external', stage: 'pre', mode: 'sync',
    action: 'block', config: { url: 'https://guardrail.invalid/check' } }]; }, 'unexpected guardrails configuration'],
  ['streaming guardrail check', c => { c.guardrails.streaming = { enabled: true, check_interval: 1 }; },
    'unexpected guardrails configuration'],
  ['guardrail engine off', c => { c.guardrails.enabled = false; }, 'unexpected guardrails configuration'],
  ['non-boolean failure default', c => { c.guardrails.fail_open = 'true'; }, 'unexpected guardrails configuration'],
  ['changed guardrail timeout', c => { c.guardrails.default_timeout = '30s'; }, 'unexpected guardrails configuration'],
  ['env-expanded guardrail timeout', c => { c.guardrails.default_timeout = '${GUARDRAIL_TIMEOUT}'; },
    'unexpected guardrails configuration'],
  ['empty guardrails section', c => { c.guardrails = null; }, 'unexpected guardrails configuration'],
  ['missing guardrails section', c => { delete c.guardrails; }, 'unexpected gateway sections'],
];
for (const [name, mutate, reason] of unsafeGuardrails) {
  test(`managed mock rejects a ${name} before registration`, async () => {
    const cfg = parse(source); mutate(cfg);
    const fake = registrationDouble();
    await expect(registerMockModel(fake.actor, fake.probe, () => validateMockRouting(stringify(cfg))))
      .rejects.toThrow(`STOP: managed mock ${reason}`);
    expect(fake.calls).toEqual([]);
    expect(fake.readCount()).toBe(0);
  });
}

test('managed mock rejects duplicate YAML keys before registration', async () => {
  const fake = registrationDouble();
  await expect(registerMockModel(fake.actor, fake.probe, () => validateMockRouting(`${source}\nproviders: {}\n`)))
    .rejects.toThrow('invalid gateway YAML');
  expect(fake.calls).toEqual([]);
  expect(fake.readCount()).toBe(0);
});

test('managed mock rejects YAML aliases before registration', async () => {
  const cfg = parse(source);
  cfg.providers.other = cfg.providers.openai;
  const fake = registrationDouble();
  await expect(registerMockModel(fake.actor, fake.probe, () => validateMockRouting(stringify(cfg))))
    .rejects.toThrow('aliased gateway YAML');
  expect(fake.calls).toEqual([]);
  expect(fake.readCount()).toBe(0);
});

// Offline-only capability cases; deliberately use base test with no fixtures.
const backgroundEnvironment = {
  AGENTCC_INTERNAL_API_KEY: E2E.gatewayInternalKey,
  AGENTCC_ADMIN_TOKEN: E2E.gatewayAdminToken,
  AGENTCC_INTERNAL_URL: 'http://agentcc-gateway:8080',
  AGENTCC_GATEWAY_INTERNAL_URL: 'http://agentcc-gateway:8080', MODEL_SERVING_URL: 'http://mock-llm:8080',
  ENV_TYPE: 'local', EE_LICENSE_KEY: '', NO_STARTUP_DB_MUTATIONS: 'true', OTEL_ENABLED: 'false',
  FUTURE_AGI_TELEMETRY_DISABLED: 'true', FUTURE_AGI_TELEMETRY_URL: 'http://127.0.0.1:9',
  TEMPORAL_HOST: 'temporal:7233', TEMPORAL_NAMESPACE: 'default',
  DJANGO_SETTINGS_MODULE: 'tfc.settings.e2e', MAILGUN_API_KEY: '',
  TEMPORAL_ALL_QUEUES: 'true', TEMPORAL_EXCLUDED_QUEUES: 'simulation_runner',
};

for (const evalBackground of [false, true]) {
  for (const service of ['backend', 'worker', 'app']) {
    test(`managed mock pins telemetry to loopback for ${service} (background=${evalBackground})`, () => {
      const env = service === 'app' ? composedStandaloneEnvironment() : { ...backgroundEnvironment };
      const validate = (values: Record<string, string>) => service === 'app'
        ? validateStandaloneAppEnvironment(values, evalBackground)
        : validateMockEnvironment(service, values, evalBackground);
      expect(env.FUTURE_AGI_TELEMETRY_URL).toBe('http://127.0.0.1:9');
      validate(env);
      for (const value of [undefined, '', 'https://telemetry.invalid', 'http://127.0.0.1:9000']) {
        const changed: Record<string, string> = { ...env };
        if (value === undefined) delete changed.FUTURE_AGI_TELEMETRY_URL;
        else changed.FUTURE_AGI_TELEMETRY_URL = value;
        expect(() => validate(changed)).toThrow(`required ${service} FUTURE_AGI_TELEMETRY_URL mismatch`);
      }
    });
  }
}

for (const file of ['e2e.env', 'standalone-e2e.env']) {
  test(`managed mock stack env pins the telemetry opt-out and a loopback URL (${file})`, () => {
    const env = readFileSync(new URL(`../stack/${file}`, import.meta.url), 'utf8');
    expect(env.match(/^FUTURE_AGI_TELEMETRY_DISABLED=.*$/gm)).toEqual(['FUTURE_AGI_TELEMETRY_DISABLED=true']);
    expect(env.match(/^FUTURE_AGI_TELEMETRY_URL=.*$/gm)).toEqual(['FUTURE_AGI_TELEMETRY_URL=http://127.0.0.1:9']);
  });
}

test('managed mock allows only exact local Slack fixtures on application services', () => {
  const slack = {
    SLACK_CLIENT_ID: 'e2e-client', SLACK_CLIENT_SECRET: 'e2e-secret',
    SLACK_OAUTH_AUTHORIZE_URL: 'http://localhost:28081/oauth/v2/authorize',
    SLACK_REDIRECT_URI: 'http://localhost:8100/integrations/slack/callback/',
    SLACK_API_URL: 'http://mock-slack:8080/api',
  };
  validateMockEnvironment('backend', { ...backgroundEnvironment, ...slack }, true);
  validateMockEnvironment('worker', { ...backgroundEnvironment, SLACK_API_URL: slack.SLACK_API_URL }, true);
  expect(() => validateMockEnvironment('backend', { ...backgroundEnvironment, ...slack,
    SLACK_API_URL: 'https://slack.com/api' }, true)).toThrow('SLACK_CLIENT_ID');
  expect(() => validateMockEnvironment('backend', { ...backgroundEnvironment, ...slack,
    SLACK_CLIENT_SECRET: 'private' }, true)).toThrow('SLACK_CLIENT_SECRET');
  expect(() => validateMockEnvironment('app', { ...backgroundEnvironment, ...slack }, true))
    .toThrow('SLACK_CLIENT_ID');
});

for (const evalBackground of [false, true]) {
  test(`managed mock accepts only the optional E2E webhook secret (background=${evalBackground})`, async () => {
    const optionalEnvironments: Record<string, string>[] = [{}, { AGENTCC_WEBHOOK_SECRET: '' },
      { AGENTCC_WEBHOOK_SECRET: 'e2e-agentcc-webhook-secret' },
      { AGENTCC_LOG_FLUSH_INTERVAL: '250ms', AGENTCC_OTLP_FLUSH_INTERVAL: '250ms' }];
    for (const service of ['backend', 'worker', 'agentcc-gateway', 'mock-llm']) {
      for (const optional of optionalEnvironments) {
        validateMockEnvironment(service, { ...backgroundEnvironment, ...optional }, evalBackground);
      }
    }
    const fake = registrationDouble();
    await registerMockModel(fake.actor, fake.probe, () => {
      validateMockEnvironment('backend', { ...backgroundEnvironment,
        AGENTCC_WEBHOOK_SECRET: 'e2e-agentcc-webhook-secret' }, evalBackground);
      validateMockRouting(source, evalBackground);
    });
    expect(fake.calls).toHaveLength(1);
  });

  for (const [name, override] of [
    ['non-mock webhook secret', { AGENTCC_WEBHOOK_SECRET: 'private-webhook-secret' }],
    ['webhook secret prefix', { AGENTCC_WEBHOOK_SECRET: 'e2e-agentcc-webhook-secret-extra' }],
    ['lookalike gateway key', { AGENTCC_WEBHOOK_SECRET_EXTRA: 'e2e-agentcc-webhook-secret' }],
    ['non-e2e log flush interval', { AGENTCC_LOG_FLUSH_INTERVAL: '999s' }],
    ['non-e2e otlp flush interval', { AGENTCC_OTLP_FLUSH_INTERVAL: '999s' }],
    ['external gateway', { AGENTCC_INTERNAL_URL: 'https://gateway.invalid' }],
    ['provider credential', { OPENAI_API_KEY: 'private-provider-key' }],
  ] as [string, Record<string, string>][]) {
    test(`managed mock webhook allowance rejects ${name} before registration (background=${evalBackground})`, async () => {
      const fake = registrationDouble();
      await expect(registerMockModel(fake.actor, fake.probe, () => {
        validateMockEnvironment('backend', { ...backgroundEnvironment,
          AGENTCC_WEBHOOK_SECRET: 'e2e-agentcc-webhook-secret', ...override }, evalBackground);
      })).rejects.toThrow('STOP: managed mock');
      expect(fake.calls).toEqual([]);
      expect(fake.readCount()).toBe(0);
    });
  }
}

for (const stack of ['distributed', 'standalone']) {
  test(`managed mock runner keeps unset status-directory behavior for ${stack}`, ({}, testInfo) => {
    const home = testInfo.outputPath('home');
    const binaries = testInfo.outputPath('bin');
    mkdirSync(home, { recursive: true });
    mkdirSync(binaries, { recursive: true });
    writeFileSync(`${binaries}/yarn`, '#!/bin/sh\nprintf "%s\\n" "${E2E_HOST_UPDATE_STATUS_DIR-unset}" "$@"\n', { mode: 0o755 });
    const env: NodeJS.ProcessEnv = { ...process.env, HOME: home, PATH: `${binaries}:${process.env.PATH}`, E2E_STACK: stack,
      E2E_COMPOSE_PROJECT: 'status-default-test' };
    delete env.E2E_HOST_UPDATE_STATUS_DIR;
    const output = execFileSync(fileURLToPath(new URL('../../bin/e2e', import.meta.url)),
      ['test', 'flows/settings/host-update-status.spec.ts'], { encoding: 'utf8', env });
    const directory = `${home}/.cache/futureagi-e2e/status-default-test/host-update-status`;
    expect(output.trim().split('\n')).toEqual([
      stack === 'distributed' ? directory : 'unset', 'playwright', 'test', 'flows/settings/host-update-status.spec.ts',
    ]);
    expect(existsSync(directory)).toBe(stack === 'distributed');
    if (stack === 'distributed') expect(statSync(directory).mode & 0o777).toBe(0o755);
  });
}

test('managed mock accepts exactly the public read-only backend status directory', ({}, testInfo) => {
  const directory = testInfo.outputPath('status');
  mkdirSync(directory, { recursive: true });
  const mount = { Type: 'bind', Source: directory, Destination: '/run/futureagi-host-update', RW: false };
  validateApplicationMounts('backend', [mount], directory);
  const alias = testInfo.outputPath('status-alias');
  symlinkSync(directory, alias);
  validateApplicationMounts('backend', [{ ...mount, Source: alias }], directory);
  // The optional integration does not invalidate old mount-free installations.
  validateApplicationMounts('backend', [], '');
  validateApplicationMounts('worker', [], directory);
});

for (const [name, change] of [
  ['writable status mount', { RW: true }],
  ['non-bind status mount', { Type: 'volume' }],
  ['wrong status destination', { Destination: '/app' }],
  ['wrong existing status source', { Source: 'other' }],
  ['missing status source', { Source: 'missing' }],
  ['file instead of status directory', { Source: 'file' }],
] as [string, Record<string, string | boolean>][]) {
  test(`managed mock rejects ${name}`, ({}, testInfo) => {
    const directory = testInfo.outputPath('status');
    mkdirSync(directory, { recursive: true });
    mkdirSync(testInfo.outputPath('other'));
    writeFileSync(testInfo.outputPath('file'), '{}');
    const mount = { Type: 'bind', Source: directory, Destination: '/run/futureagi-host-update', RW: false,
      ...change, ...(change.Source ? { Source: testInfo.outputPath(String(change.Source)) } : {}) };
    expect(() => validateApplicationMounts('backend', [mount], directory)).toThrow('STOP: managed mock');
  });
}

test('managed mock rejects extra, duplicate, unconfigured and worker status mounts', ({}, testInfo) => {
  const directory = testInfo.outputPath('status');
  mkdirSync(directory, { recursive: true });
  const mount = { Type: 'bind', Source: directory, Destination: '/run/futureagi-host-update', RW: false };
  for (const mounts of [[mount, mount], [mount, { ...mount, Destination: '/extra' }]]) {
    expect(() => validateApplicationMounts('backend', mounts, directory)).toThrow('backend has application mounts');
  }
  expect(() => validateApplicationMounts('backend', [mount], '')).toThrow('backend has application mounts');
  expect(() => validateApplicationMounts('backend', [mount], `${directory}/absent`)).toThrow('source mismatch');
  const file = testInfo.outputPath('file');
  writeFileSync(file, '{}');
  expect(() => validateApplicationMounts('backend', [{ ...mount, Source: file }], file)).toThrow('source mismatch');
  expect(() => validateApplicationMounts('worker', [mount], directory)).toThrow('worker has application mounts');
});

const gatewayMounts = [
  { Type: 'bind', Source: '/fixture/gateway.e2e.yaml', Destination: '/app/config.yaml', RW: false },
  { Type: 'bind', Source: '/dev/null', Destination: '/app/Vertex_AI_Creds.json', RW: false },
];

test('managed mock background accepts only the exact gateway credential-suppression mount', () => {
  validateBackgroundMockMounts('agentcc-gateway', gatewayMounts);
  validateBackgroundMockMounts('agentcc-gateway', [...gatewayMounts].reverse());
});

for (const [name, mutate] of [
  ['real credential source', (mounts: typeof gatewayMounts) => { mounts[1].Source = '/real/credentials.json'; }],
  ['writable credential suppression', (mounts: typeof gatewayMounts) => { mounts[1].RW = true; }],
  ['non-bind credential suppression', (mounts: typeof gatewayMounts) => { mounts[1].Type = 'volume'; }],
  ['wrong credential destination', (mounts: typeof gatewayMounts) => { mounts[1].Destination = '/app/other.json'; }],
  ['additional mount', (mounts: typeof gatewayMounts) => { mounts.push({ ...mounts[1], Destination: '/extra' }); }],
  ['duplicate suppression mount', (mounts: typeof gatewayMounts) => { mounts.push({ ...mounts[1] }); }],
  ['missing suppression mount', (mounts: typeof gatewayMounts) => { mounts.pop(); }],
  ['missing config mount', (mounts: typeof gatewayMounts) => { mounts.shift(); }],
  ['writable config mount', (mounts: typeof gatewayMounts) => { mounts[0].RW = true; }],
] as const) {
  test(`managed mock background rejects ${name}`, () => {
    const mounts = structuredClone(gatewayMounts); mutate(mounts);
    expect(() => validateBackgroundMockMounts('agentcc-gateway', mounts)).toThrow('STOP: managed mock');
  });
}

test('managed mock background never permits the gateway exception on the mock server', () => {
  const mockLlmMounts = [
    { Type: 'bind', Source: '/fixture/server.mjs', Destination: '/srv/server.mjs', RW: false },
    { Type: 'bind', Source: '/fixture/wire.mjs', Destination: '/srv/wire.mjs', RW: false },
  ];
  validateBackgroundMockMounts('mock-llm', mockLlmMounts);
  validateBackgroundMockMounts('mock-llm', [...mockLlmMounts].reverse());
  expect(() => validateBackgroundMockMounts('mock-llm', [mockLlmMounts[0]])).toThrow('STOP: managed mock');
  expect(() => validateBackgroundMockMounts('mock-llm', [
    ...mockLlmMounts,
    { Type: 'bind', Source: '/fixture/extra.mjs', Destination: '/srv/extra.mjs', RW: false },
  ])).toThrow('STOP: managed mock');
  expect(() => validateBackgroundMockMounts('mock-llm', [
    mockLlmMounts[0],
    { ...mockLlmMounts[1], RW: true },
  ])).toThrow('STOP: managed mock');
  expect(() => validateBackgroundMockMounts('mock-llm', gatewayMounts)).toThrow('STOP: managed mock');
});

test('managed mock background credential env is allowed only with verified gateway suppression', () => {
  const env = { ...backgroundEnvironment, GOOGLE_APPLICATION_CREDENTIALS: '/app/Vertex_AI_Creds.json' };
  validateMockEnvironment('agentcc-gateway', env, true, gatewayMounts);
  expect(() => validateMockEnvironment('agentcc-gateway', env, true)).toThrow('STOP: managed mock');
  for (const service of ['backend', 'worker', 'mock-llm']) {
    expect(() => validateMockEnvironment(service, env, true, gatewayMounts)).toThrow('STOP: managed mock');
  }
  expect(() => validateMockEnvironment('agentcc-gateway', { ...env, GOOGLE_APPLICATION_CREDENTIALS: '/other.json' },
    true, gatewayMounts)).toThrow('STOP: managed mock');
  for (const changed of [{ Source: '/real/credentials.json' }, { RW: true }, { Type: 'volume' },
    { Destination: '/other.json' }]) {
    expect(() => validateMockEnvironment('agentcc-gateway', env, true,
      [gatewayMounts[0], { ...gatewayMounts[1], ...changed }])).toThrow('STOP: managed mock');
  }
});

test('managed mock background opt-in rejects old routes and missing required settings', () => {
  validateMockRouting(source, true);
  const old = parse(source);
  old.providers.openai.models = old.providers.openai.models.filter((name: string) => name !== 'turing_flash');
  validateMockRouting(stringify(old)); // Judge-only callers retain the old supported contract.
  expect(() => validateMockRouting(stringify(old), true)).toThrow('missing background capability');
  validateMockEnvironment('worker', backgroundEnvironment, true);
  for (const key of Object.keys(backgroundEnvironment)) {
    const env: Record<string, string> = { ...backgroundEnvironment }; delete env[key];
    expect(() => validateMockEnvironment('worker', env, true), key).toThrow('STOP: managed mock');
  }
  validateMockEnvironment('agentcc-gateway', backgroundEnvironment, true);
  expect(() => validateMockEnvironment('agentcc-gateway', {}, true)).toThrow('required agentcc-gateway');
});

for (const [name, value] of Object.entries({
  MODEL_SERVING_URL: 'https://serving.invalid', AGENTCC_INTERNAL_URL: 'https://gateway.invalid',
  AGENTCC_INTERNAL_API_KEY: 'real-key', EE_LICENSE_KEY: 'license', ENV_TYPE: 'production',
  FUTURE_AGI_TELEMETRY_DISABLED: 'false', NO_STARTUP_DB_MUTATIONS: 'false', OTEL_ENABLED: 'true',
  TEMPORAL_HOST: 'remote:7233', TEMPORAL_NAMESPACE: 'another', TEMPORAL_EXCLUDED_QUEUES: 'agent_compass',
  HTTPS_PROXY: 'http://proxy.invalid', NODE_OPTIONS: '--require=other', LD_PRELOAD: 'other', PYTHONPATH: '/other',
  OPENAI_API_KEY: 'real-key', GOOGLE_APPLICATION_CREDENTIALS: '/key.json', AWS_SESSION_TOKEN: 'token',
  MAILGUN_API_KEY: 'e2e-mock', SLACK_WEBHOOK_CHANNEL: 'https://notify.invalid',
  DEPLOYMENT_TELEMETRY_SLACK_WEBHOOK: 'https://notify.invalid', SENTRY_ENABLED: 'true', SENTRY_DSN: 'remote',
  ERROR_LOGS_WEBHOOK: 'https://notify.invalid', MIX_PANEL_TOKEN: 'token',
  EMAIL_BACKEND: 'django.core.mail.backends.smtp.EmailBackend',
})) {
  test(`managed mock background rejects unsafe ${name} before registration and reads`, async () => {
    const fake = registrationDouble();
    await expect(registerMockModel(fake.actor, fake.probe, async () => {
      await Promise.resolve();
      validateMockEnvironment('worker', { ...backgroundEnvironment, [name]: value }, true);
    })).rejects.toThrow('STOP: managed mock');
    expect(fake.calls).toEqual([]);
    expect(fake.readCount()).toBe(0);
  });
}

test('managed mock background rechecks an awaited safety veto immediately before dispatch', async () => {
  const fake = registrationDouble();
  let safe = true;
  let checks = 0;
  const model = await registerMockModel(fake.actor, fake.probe, async () => {
    await Promise.resolve(); checks++;
    validateMockEnvironment('worker', { ...backgroundEnvironment,
      MODEL_SERVING_URL: safe ? 'http://mock-llm:8080' : 'http://other:8080' }, true);
  });
  const reads = fake.readCount();
  const registrations = fake.calls.length;
  safe = false;
  await expect(model.assertReady()).rejects.toThrow('MODEL_SERVING_URL');
  expect(checks).toBe(3);
  expect(fake.calls).toHaveLength(registrations);
  expect(fake.readCount()).toBe(reads);
});

for (const evalBackground of [false, true]) {
  test(`managed mock refuses a private-provider or foreign control-plane gateway (background=${evalBackground})`, () => {
    for (const service of ['backend', 'worker', 'agentcc-gateway']) {
      validateMockEnvironment(service, { ...backgroundEnvironment, AGENTCC_CONTROL_PLANE_URL: 'http://backend',
        AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS: 'false' }, evalBackground);
      for (const override of [{ AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS: 'true' },
        { AGENTCC_CONTROL_PLANE_URL: 'https://control-plane.invalid' }] as Record<string, string>[]) {
        expect(() => validateMockEnvironment(service, { ...backgroundEnvironment, ...override }, evalBackground))
          .toThrow('unsupported gateway override');
      }
    }
  });
}

test('managed mock background refuses a sandbox provider credential', () => {
  expect(() => validateMockEnvironment('worker', { ...backgroundEnvironment, DAYTONA_API_KEY: 'e2e-mock' }, true))
    .toThrow('credential override');
  expect(() => validateMockEnvironment('worker', { ...backgroundEnvironment, E2B_API_KEY: 'e2e-mock' }, true))
    .toThrow('credential override');
  expect(() => validateMockEnvironment('backend', { ...backgroundEnvironment, DAYTONA_API_KEY: 'e2e-mock' }, true))
    .toThrow('credential override');
  validateMockEnvironment('backend', {
    ...backgroundEnvironment,
    HOSTED_SANDBOX_PROVIDER: 'daytona',
    DAYTONA_API_URL: 'http://mock-daytona:8080/api',
    DAYTONA_API_KEY: 'e2e-mock',
    ALK_DAYTONA_SNAPSHOT: 'e2e-mock',
    AGENTCC_BASE_URL: 'http://agentcc-gateway:8080',
    AGENTCC_HARNESS_API_KEY: E2E.gatewayInternalKey,
  }, true);
});

// What Compose gives Standalone's `app`: docker-compose.yml's environment
// interpolated from standalone-e2e.env plus bin/e2e's generated gateway
// credentials (the overlay resets env_file).
function composedStandaloneEnvironment(): Record<string, string> {
  const vars: Record<string, string> = {
    ...Object.fromEntries(readFileSync(new URL('../stack/standalone-e2e.env', import.meta.url), 'utf8')
      .split('\n').filter(line => /^[A-Z_][A-Z0-9_]*=/.test(line))
      .map(line => [line.slice(0, line.indexOf('=')), line.slice(line.indexOf('=') + 1)])),
    AGENTCC_INTERNAL_API_KEY: E2E.gatewayInternalKey,
    AGENTCC_ADMIN_TOKEN: E2E.gatewayAdminToken,
  };
  const compose = parse(readFileSync(new URL('../../docker-compose.yml', import.meta.url), 'utf8'));
  const overlay = parse(readFileSync(new URL('../stack/docker-compose.standalone-e2e.yml', import.meta.url), 'utf8'));
  const environment = { ...compose.services.app.environment, ...overlay.services.app.environment };
  return Object.fromEntries(Object.entries(environment as Record<string, unknown>)
    .map(([key, value]) => [key, String(value ?? '').replace(/\$\{([A-Z0-9_]+)(?::?-([^}]*))?\}/g,
      (_, name: string, fallback?: string) => (Object.hasOwn(vars, name) ? vars[name] : fallback) || '')]));
}

for (const evalBackground of [false, true]) {
  test(`managed mock accepts the Standalone app environment Compose builds (background=${evalBackground})`, () => {
    validateStandaloneAppEnvironment(composedStandaloneEnvironment(), evalBackground);
  });
}

for (const service of ['backend', 'worker']) {
  test(`managed mock accepts ${service} keys to the stack's own TrajectDB only`, () => {
    const keys = { TRAJECTDB_API_KEY: 'stack-made-key', TRAJECTDB_ADMIN_API_KEY: 'stack-made-admin-key',
      TRAJECTDB_READER_API_KEY: 'stack-made-reader-key' };
    const validate = (extra: Record<string, string>) =>
      validateMockEnvironment(service, { ...backgroundEnvironment, ...extra }, true);
    validate({ ...keys, TRAJECTDB_URL: 'http://trajectdb:4318' });
    for (const url of ['https://trajectdb.invalid', 'http://trajectdb:4318.invalid', '']) {
      expect(() => validate({ ...keys, TRAJECTDB_URL: url })).toThrow('TrajectDB key for another server');
    }
    // The collector's key goes to FI_TRAJECTDB_URL, whatever the app's own URL is.
    expect(() => validate({ TRAJECTDB_URL: 'http://trajectdb:4318', FI_TRAJECTDB_API_KEY: 'stack-made-key',
      FI_TRAJECTDB_URL: 'https://trajectdb.invalid' })).toThrow('(FI_TRAJECTDB_API_KEY)');
    expect(() => validate({ TRAJECTDB_URL: 'http://trajectdb:4318', OTHER_TRAJECTDB_API_KEY: 'private-key' }))
      .toThrow('non-mock provider key');
  });
}

for (const [name, override, reason] of [
  ['real provider key', { OPENAI_API_KEY: 'private-provider-key' }, 'non-mock provider key'],
  ['remote TrajectDB', { TRAJECTDB_URL: 'https://trajectdb.invalid' }, 'TrajectDB key for another server'],
  ['remote collector TrajectDB', { FI_TRAJECTDB_URL: 'https://trajectdb.invalid' }, 'TrajectDB key for another server'],
  ['Sentry DSN', { SENTRY_DSN: 'https://sentry.invalid/1' }, 'credential override'],
  ['proxy', { HTTPS_PROXY: 'http://proxy.invalid' }, 'proxy/preload override'],
  ['mail sender domain', { MAILGUN_SENDER_DOMAIN: 'mail.invalid' }, 'credential override'],
  ['private provider URLs', { AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS: 'true' }, 'unsupported gateway override'],
  ['foreign control plane', { AGENTCC_CONTROL_PLANE_URL: 'https://control-plane.invalid' }, 'unsupported gateway override'],
  ['unknown gateway setting', { AGENTCC_BASE_URL: 'https://gateway.invalid' }, 'unsupported gateway override'],
  ['nonlocal mail', { EMAIL_BACKEND: 'django.core.mail.backends.smtp.EmailBackend' }, 'nonlocal email backend'],
  ['Sentry', { SENTRY_ENABLED: 'true' }, 'Sentry must be disabled'],
  ['telemetry', { FUTURE_AGI_TELEMETRY_DISABLED: 'false' }, 'required app FUTURE_AGI_TELEMETRY_DISABLED'],
] as [string, Record<string, string>, string][]) {
  test(`managed mock refuses a Standalone app with a ${name} override`, () => {
    expect(() => validateStandaloneAppEnvironment({ ...composedStandaloneEnvironment(), ...override }, false))
      .toThrow(reason);
  });
}

test('managed mock refuses a Standalone app without the telemetry opt-out', () => {
  const env = composedStandaloneEnvironment();
  delete env.FUTURE_AGI_TELEMETRY_DISABLED;
  expect(() => validateStandaloneAppEnvironment(env, false)).toThrow('required app FUTURE_AGI_TELEMETRY_DISABLED');
});

// The same pins as Distributed's backend and worker (validateMockEnvironment),
// with Standalone's loopback gateway and Temporal.
for (const [key, evalBackground] of [['AGENTCC_ADMIN_TOKEN', false], ['EE_LICENSE_KEY', true],
  ['MAILGUN_API_KEY', true]] as [string, boolean][]) {
  test(`managed mock refuses a Standalone app without ${key} (background=${evalBackground})`, () => {
    const env = composedStandaloneEnvironment();
    delete env[key];
    expect(() => validateStandaloneAppEnvironment(env, evalBackground)).toThrow(`required app ${key} mismatch`);
  });
}

// A stand-in `docker` on PATH answers the read-only calls the inspection makes
// (bin/e2e compose passes through to it), so the whole inspection runs offline.
const fakeDockerScript = `#!/bin/sh
if [ -n "$FAKE_DOCKER_FAIL" ]; then echo "$FAKE_DOCKER_FAIL $*" >&2; exit 1; fi
case " $* " in
  *" context inspect "*) cat "$FAKE_DOCKER/context.json" ;;
  *" network inspect e2e-link-network "*) cat "$FAKE_DOCKER/link-network.json" ;;
  *" network inspect "*) cat "$FAKE_DOCKER/network.json" ;;
  *" compose "*" config "*) cat "$FAKE_DOCKER/config.json" ;;
  *" compose "*" ps "*) cat "$FAKE_DOCKER/ps.txt" ;;
  *" inspect "*) cat "$FAKE_DOCKER/containers.json" ;;
  *) echo "unexpected docker call" >&2; exit 64 ;;
esac
`;
const repoFile = (path: string) => fileURLToPath(new URL(`../${path}`, import.meta.url));
type FakeContainer = { service: string; ports?: Record<string, string>; cmd?: string[]; entrypoint?: string[];
  env?: Record<string, string>; extraHosts?: string[]; mounts?: [string, string][];
  volumes?: [string, string, boolean][] };

function fakeStack(stack: 'standalone' | 'distributed') {
  const project = stack === 'standalone' ? 'futureagi-e2e-standalone' : 'futureagi-e2e';
  const network = `${project}_default`;
  const port = (url: string) => new URL(url).port;
  const gatewayConfig = repoFile('stack/gateway.e2e.yaml');
  const mock: FakeContainer = { service: 'mock-llm', cmd: ['node', '/srv/server.mjs'], entrypoint: ['docker-entrypoint.sh'],
    mounts: [[repoFile('stack/mock-llm/server.mjs'), '/srv/server.mjs'], [repoFile('stack/mock-llm/wire.mjs'), '/srv/wire.mjs']] };
  const mockSlack: FakeContainer = { service: 'mock-slack', cmd: ['node', '/srv/server.mjs'], entrypoint: ['docker-entrypoint.sh'],
    ports: { '8080/tcp': port(E2E.slackMockUrl) },
    mounts: [[repoFile('stack/mock-slack/server.mjs'), '/srv/server.mjs']] };
  const mockGoogle: FakeContainer = { service: 'mock-google', cmd: ['/srv/server.py'], entrypoint: ['python'],
    ports: { '28443/tcp': port(E2E.googleMockUrl) },
    mounts: [[repoFile('stack/mock-google/server.py'), '/srv/server.py']],
    volumes: [['/owned/google-tls', '/tls', true]] };
  const stores: FakeContainer[] = [{ service: 'postgres', ports: { '5432/tcp': port(E2E.pgUrl) } },
    { service: 'trajectdb', ports: { '4318/tcp': port(E2E.tdbUrl) } }];
  const services: FakeContainer[] = stack === 'standalone' ? [{ service: 'app', env: composedStandaloneEnvironment(),
    ports: { '3000/tcp': port(E2E.appUrl), '8000/tcp': port(E2E.apiUrl), '8080/tcp': port(E2E.gatewayUrl) },
    extraHosts: [],
    volumes: [['/owned/google-tls', '/run/google-fixture-tls', false]],
    mounts: [[gatewayConfig, '/etc/futureagi/secrets/agentcc.yaml'], ['/dev/null', '/etc/futureagi/secrets/vertex.json'],
      [repoFile('stack/backend/settings_e2e.py'), '/app/backend/tfc/settings/e2e.py'],
      [repoFile('stack/backend/urls_e2e.py'), '/app/backend/tfc/urls_e2e.py'],
      [repoFile('stack/backend/e2e_clean_signup.py'), '/app/backend/accounts/views/e2e_clean_signup.py'],
      [repoFile('stack/backend/e2e_feed_issue.py'), '/app/backend/tracer/views/e2e_feed_issue.py'],
      [repoFile('stack/backend/e2e_google.py'), '/app/backend/tfc/views/e2e_google.py']],
  }, mock, mockGoogle, ...stores] : [{ service: 'agentcc-gateway', cmd: ['--config', '/app/config.yaml'],
    entrypoint: ['/app/agentcc-gateway'], ports: { '8080/tcp': port(E2E.gatewayUrl) },
    mounts: [[gatewayConfig, '/app/config.yaml']] }, mock, mockSlack, mockGoogle,
  { service: 'backend', ports: { '80/tcp': port(E2E.apiUrl) }, env: { OPENAI_API_KEY: 'e2e-mock', REQUESTS_CA_BUNDLE: '/run/google-fixture-tls/ca.pem' },
    volumes: [['/owned/google-tls', '/run/google-fixture-tls', false]] },
  { service: 'worker' }, { service: 'frontend', ports: { '8080/tcp': port(E2E.appUrl) } }, ...stores];
  const containers = services.map((c, i) => ({
    Id: String(i + 1).repeat(64), Image: `sha256:${String(i + 1).repeat(64)}`,
    State: { Running: true, StartedAt: '2999-01-01T00:00:00Z' },
    Config: { Labels: { 'com.docker.compose.service': c.service, 'com.docker.compose.project': project },
      // Keep shared application telemetry defaults separate from service-specific fixtures.
      Env: Object.entries({
        ...(['backend', 'worker'].includes(c.service) ? { FUTURE_AGI_TELEMETRY_URL: 'http://127.0.0.1:9' } : {}),
        ...c.env,
      }).map(([key, value]) => `${key}=${value}`), Cmd: c.cmd ?? [], Entrypoint: c.entrypoint ?? [] },
    HostConfig: { ExtraHosts: c.extraHosts ?? null },
    Mounts: [
      ...(c.mounts ?? []).map(([Source, Destination]) => ({ Type: 'bind', Source, Destination, RW: false })),
      ...(c.volumes ?? []).map(([Source, Destination, RW]) => ({ Type: 'volume', Source, Destination, RW })),
    ],
    NetworkSettings: { Networks: { [network]: { NetworkID: 'e2e-network',
      // Standalone's in-app gateway answers the Distributed gateway name on the default network.
      Aliases: c.service === 'app' ? [c.service, 'agentcc-gateway'] : [c.service], IPAddress: '172.18.0.2' },
      ...(['app', 'backend', 'worker'].includes(c.service) ? {
        [`${project}_link-public`]: { NetworkID: 'e2e-link-network', Aliases: [c.service], IPAddress: '11.23.0.2' },
      } : {}) },
      Ports: Object.fromEntries(Object.entries(c.ports ?? {}).map(([p, host]) => [p, [{ HostIp: '127.0.0.1', HostPort: host }]])) },
  }));
  return {
    'context.json': [{ Endpoints: { docker: { Host: 'unix:///var/run/docker.sock' } } }],
    'config.json': { name: project, networks: { default: { name: network },
      'link-public': { name: `${project}_link-public` } }, services: {} },
    'link-network.json': [{ Driver: 'bridge', Internal: true, Labels: {
      'com.docker.compose.project': project, 'com.docker.compose.network': 'link-public',
    } }],
    'ps.txt': containers.map(c => c.Id).join('\n'),
    'containers.json': containers,
    'network.json': [{ Driver: 'bridge', Labels: { 'com.docker.compose.project': project, 'com.docker.compose.network': 'default' } }],
  } as Record<string, any>;
}

function withFakeDocker<T>(dir: string, stack: 'standalone' | 'distributed', files: Record<string, unknown>,
  inspect: () => T, fail = ''): T {
  mkdirSync(dir, { recursive: true });
  writeFileSync(`${dir}/docker`, fakeDockerScript, { mode: 0o755 });
  for (const [name, body] of Object.entries(files)) writeFileSync(`${dir}/${name}`, typeof body === 'string' ? body : JSON.stringify(body));
  mkdirSync(`${dir}/status`, { recursive: true });
  const saved = Object.fromEntries(['PATH', 'DOCKER_CONTEXT', 'DOCKER_HOST', 'E2E_STACK', 'E2E_HOST_UPDATE_STATUS_DIR', 'FAKE_DOCKER', 'FAKE_DOCKER_FAIL']
    .map(key => [key, process.env[key]]));
  Object.assign(process.env, { PATH: `${dir}:${process.env.PATH}`, DOCKER_CONTEXT: 'e2e-fake', E2E_STACK: stack,
    E2E_HOST_UPDATE_STATUS_DIR: `${dir}/status`, FAKE_DOCKER: dir, FAKE_DOCKER_FAIL: fail });
  delete process.env.DOCKER_HOST;
  try {
    return inspect();
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
  }
}

const offlineEndpoints = () => [E2E.appUrl, E2E.apiUrl, E2E.gatewayUrl, E2E.pgUrl, E2E.tdbUrl, E2E.slackMockUrl]
  .every(url => new URL(url).hostname === 'localhost');

for (const variant of ['valid', 'writable', 'wrong-source', 'wrong-destination', 'non-bind', 'extra', 'worker'] as const) {
  test(`managed mock offline inspection checks the ${variant} host status bind`, ({}, testInfo) => {
    test.skip(!offlineEndpoints(), 'attach mode points the harness at another host');
    const dir = testInfo.outputPath('docker');
    const files = fakeStack('distributed');
    const containers = files['containers.json'];
    const backend = containers.find((c: any) => c.Config.Labels['com.docker.compose.service'] === 'backend');
    const worker = containers.find((c: any) => c.Config.Labels['com.docker.compose.service'] === 'worker');
    const mount = { Type: variant === 'non-bind' ? 'volume' : 'bind',
      Source: variant === 'wrong-source' ? dir : `${dir}/status`,
      Destination: variant === 'wrong-destination' ? '/app' : '/run/futureagi-host-update',
      RW: variant === 'writable' };
    if (variant === 'worker') worker.Mounts = [mount];
    else backend.Mounts.push(...(variant === 'extra' ? [mount, { ...mount, Destination: '/extra' }] : [mount]));
    const inspect = () => withFakeDocker(dir, 'distributed', files, () => inspectManagedMock());
    if (variant === 'valid') expect(inspect().services.map(service => service.service)).toContain('backend');
    else expect(inspect).toThrow('STOP: managed mock');
  });
}

for (const stack of ['standalone', 'distributed'] as const) {
  test(`managed mock inspects a well-formed ${stack} stack offline`, ({}, testInfo) => {
    test.skip(!offlineEndpoints(), 'attach mode points the harness at another host');
    const receipt = withFakeDocker(testInfo.outputPath('docker'), stack, fakeStack(stack), () => inspectManagedMock());
    expect(receipt.services.map(s => s.service)).toEqual(stack === 'standalone'
      ? ['app', 'mock-llm', 'mock-google', 'postgres', 'trajectdb']
      : ['agentcc-gateway', 'mock-llm', 'mock-slack', 'mock-google', 'backend', 'worker', 'frontend', 'postgres', 'trajectdb']);
  });

  test(`managed mock refuses a ${stack} network the project does not own`, ({}, testInfo) => {
    test.skip(!offlineEndpoints(), 'attach mode points the harness at another host');
    const files = fakeStack(stack);
    files['network.json'][0].Driver = 'host';
    expect(() => withFakeDocker(testInfo.outputPath('docker'), stack, files, () => inspectManagedMock()))
      .toThrow('STOP: managed mock unmanaged network');
  });

  test(`managed mock ${stack} inspection failures never echo arguments or Docker output`, ({}, testInfo) => {
    test.skip(!offlineEndpoints(), 'attach mode points the harness at another host');
    expect(() => withFakeDocker(testInfo.outputPath('docker'), stack, fakeStack(stack), () => inspectManagedMock(),
      'private-provider-credential')).toThrow(/^STOP: managed mock read-only Docker inspection failed \(code=unknown, status=1, signal=unknown\)$/);
  });
}

// Custom model API bases refuse loopback, so the gateway name must reach
// Standalone's `app` over the default network, not a host-file loopback alias.
for (const variant of ['loopback-extra-host', 'missing', 'fixture-network', 'other-service'] as const) {
  test(`managed mock refuses a Standalone agentcc-gateway alias (${variant})`, ({}, testInfo) => {
    test.skip(!offlineEndpoints(), 'attach mode points the harness at another host');
    const files = fakeStack('standalone');
    const find = (service: string) => files['containers.json'].find((c: any) =>
      c.Config.Labels['com.docker.compose.service'] === service);
    const app = find('app');
    const nets = app.NetworkSettings.Networks;
    const defaultNet = nets['futureagi-e2e-standalone_default'];
    if (variant === 'loopback-extra-host') {
      app.HostConfig.ExtraHosts.push('agentcc-gateway:127.0.0.1');
      defaultNet.Aliases = ['app'];
    } else if (variant === 'missing') defaultNet.Aliases = ['app'];
    else if (variant === 'fixture-network') nets['futureagi-e2e-standalone_link-public'].Aliases.push('agentcc-gateway');
    else find('mock-llm').NetworkSettings.Networks['futureagi-e2e-standalone_default'].Aliases.push('agentcc-gateway');
    expect(() => withFakeDocker(testInfo.outputPath('docker'), 'standalone', files, () => inspectManagedMock()))
      .toThrow(variant === 'loopback-extra-host' ? 'STOP: managed mock service app extra_hosts override'
        : 'STOP: managed mock agentcc-gateway alias mismatch');
  });
}

test('managed stack routing has runtime labels, network and read-only source proof', async ({}, testInfo) => {
  const receipt = inspectManagedMock();
  // Standalone runs the gateway, backend, worker and UI in one `app` container
  // (lib/managed-mock-standalone.ts).
  expect(receipt.services.map(s => s.service)).toEqual(process.env.E2E_STACK === 'standalone'
    ? ['app', 'mock-llm', 'mock-google', 'postgres', 'trajectdb']
    : ['agentcc-gateway', 'mock-llm', 'mock-slack', 'mock-google', 'backend', 'worker', 'frontend', 'postgres', 'trajectdb']);
  expect(receipt.gatewaySha).toMatch(/^[a-f0-9]{64}$/);
  expect(receipt.mockSha).toMatch(/^[a-f0-9]{64}$/);
  await testInfo.attach('verified-managed-mock', { contentType: 'application/json', body: JSON.stringify(receipt) });
});

// Distributed post-recreation attestation. Deliberately outside the offline
// `--grep 'managed mock'` selection; no actor/model fixture or dispatch.
const backgroundTest = process.env.E2E_STACK === 'standalone' ? test.skip : test;
backgroundTest('managed background routing has source, serving health and owned poller proof', async ({}, testInfo) => {
  // The Standalone inspection does not re-express the background constructor
  // attestation (managed-mock-background.py pins Distributed host names).
  const receipt = inspectManagedMock({ evalBackground: true });
  await testInfo.attach('verified-managed-background-routing', {
    contentType: 'application/json', body: JSON.stringify(receipt),
  });
  expect(receipt.background?.capability).toBe('eval-clustering');
});

// Two independent tests with the same fixture/model and --workers=1 prove a
// fresh org each time: registration refuses any pre-existing org+gpt-4o row.
// No module-level prior-test state, cleanup or browser is needed.
for (const ordinal of [1, 2]) {
  isolatedTest(`test-scoped mock model registration ${ordinal} remains isolated`, async ({ actor, probe, mockModel }, testInfo) => {
    await mockModel.assertReady();
    const rows = await probe.pg<{ id: string; organization_id: string; workspace_id: string; user_model_id: string }>(
      'SELECT id,organization_id,workspace_id,user_model_id FROM model_hub_customaimodel WHERE organization_id=$1 AND deleted=false',
      [actor.organizationId]);
    expect(rows).toEqual([{ id: mockModel.id, organization_id: actor.organizationId,
      workspace_id: actor.workspaceId, user_model_id: MOCK_MODEL }]);
    await testInfo.attach('isolated-model-scope', { contentType: 'application/json',
      body: JSON.stringify({ rows, route: MOCK_BASE }) });
  });
}
