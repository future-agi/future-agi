import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync, realpathSync, statSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { parseDocument } from 'yaml';
import { E2E } from './env';
import type { TestActor } from './provisioning';
import type { StateProbe } from './state-probe';
import { standaloneMockStack } from './managed-mock-standalone';

// docker-compose.distributed.yml backend-env; gateway.e2e.yaml providers.openai.
export const MOCK_MODEL = 'gpt-4o';
export const MOCK_BASE = 'http://agentcc-gateway:8080/v1';
export const MOCK_SERVING_BASE = 'http://mock-llm:8080';
// The stack's generated AGENTCC_INTERNAL_API_KEY (bin/e2e).
export const MOCK_KEY = E2E.gatewayInternalKey;
const root = fileURLToPath(new URL('../../', import.meta.url));
export const gatewayFile = `${root}e2e/stack/gateway.e2e.yaml`;
export const mockFile = `${root}e2e/stack/mock-llm/server.mjs`;
export const mockWireFile = `${root}e2e/stack/mock-llm/wire.mjs`;
const hash = (value: string | Buffer) => createHash('sha256').update(value).digest('hex');
export const requireSafe = (ok: unknown, reason: string): void => {
  if (!ok) throw new Error(`STOP: managed mock ${reason}`);
};
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/** Strict safety contract, not a general gateway config validator. No env expansion,
 * aliases, extra providers, presets, model maps, mirrors, tools, control plane or
 * static guardrail rules. Gateway config.Load expands env; registry.NewRegistry
 * applies these routing knobs.
 */
export function validateMockRouting(source: string, evalBackground = false): void {
  const doc = parseDocument(source, { uniqueKeys: true });
  requireSafe(doc.errors.length === 0, 'invalid gateway YAML');
  let cfg;
  try { cfg = doc.toJS({ maxAliasCount: 0 }); }
  catch { throw new Error('STOP: managed mock aliased gateway YAML'); }
  requireSafe(cfg && same(Object.keys(cfg).sort(), ['cache', 'guardrails', 'logging', 'providers', 'server']),
    'unexpected gateway sections');
  // Both Distributed and Standalone mount gateway.e2e.yaml. Admit only its local
  // exact-cache fixture (GW-E2E-007), never Redis, semantic providers or edge routes.
  const cache = cfg.cache ?? {};
  requireSafe(same(Object.keys(cache).sort(), ['backend', 'default_ttl', 'edge', 'enabled', 'max_entries', 'semantic']) &&
    cache.enabled === true && cache.backend === 'memory' && cache.default_ttl === '30m' && cache.max_entries === 10000 &&
    same(Object.keys(cache.semantic ?? {}), ['enabled']) && cache.semantic.enabled === false &&
    same(Object.keys(cache.edge ?? {}), ['enabled']) && cache.edge.enabled === false,
  'unexpected cache configuration');
  // The engine switch lets org-configured checks run (GW-E2E-004). Static rules and
  // streaming checks are refused: a rule names its own upstream, outside the mock.
  const guardrails = cfg.guardrails ?? {};
  requireSafe(same(Object.keys(guardrails).sort(), ['default_timeout', 'enabled', 'fail_open']) &&
    guardrails.enabled === true && guardrails.fail_open === true && guardrails.default_timeout === '5s',
  'unexpected guardrails configuration');
  requireSafe(same(Object.keys(cfg.providers ?? {}).sort(), ['openai', 'openrouter', 'perplexity', 'typesafe']),
    'provider set is not mock-only');
  for (const [name, provider] of Object.entries(cfg.providers) as [string, any][]) {
    requireSafe(same(Object.keys(provider).sort(), ['api_format', 'api_key', 'base_url', 'conn_pool_size',
      'default_timeout', 'max_concurrent', 'models']), 'unexpected provider fields');
    requireSafe(provider.base_url === 'http://mock-llm:8080' && provider.api_key === 'e2e-mock' &&
      provider.api_format === (name === 'openai' ? 'openai' : 'systemone'),
    'upstream route or key is not the deterministic mock');
    const pinned: Record<string, string[]> = {
      openrouter: ['openai/gpt-6-luna-decisions', 'typesafe/jev-1.13', 'typesafe/jev-1.14', '~typesafe/jev-latest'],
      perplexity: ['pplx-decider-flash-v1.2', 'pplx-decider-v1.2'],
      typesafe: ['jev-1.13.0', 'jev-1.14.0', 'jev-latest'],
    };
    const routes = Array.isArray(provider.models) ? [...provider.models].sort() : [];
    if (name !== 'openai') {
      requireSafe(same(routes, pinned[name]), 'unexpected decision model routes');
      continue;
    }
    const judgeModels = ['gpt-3.5-turbo', 'gpt-4-turbo', 'gpt-4o', 'gpt-4o-mini', 'gpt-6-luna', 'o1', 'o1-mini'];
    requireSafe(same(routes, [...judgeModels, 'turing_flash']) ||
      (!evalBackground && same(routes, judgeModels)), 'unexpected model routes or missing background capability');
  }
  requireSafe(Object.keys(cfg.server).every(k => ['port', 'host', 'read_timeout', 'write_timeout',
    'idle_timeout', 'shutdown_timeout', 'max_request_body_size', 'default_request_timeout',
    'max_request_timeout'].includes(k)) &&
    cfg.server.port === 8080 && cfg.server.host === '0.0.0.0', 'unexpected gateway server settings');
  requireSafe(same(Object.keys(cfg.logging), ['level']) &&
    ['debug', 'info', 'warn', 'error'].includes(cfg.logging.level), 'unexpected logging configuration');
  requireSafe(!JSON.stringify(cfg).includes('$'), 'environment-dependent gateway configuration');
}

/** Refused in every E2E container: a proxy or preload can reroute or rewrite any call. */
const PROXY_OR_PRELOAD = /^(https?_proxy|all_proxy|node_options|ld_preload|pythonpath|pythonstartup)$/i;
/** Licence, notification and credential settings, refused wherever the inspection
 * is strict: the Distributed background opt-in, and always in Standalone. */
const CREDENTIAL_OVERRIDE = /^(EE_LICENSE_KEY|SENTRY_DSN|SLACK_.*|DEPLOYMENT_TELEMETRY_SLACK_WEBHOOK|ERROR_LOGS_WEBHOOK|MIX_PANEL_TOKEN|MAILGUN_.*|SMTP_.*|SENDGRID_.*|RESEND_.*|AWS_SESSION_TOKEN|GOOGLE_APPLICATION_CREDENTIALS|DAYTONA_API_KEY|E2B_API_KEY)$/;
/** Keys to the stack's own TrajectDB, never a provider's. Each goes to the
 * TRAJECTDB_URL (or the collector's FI_TRAJECTDB_URL) beside it, so a key is
 * refused when that URL is any other server. */
const STORE_KEY = /^(FI_)?TRAJECTDB_(?:ADMIN_|READER_)?API_KEY$/;
const STORE_URL = 'http://trajectdb:4318';
const MOCK_SLACK_ENV: Record<string, string> = {
  SLACK_CLIENT_ID: 'e2e-client',
  SLACK_CLIENT_SECRET: 'e2e-secret',
  SLACK_OAUTH_AUTHORIZE_URL: 'http://localhost:28081/oauth/v2/authorize',
  SLACK_REDIRECT_URI: 'http://localhost:8100/integrations/slack/callback/',
  SLACK_API_URL: 'http://mock-slack:8080/api',
};

/** Where the gateway, the API it syncs from and Temporal listen: their own
 * services in Distributed, loopback inside Standalone's one `app` container. */
export interface MockTopology { gateway: string; controlPlane: string; temporal: string; settingsModule: string }
const DISTRIBUTED: MockTopology = { gateway: 'http://agentcc-gateway:8080', controlPlane: 'http://backend',
  temporal: 'temporal:7233', settingsModule: 'tfc.settings.e2e' };

function gatewayValues({ gateway, controlPlane }: MockTopology) {
  const allowed: Record<string, string> = { AGENTCC_INTERNAL_API_KEY: MOCK_KEY,
    AGENTCC_ADMIN_TOKEN: E2E.gatewayAdminToken,
    AGENTCC_INTERNAL_URL: gateway, AGENTCC_GATEWAY_INTERNAL_URL: gateway };
  // Control-plane wiring of the gateway, in both compose files: it pulls keys
  // from the API and posts request logs back. No provider route,
  // credential or network allowance: private provider URLs stay refused.
  const wiring: Record<string, string> = { AGENTCC_CONTROL_PLANE_URL: controlPlane,
    AGENTCC_CONTROL_PLANE_TOKEN: allowed.AGENTCC_ADMIN_TOKEN, AGENTCC_SYNC_ON_STARTUP: 'true',
    AGENTCC_SYNC_INTERVAL: '60s', AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS: 'false' };
  return { allowed, wiring };
}

/** The checks every variable of one container passes, in both stacks. `strict`
 * adds the licence, notification and credential refusals and the local-mail and
 * Sentry-off pins. Empty values mean unset: disabled per settings.py.
 */
export function validateEnvironmentEntries(service: string, env: Record<string, string>, topology: MockTopology,
  strict: boolean, mounts: Container['Mounts'] = []): void {
  const { allowed, wiring } = gatewayValues(topology);
  const adminListenAddr = topology.gateway === 'http://127.0.0.1:8080' ? '127.0.0.1:8081' : ':8081';
  const adminPortUrl = topology.gateway.replace(':8080', ':8081');
  for (const [key, value] of Object.entries(env)) {
    if (!value) continue;
    requireSafe(!PROXY_OR_PRELOAD.test(key), `${service} has a proxy/preload override`);
    // The E2E backend enables webhook authentication; the worker may leave it
    // unset. E2E overlays also shorten gateway log/OTLP flush ticks to 250ms.
    // None of these grants a provider route or credential override.
    if (key.startsWith('AGENTCC_')) requireSafe(allowed[key] === value || wiring[key] === value ||
      (key === 'AGENTCC_WEBHOOK_SECRET' && value === 'e2e-agentcc-webhook-secret') ||
      (key === 'AGENTCC_GATEWAY_PORT' && (value === '28090' || value === '28091')) ||
      (key === 'AGENTCC_GOMEMLIMIT' && value === '768MiB') ||
      (key === 'AGENTCC_BASE_URL' && value === topology.gateway) ||
      (key === 'AGENTCC_ADMIN_URL' && (value === topology.gateway || value === adminPortUrl)) ||
      (key === 'AGENTCC_ADMIN_LISTEN_ADDR' && value === adminListenAddr) ||
      (key === 'AGENTCC_HARNESS_API_KEY' && value === MOCK_KEY) ||
      ((key === 'AGENTCC_LOG_FLUSH_INTERVAL' || key === 'AGENTCC_OTLP_FLUSH_INTERVAL') && value === '250ms'),
    `${service} has an unsupported gateway override (${key})`);
    const store = STORE_KEY.exec(key);
    if (store) {
      requireSafe(env[`${store[1] ?? ''}TRAJECTDB_URL`] === STORE_URL,
        `${service} has a TrajectDB key for another server (${key})`);
    } else if (/_API_KEY$/.test(key) || ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'].includes(key)) {
      requireSafe(value === MOCK_KEY || value === 'e2e-mock', `${service} has a non-mock provider key (${key})`);
    }
    if (!strict) continue;
    if (service === 'agentcc-gateway' && key === 'GOOGLE_APPLICATION_CREDENTIALS' &&
        value === '/app/Vertex_AI_Creds.json') {
      validateBackgroundMockMounts(service, mounts);
      continue; // Exact root-Compose /dev/null suppression, never a credential.
    }
    if (key.startsWith('SLACK_') && ['backend', 'worker'].includes(service) &&
        env.SLACK_API_URL === MOCK_SLACK_ENV.SLACK_API_URL &&
        MOCK_SLACK_ENV[key] === value) continue;
    if (service === 'backend' && key === 'DAYTONA_API_KEY' &&
        env.DAYTONA_API_URL === 'http://mock-daytona:8080/api' && value === 'e2e-mock') continue;
    requireSafe(!CREDENTIAL_OVERRIDE.test(key), `${service} has a license, notification or credential override (${key})`);
    if (key === 'EMAIL_BACKEND') requireSafe(value === 'django.core.mail.backends.console.EmailBackend', 'nonlocal email backend');
    if (key === 'SENTRY_ENABLED') requireSafe(value === 'false', 'Sentry must be disabled');
  }
}

/** Values the containers running the API and the workers must carry, checked
 * even when absent: the gateway wiring and the telemetry opt-out, plus, with the
 * background opt-in, the mock serving URL, the local Temporal and no licence or
 * mail key. Distributed checks them with the opt-in only; Standalone always.
 */
export function requiredMockValues(topology: MockTopology, evalBackground: boolean): Record<string, string> {
  // An opted-out install sends nothing; the loopback URL keeps any send local anyway.
  const pins = { ...gatewayValues(topology).allowed, FUTURE_AGI_TELEMETRY_DISABLED: 'true',
    FUTURE_AGI_TELEMETRY_URL: 'http://127.0.0.1:9' };
  if (!evalBackground) return pins;
  return { ...pins, MODEL_SERVING_URL: MOCK_SERVING_BASE, ENV_TYPE: 'local', EE_LICENSE_KEY: '',
    NO_STARTUP_DB_MUTATIONS: 'true', OTEL_ENABLED: 'false', TEMPORAL_HOST: topology.temporal,
    TEMPORAL_NAMESPACE: 'default', DJANGO_SETTINGS_MODULE: topology.settingsModule, MAILGUN_API_KEY: '' };
}

/** Required values are checked even when absent. No license or generic-provider
 * fallback. Pure validation so offline tests never need Docker, API or SDK requests.
 */
export function validateMockEnvironment(service: string, env: Record<string, string>, evalBackground = false,
  mounts: Container['Mounts'] = []): void {
  validateEnvironmentEntries(service, env, DISTRIBUTED, evalBackground, mounts);
  // Registration happens on ordinary startup, not just background eval runs.
  if (['backend', 'worker'].includes(service)) {
    requireSafe(env.FUTURE_AGI_TELEMETRY_URL === requiredMockValues(DISTRIBUTED, false).FUTURE_AGI_TELEMETRY_URL,
      `required ${service} FUTURE_AGI_TELEMETRY_URL mismatch`);
  }
  if (!evalBackground) return;
  const { allowed } = gatewayValues(DISTRIBUTED);
  if (service === 'agentcc-gateway') {
    for (const key of ['AGENTCC_INTERNAL_API_KEY', 'AGENTCC_ADMIN_TOKEN']) {
      requireSafe(env[key] === allowed[key], `required ${service} ${key} mismatch`);
    }
  }
  if (!['backend', 'worker'].includes(service)) return;
  for (const [key, value] of Object.entries(requiredMockValues(DISTRIBUTED, true))) {
    requireSafe(env[key] === value, `required ${service} ${key} mismatch`);
  }
  if (service === 'worker') {
    requireSafe(env.TEMPORAL_ALL_QUEUES === 'true' && env.TEMPORAL_EXCLUDED_QUEUES === 'simulation_runner',
      'worker must include the native agent_compass queue');
  }
}

export interface Container {
  Id: string; Image: string; State: { Running: boolean; StartedAt: string };
  Config: { Labels: Record<string, string>; Env: string[]; Cmd: string[]; Entrypoint: string[] };
  HostConfig: { ExtraHosts: string[] | null; Dns?: string[]; DnsSearch?: string[] };
  Mounts: { Type: string; Source: string; Destination: string; RW: boolean }[];
  NetworkSettings: { Networks: Record<string, { NetworkID: string; Aliases: string[]; IPAddress: string }>;
    Ports: Record<string, { HostIp: string; HostPort: string }[] | null> };
}

export function validateBackgroundMockMounts(service: string, mounts: Container['Mounts']): void {
  const gateway = service === 'agentcc-gateway';
  requireSafe(gateway || service === 'mock-llm', 'unsupported mock mount service');
  const primary = mounts.filter(m => m.Destination === (gateway ? '/app/config.yaml' : '/srv/server.mjs'));
  // inspectManagedMock separately pins this primary source's real path/hash.
  requireSafe(primary.length === 1 && primary[0].Type === 'bind' && primary[0].RW === false,
    `unexpected ${service} source mount`);
  requireSafe(mounts.length === 2, `unexpected additional ${service} mount`);
  if (gateway) {
    // Root Compose intentionally masks any packaged Google credential file.
    const suppressed = mounts.filter(m => m.Destination === '/app/Vertex_AI_Creds.json');
    requireSafe(suppressed.length === 1 && suppressed[0].Type === 'bind' &&
      suppressed[0].Source === '/dev/null' && suppressed[0].RW === false,
    'gateway credential suppression must be an exact read-only /dev/null bind');
  } else {
    const wire = mounts.filter(m => m.Destination === '/srv/wire.mjs');
    requireSafe(wire.length === 1 && wire[0].Type === 'bind' && wire[0].RW === false,
      'unexpected mock-llm wire mount');
  }
}
/** The public report is the only application bind allowed in Distributed E2E.
 * Missing integration keeps the old mount-free contract. Never infer the expected
 * source from inspect output; bin/e2e exports the independently chosen host slot.
 */
export function validateApplicationMounts(service: string, mounts: Container['Mounts'],
  expectedDirectory = process.env.E2E_HOST_UPDATE_STATUS_DIR): void {
  requireSafe(['backend', 'worker'].includes(service), 'unsupported application mount service');
  if (mounts.length === 0) return;
  requireSafe(service === 'backend' && mounts.length === 1 && expectedDirectory,
    `${service} has application mounts`);
  const mount = mounts[0];
  requireSafe(mount.Type === 'bind' && mount.RW === false && mount.Destination === '/run/futureagi-host-update',
    'unexpected backend status mount');
  let matches = false;
  try {
    matches = statSync(expectedDirectory!).isDirectory() &&
      realpathSync(mount.Source) === realpathSync(expectedDirectory!);
  } catch { /* Missing/unreadable paths fail closed without exposing host paths. */ }
  requireSafe(matches, 'backend status mount source mismatch');
}

export interface MockReceipt {
  context: string; project: string; networkId: string; gatewaySha: string; mockSha: string;
  services: { service: string; id: string; image: string; startedAt: string }[];
  background?: { capability: 'eval-clustering'; sourceHashes: Record<string, string>; probeSha: string;
    processes: unknown[] };
}

const INSPECTION_TIMEOUT_MS = 30_000;

export function managedMockInspectionError(error: unknown, operation?: string): Error {
  const failure = (error ?? {}) as { stderr?: unknown; code?: unknown; status?: unknown; signal?: unknown };
  const stderr = String(failure.stderr ?? '').trim();
  if (failure.code !== 'ETIMEDOUT' && /^STOP: managed mock background [a-zA-Z0-9 _/.:=-]{1,200}$/.test(stderr)) return new Error(stderr);
  // Never expose command arguments, SDK text or Docker output (they can hold credentials).
  const code = ['ETIMEDOUT', 'ENOBUFS', 'ENOENT', 'EACCES'].includes(String(failure.code)) ? failure.code : 'unknown';
  const status = Number.isInteger(failure.status) ? failure.status : 'unknown';
  const signal = ['SIGTERM', 'SIGKILL', 'SIGABRT', 'SIGSEGV'].includes(String(failure.signal)) ? failure.signal : 'unknown';
  const cause = new Error(`STOP: managed mock read-only Docker inspection failed (code=${code}, status=${status}, signal=${signal})`);
  return operation && code === 'ETIMEDOUT' ? new Error(`${operation} timed out after ${INSPECTION_TIMEOUT_MS} ms`, { cause }) : cause;
}

/** One E2E stack's shape for inspectMockStack, which checks what every stack
 * shares: a local daemon, the managed project's services on its one bridge
 * network, the published harness ports, the mock's read-only sources and the
 * gateway routing. `check` adds the rest: entrypoints, mounts, environment.
 */
export interface MockStack {
  /** The Compose project bin/e2e must resolve to, where the stack pins one. */
  project?: string;
  /** Compose SERVICE keys, never machine-specific/generated container names. */
  services: string[];
  /** Named, internal fixture networks only; all other additions are refused. */
  extraNetworks?: Record<string, string[]>;
  /** Exact extra_hosts per service; every other service has none. */
  extraHosts?: Record<string, string[]>;
  /** [service, container port, the harness endpoint it must publish]. */
  endpoints: [string, string, string][];
  /** [service, mount destination, repo source, exact command]: read-only binds. */
  sources: [string, string, string, string[]?][];
  check(inspection: StackInspection): MockReceipt['background'];
}
export interface StackInspection {
  context: string; network: string; selected: Record<string, Container>;
  config: { services: Record<string, { image: string }> };
  run(file: string, args: string[], input?: string, operation?: string): string;
  docker(...args: string[]): string;
}

export const containerEnvironment = (c: Container): Record<string, string> =>
  Object.fromEntries(c.Config.Env.filter(s => s.includes('=')).map(s => { const i = s.indexOf('='); return [s.slice(0, i), s.slice(i + 1)]; }));

/** Read-only Docker calls only. Never print compose config / inspect output: it
 * contains secrets. CI may use a verified local default daemon; local users must
 * select their context explicitly. An unattested attach target FAILS, never skips.
 */
export function inspectManagedMock({ evalBackground = false }: { evalBackground?: boolean } = {}): MockReceipt {
  // Standalone: one `app` container instead of backend/worker/gateway/frontend.
  return inspectMockStack(process.env.E2E_STACK === 'standalone'
    ? standaloneMockStack(evalBackground) : distributedMockStack(evalBackground), evalBackground);
}

/** Exact network membership, never an arbitrary additional-network allowance. */
export function validateMockNetworks(service: string, c: Container, expected: string[]): void {
  requireSafe(expected.every(Boolean) &&
    same(Object.keys(c.NetworkSettings.Networks).sort(), [...expected].sort()) &&
    expected.every(name => c.NetworkSettings.Networks[name].Aliases.includes(service)) &&
    !c.HostConfig.Dns?.length && !c.HostConfig.DnsSearch?.length,
  `service ${service} network or DNS override`);
}

export function validateFixtureNetwork(net: { Driver: string; Internal: boolean; Labels: Record<string, string> },
  project: string, name: string): void {
  requireSafe(name === 'link-public' && net.Driver === 'bridge' && net.Internal === true &&
    net.Labels['com.docker.compose.project'] === project && net.Labels['com.docker.compose.network'] === name,
  'unmanaged fixture network');
}

function inspectMockStack(stack: MockStack, evalBackground: boolean): MockReceipt {
  for (const endpoint of [E2E.appUrl, E2E.apiUrl, E2E.gatewayUrl, E2E.pgUrl, E2E.tdbUrl, E2E.slackMockUrl, E2E.googleMockUrl]) {
    requireSafe(new URL(endpoint).hostname === 'localhost', 'requires localhost endpoints');
  }
  const context = process.env.DOCKER_CONTEXT || (process.env.CI ? 'default' : '');
  requireSafe(context, 'requires an explicit Docker context outside CI');
  requireSafe(!process.env.DOCKER_HOST, 'DOCKER_HOST override is not supported');
  const run = (file: string, args: string[], input?: string, operation?: string) => {
    try {
      return execFileSync(file, args, { encoding: 'utf8', timeout: INSPECTION_TIMEOUT_MS, killSignal: 'SIGKILL', input, maxBuffer: 2 * 1024 * 1024,
        env: { ...process.env, DOCKER_CONTEXT: context }, stdio: ['pipe', 'pipe', 'pipe'] });
    } catch (error) {
      throw managedMockInspectionError(error, operation);
    }
  };
  const docker = (...args: string[]) => run('docker', ['--context', context, ...args]);
  const [daemon] = JSON.parse(docker('context', 'inspect', context));
  requireSafe(daemon.Endpoints?.docker?.Host?.startsWith('unix://'), 'daemon is not local');
  const compose = (...args: string[]) => run(`${root}bin/e2e`, ['compose', ...args]);
  const config = JSON.parse(compose('config', '--format', 'json'));
  // bin/e2e chooses the managed project from E2E_STACK.
  requireSafe(!stack.project || config.name === stack.project, `project is not ${stack.project}`);
  const ids = compose('ps', '-q', ...stack.services).trim().split(/\s+/);
  requireSafe(ids.length === stack.services.length && ids.every(id => /^[a-f0-9]{64}$/.test(id)), 'services missing or ambiguous');
  const containers: Container[] = JSON.parse(docker('inspect', ...ids));
  const selected: Record<string, Container> = {};
  const network = config.networks.default.name;
  for (const service of stack.services) {
    const matches = containers.filter(c => c.Config.Labels['com.docker.compose.service'] === service);
    requireSafe(matches.length === 1, `service ${service} is ambiguous`);
    const c = selected[service] = matches[0];
    requireSafe(c.State.Running && c.Config.Labels['com.docker.compose.project'] === config.name,
      `service ${service} is not running in the managed project`);
    const extraNetworks = stack.extraNetworks?.[service] ?? [];
    validateMockNetworks(service, c, [network, ...extraNetworks.map(name => config.networks[name]?.name)]);
    for (const name of extraNetworks) {
      const attached = c.NetworkSettings.Networks[config.networks[name].name];
      const [fixtureNet] = JSON.parse(docker('network', 'inspect', attached.NetworkID));
      validateFixtureNetwork(fixtureNet, config.name, name);
    }
    requireSafe(same([...(c.HostConfig.ExtraHosts ?? [])].sort(), stack.extraHosts?.[service] ?? []),
      `service ${service} extra_hosts override`);
  }
  const networkId = selected['mock-llm'].NetworkSettings.Networks[network].NetworkID;
  requireSafe(containers.every(c => c.NetworkSettings.Networks[network].NetworkID === networkId), 'network identity mismatch');
  const [net] = JSON.parse(docker('network', 'inspect', networkId));
  requireSafe(net.Driver === 'bridge' && net.Labels['com.docker.compose.project'] === config.name &&
    net.Labels['com.docker.compose.network'] === 'default', 'unmanaged network');
  for (const [service, port, endpoint] of stack.endpoints) {
    requireSafe(selected[service].NetworkSettings.Ports[port]?.some(p =>
      p.HostPort === new URL(endpoint).port && ['127.0.0.1', '0.0.0.0', '::'].includes(p.HostIp)),
    `endpoint is not published by ${service}`);
  }
  for (const [service, destination, source, command] of stack.sources) {
    const c = selected[service];
    const mounts = c.Mounts.filter(m => m.Destination === destination);
    requireSafe(mounts.length === 1 && mounts[0].Type === 'bind' && !mounts[0].RW &&
      realpathSync(mounts[0].Source) === realpathSync(source), `unexpected ${service} source mount`);
    if (command) requireSafe(same(c.Config.Cmd, command), `unexpected ${service} command`);
    requireSafe(statSync(source).mtimeMs <= Date.parse(c.State.StartedAt), `${service} source changed after startup`);
  }
  validateMockRouting(readFileSync(gatewayFile, 'utf8'), evalBackground);
  const background = stack.check({ context, network, selected, config, run, docker });
  return { context, project: config.name, networkId, gatewaySha: hash(readFileSync(gatewayFile)),
    mockSha: hash(readFileSync(mockFile)), ...(background ? { background } : {}), services: stack.services.map(service => ({ service,
      id: selected[service].Id, image: selected[service].Image, startedAt: selected[service].State.StartedAt })) };
}

function distributedMockStack(evalBackground: boolean): MockStack {
  return {
    extraNetworks: { backend: ['link-public'], worker: ['link-public'] },
    services: ['agentcc-gateway', 'mock-llm', 'mock-slack', 'mock-google', 'backend', 'worker', 'frontend', 'postgres', 'trajectdb',
      ...(evalBackground ? ['temporal'] : [])],
    endpoints: [
      ['mock-google', '28443/tcp', E2E.googleMockUrl],
      ['frontend', '8080/tcp', E2E.appUrl], ['backend', '80/tcp', E2E.apiUrl],
      ['agentcc-gateway', '8080/tcp', E2E.gatewayUrl], ['postgres', '5432/tcp', E2E.pgUrl],
      ['trajectdb', '4318/tcp', E2E.tdbUrl], ['mock-slack', '8080/tcp', E2E.slackMockUrl],
    ],
    sources: [
      ['mock-google', '/srv/server.py', `${root}e2e/stack/mock-google/server.py`, ['/srv/server.py']],
      ['agentcc-gateway', '/app/config.yaml', gatewayFile, ['--config', '/app/config.yaml']],
      ['mock-llm', '/srv/server.mjs', mockFile, ['node', '/srv/server.mjs']],
      ['mock-llm', '/srv/wire.mjs', mockWireFile],
      ['mock-slack', '/srv/server.mjs', `${root}e2e/stack/mock-slack/server.mjs`, ['node', '/srv/server.mjs']],
    ],
    check: ({ context, network, selected, config, run, docker }) => {
      if (evalBackground) {
        for (const service of ['agentcc-gateway', 'mock-llm']) validateBackgroundMockMounts(service, selected[service].Mounts);
      }
      requireSafe(same(selected['agentcc-gateway'].Config.Entrypoint, ['/app/agentcc-gateway']) &&
        same(selected['mock-llm'].Config.Entrypoint, ['docker-entrypoint.sh']) &&
        same(selected['mock-slack'].Config.Entrypoint, ['docker-entrypoint.sh']) &&
        selected['mock-slack'].Mounts.length === 1, 'unexpected gateway/mock entrypoint or mount');
      const environments: Record<string, Record<string, string>> = {};
      for (const service of ['agentcc-gateway', 'mock-llm', 'backend', 'worker']) {
        const env = environments[service] = containerEnvironment(selected[service]);
        validateMockEnvironment(service, env, evalBackground, selected[service].Mounts);
      }
      validateGoogleFixtureMounts(selected.backend, selected['mock-google']);
      for (const service of ['backend', 'worker']) validateApplicationMounts(service,
        selected[service].Mounts.filter(m => service !== 'backend' || m.Destination !== '/run/google-fixture-tls'));
      if (!evalBackground) return undefined;
      // No tag resolution against a registry: local image inspect only. Main must
      // supply the same version pins used to recreate the managed application.
      for (const service of ['backend', 'worker', 'agentcc-gateway', 'mock-llm']) {
        const [image] = JSON.parse(docker('image', 'inspect', config.services[service].image));
        requireSafe(image.Id === selected[service].Image, `${service} configured image differs from running image`);
      }
      requireSafe(selected.backend.Image === selected.worker.Image, 'backend/worker image mismatch');
      const paths = ['entrypoint.sh', 'tfc/settings/settings.py', 'tfc/logging/sentry.py', 'analytics/utils.py', 'analytics/mixpanel_util.py',
        'analytics/product_events.py', 'analytics/posthog_util.py',
        'tfc/management/commands/start_temporal_worker.py', 'tfc/temporal/__init__.py',
        'tfc/temporal/common/client.py', 'tfc/temporal/common/registry.py', 'tfc/temporal/common/worker.py',
        'tracer/tasks/eval_clustering.py', 'tracer/services/eval_tasks/run_entry.py', 'tracer/ee_boundary.py',
        'tracer/queries/eval_clustering.py', 'tracer/utils/eval_clustering.py',
        'ee/usage/services/gateway_llm_client.py', 'ee/agenthub/trace_scanner/eval_cluster_title.py',
        'agentic_eval/core/embeddings/serving_client.py', 'agentic_eval/core/embeddings/embedding_manager.py',
        'agentic_eval/core/utils/model_config.py'];
      const sourceHashes = Object.fromEntries(paths.map(path => [path, hash(readFileSync(`${root}futureagi/${path}`))]));
      for (const [packaged, source] of Object.entries({
        'tfc/settings/e2e.py': 'settings_e2e.py',
        'tfc/urls_e2e.py': 'urls_e2e.py',
        'tracer/views/e2e_feed_issue.py': 'e2e_feed_issue.py',
      })) {
        sourceHashes[packaged] = hash(readFileSync(`${root}e2e/stack/backend/${source}`));
      }
      const probeSource = readFileSync(`${root}e2e/lib/managed-mock-background.py`, 'utf8');
      const addresses = Object.fromEntries(['temporal', 'mock-llm', 'agentcc-gateway'].map(service =>
        [service, selected[service].NetworkSettings.Networks[network].IPAddress]));
      const processes = ['backend', 'worker'].map(service => {
        // Read-only process/source/constructor/GET-health and Describe RPCs only;
        // no Django setup, completion/embed call, registration or task submission.
        const containerId = selected[service].Id;
        return JSON.parse(run('docker', ['--context', context, 'exec', '-i', '-e', 'PYTHONDONTWRITEBYTECODE=1',
          containerId, 'python', '-I', '-B', '-c', probeSource], JSON.stringify({ service, sourceHashes,
          containerId, environment: environments[service], addresses }), `Managed mock background probe in ${containerId}`));
      });
      return { capability: 'eval-clustering', sourceHashes, probeSha: hash(probeSource), processes };
    },
  };
}

/** custom_model.py:248 validates with a LIVE completion before storing the row.
 * Keep the preflight inside registration so callers cannot accidentally invert it.
 */
export async function registerMockModel(actor: TestActor, probe: StateProbe,
  assertStack: () => unknown = () => inspectManagedMock()) {
  await assertStack();
  const existing = await probe.pg('SELECT id FROM model_hub_customaimodel WHERE organization_id=$1 AND user_model_id=$2 AND deleted=false',
    [actor.organizationId, MOCK_MODEL]);
  requireSafe(existing.length === 0, 'model already exists in this test organization');
  const created = await actor.api.post<{ result: { data: { id: string } } }>('/model-hub/custom_models/create/', {
    model_provider: 'openai', model_name: MOCK_MODEL, input_token_cost: 0, output_token_cost: 0,
    config_json: { key: MOCK_KEY, api_base: MOCK_BASE },
  });
  const id = created.result.data.id;
  const rows = () => probe.pg<{ id: string; provider: string; workspace_id: string; key_config: unknown }>(
    `SELECT id,provider,workspace_id,key_config FROM model_hub_customaimodel
     WHERE organization_id=$1 AND user_model_id=$2 AND deleted=false`, [actor.organizationId, MOCK_MODEL]);
  const initial = await rows();
  requireSafe(initial.length === 1 && initial[0].id === id, 'registered model identity mismatch');
  const fingerprint = hash(JSON.stringify(initial[0].key_config));
  const assertReady = async () => {
    await assertStack();
    const current = await rows();
    requireSafe(current.length === 1 && current[0].id === id && current[0].provider === 'openai' &&
      current[0].workspace_id === actor.workspaceId && hash(JSON.stringify(current[0].key_config)) === fingerprint,
    'custom-model identity, credentials or route changed');
  };
  await assertReady();
  return { id, model: MOCK_MODEL, assertReady };
}

/** Trust only the certificate volume shared with the owned mock, never a host CA directory. */
export function validateGoogleFixtureMounts(app: Container, mock: Container): void {
  const reader = app.Mounts.filter(m => m.Destination === '/run/google-fixture-tls');
  const writer = mock.Mounts.filter(m => m.Destination === '/tls');
  requireSafe(reader.length === 1 && writer.length === 1 && reader[0].Type === 'volume' &&
    writer[0].Type === 'volume' && !reader[0].RW && writer[0].RW && reader[0].Source === writer[0].Source,
    'Google fixture certificate volume mismatch');
  requireSafe(same(mock.Config.Entrypoint, ['python']) && mock.Mounts.length === 2,
    'unexpected Google fixture process or mounts');
  requireSafe(containerEnvironment(app).REQUESTS_CA_BUNDLE === '/run/google-fixture-tls/ca.pem',
    'Google fixture certificate trust mismatch');
}
