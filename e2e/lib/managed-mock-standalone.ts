import { catalogOAuthFixture, DISTINCT_REGISTRATION_ENV } from './catalog-oauth-fixture.mjs';
import { subfeatureDeclaration } from '../stack/mcp-subfeature-selection.mjs';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
// Standalone's stack for inspectManagedMock (lib/managed-mock.ts), used only
// when E2E_STACK=standalone (bin/e2e targets docker-compose.yml +
// e2e/stack/docker-compose.standalone-e2e.yml, project futureagi-e2e-standalone).
//
// The one inspector checks what both stacks share: localhost endpoints and an
// explicit local Docker context; every service running in the managed project
// on its default bridge network (and the public members on e2e-public); the
// harness ports; the mock's read-only sources;
// and gateway.e2e.yaml routing every model to mock-llm only. In Standalone the
// gateway, API, workers and UI all run in the single `app` container, so this
// adds what differs:
//   - the gateway reads its profile's config (lib/profile.ts: gateway.e2e.yaml,
//     or gateway.r7alt.yaml under E2E_GATEWAY_PROFILE=r7alt) from a read-only bind;
//   - `app`'s only extra hosts are the in-app sandbox and the gateway alias;
//   - the Google credential placeholder is the read-only named volume on
//     /etc/futureagi/secrets/vertex (no host bind, including /dev/null, and
//     nothing mounted at /etc/futureagi/secrets/vertex.json);
//   - `app` carries no real provider key, licence, notification credential or
//     proxy, its gateway wiring stays on loopback, and telemetry is off.
// The public-classified e2e-public network (lib/public-network.ts) holds `app`,
// mock-llm, webhook-sink and smtp-sink; the shared inspector checks it.
// The mcp and mcp-signin profiles (H-MCP, lib/profile.ts) adds `mcp-mock`, agentcc-mcpmock: on
// e2e-public only (no default network, so no way out of the host), at its pinned
// address and alias, from the image `bin/e2e build mcpmock` tags, with exactly its
// entrypoint and command, no mount and only the reviewed authentication selection; and the gateway
// file must be exactly stock plus MCP_DELTA, naming no MCP upstream.
// Not re-expressed: the Python constructor attestation of the background eval
// client (managed-mock-background.py pins Distributed hostnames such as
// temporal:7233 and agentcc-gateway:8080). evalBackground therefore adds only
// the environment pins Distributed's backend and worker carry (requiredMockValues).
import { E2E } from './env';
import { containerEnvironment, mockFile, profileFile, profileMountReason, requiredMockValues, requireSafe, replicaDeclared, sinkFile,
  validateEnvironmentEntries, type Container, type MockStack, type MockTopology } from './managed-mock';
import { PROFILE_RUNS_MCP_MOCK, type WalkGatewayProfile } from './profile';
import { MCP_MOCK, PUBLIC_NETWORK } from './public-network';
import { WALK_MOCKS } from './walk-mock-contract';

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

// docker-compose.yml app: the gateway, the API it syncs from and Temporal share the container.
const STANDALONE: MockTopology = { gateway: 'http://127.0.0.1:8080', controlPlane: 'http://127.0.0.1:8000',
  temporal: '127.0.0.1:7233', settingsModule: 'tfc.settings.e2e' };

export const STANDALONE_CREDENTIAL_DESTINATION = '/etc/futureagi/secrets/vertex';
export const STANDALONE_CREDENTIAL_VOLUME_KEY = 'vertex-credentials-placeholder';
export const STANDALONE_CREDENTIAL_VOLUME = `futureagi-e2e-standalone_${STANDALONE_CREDENTIAL_VOLUME_KEY}`;
const LEGACY_VERTEX_CREDENTIAL_DESTINATION = '/etc/futureagi/secrets/vertex.json';

export type StandaloneMount = Container['Mounts'][number] & { Name?: string };

/** Enforces that Standalone's `app` carries only the read-only named-volume
 * credential placeholder (no host bind, including /dev/null, and no mount at
 * /etc/futureagi/secrets/vertex.json or under the placeholder directory). */
export function validateStandaloneCredentialMounts(mounts: readonly StandaloneMount[]): void {
  const legacy = mounts.filter(m => m.Destination === LEGACY_VERTEX_CREDENTIAL_DESTINATION);
  requireSafe(legacy.length === 0,
    `app Google credential mount at ${LEGACY_VERTEX_CREDENTIAL_DESTINATION} must be absent (no host bind)`);
  const nested = mounts.filter(m => m.Destination.startsWith(`${STANDALONE_CREDENTIAL_DESTINATION}/`));
  requireSafe(nested.length === 0,
    `app Google credential directory ${STANDALONE_CREDENTIAL_DESTINATION} must not have nested mounts`);
  const placeholder = mounts.filter(m => m.Destination === STANDALONE_CREDENTIAL_DESTINATION);
  requireSafe(
    placeholder.length === 1 &&
      placeholder[0].Type === 'volume' &&
      placeholder[0].Name === STANDALONE_CREDENTIAL_VOLUME &&
      placeholder[0].RW === false,
    `app Google credential mount must be the read-only named volume ${STANDALONE_CREDENTIAL_VOLUME} at ${STANDALONE_CREDENTIAL_DESTINATION}`,
  );
}

export function validateStandaloneAppEnvironment(env: Record<string, string>, evalBackground: boolean): void {
  // One container runs the gateway and the workers, so the strict checks always apply.
  validateEnvironmentEntries('app', env, STANDALONE, true);
  for (const [key, value] of Object.entries(requiredMockValues(STANDALONE, evalBackground))) {
    requireSafe(env[key] === value, `required app ${key} mismatch`);
  }
}

const root = fileURLToPath(new URL('../../', import.meta.url));
// OME-1159: bin/e2e adds docker-compose.mcp-replica-fixture.yml (the connector
// catalogue and the MCP mock's CA) to the H8 replica exactly when the profile's
// overlays in gateway-profiles.json include one of these, the overlays that
// mount that fixture on the app (lib/mcp-catalog.ts validateMcpAppMounts).
export const MCP_FIXTURE_OVERLAYS = ['e2e/stack/docker-compose.mcp-e2e.yml', 'e2e/stack/docker-compose.mcp-otel-e2e.yml'];
export function replicaMountsMcpFixture(profile: WalkGatewayProfile): boolean {
  const table = JSON.parse(readFileSync(`${root}e2e/stack/gateway-profiles.json`, 'utf8'));
  const overlays = Object.hasOwn(table, profile) ? table[profile].overlays : undefined;
  return Array.isArray(overlays) && overlays.some((o: string) => MCP_FIXTURE_OVERLAYS.includes(o));
}
const REPLICA_FIXTURE_MOUNTS: Record<string, string> = {
  '/opt/e2e/mcp/catalog': `${root}e2e/.mcp/catalog`,
  '/opt/e2e/mcp/ca.pem': `${root}e2e/.mcp/ca.pem`,
};
const real = (path: string) => existsSync(path) ? realpathSync(path) : path;

/** agentcc-gateway-2 as docker-compose.mcp-replica.yml (plus, for the fixture
 * profiles, docker-compose.mcp-replica-fixture.yml) starts it beside `app`. */
export function validateReplicaContainer(r: Container, app: Container, profile: WalkGatewayProfile): void {
  const fixture = replicaMountsMcpFixture(profile);
  const extra = r.Mounts.filter(m => m.Destination !== '/etc/futureagi/secrets/agentcc.yaml');
  const fixtureMount = (m: Container['Mounts'][number]) => fixture && Object.hasOwn(REPLICA_FIXTURE_MOUNTS, m.Destination) &&
    m.Type === 'bind' && !m.RW && real(m.Source) === real(REPLICA_FIXTURE_MOUNTS[m.Destination]);
  requireSafe(r.Image === app.Image &&
    JSON.stringify(r.HostConfig.Tmpfs) === JSON.stringify({ '/data': 'rw,noexec,nosuid,size=16m' }) &&
    extra.every(m => (m.Type === 'tmpfs' && m.Destination === '/data') || fixtureMount(m)) &&
    (!fixture || Object.keys(REPLICA_FIXTURE_MOUNTS).every(d => extra.filter(m => m.Destination === d).length === 1)) &&
    JSON.stringify(r.Config.Entrypoint) === JSON.stringify(['agentcc-gateway']), 'replica image, entrypoint or mount mismatch');
  const env = containerEnvironment(r);
  requireSafe(env.SSL_CERT_FILE === (fixture ? '/opt/e2e/mcp/ca.pem' : undefined), 'replica TLS trust differs from its profile');
  validateEnvironmentEntries('agentcc-gateway-2', env, STANDALONE, true);
  for (const [key, value] of Object.entries({ AGENTCC_REDIS_ADDRESS: '127.0.0.1:6380', AGENTCC_REDIS_DB: '4',
    AGENTCC_REDIS_PASSWORD: 'local-dev-only-redis-password', AGENTCC_PORT: '8081',
    AGENTCC_CONTROL_PLANE_URL: STANDALONE.controlPlane, AGENTCC_SYNC_INTERVAL: '60s' })) {
    requireSafe(env[key] === value, `replica required ${key} mismatch`);
    if (key.startsWith('AGENTCC_REDIS_')) requireSafe(containerEnvironment(app)[key] === value,
      `app/replica ${key} mismatch`);
  }
}

/** The services the Standalone inspection checks under `profile`. */
export const standaloneServices = (profile: WalkGatewayProfile = 'stock') => ['app', 'mock-llm', 'webhook-sink', 'smtp-sink', 'postgres',
  'clickhouse', ...WALK_MOCKS];

/** agentcc-mcpmock as bin/e2e starts it under the mcp profile. */
export function validateMcpMockContainer(c: Container): void {
  requireSafe(c.Config.Image === MCP_MOCK.image && same(c.Config.Entrypoint, MCP_MOCK.entrypoint) &&
    same(c.Config.Cmd ?? [], MCP_MOCK.command) && c.Mounts.length === 0 &&
    Object.keys(c.NetworkSettings.Ports ?? {}).every(port => !c.NetworkSettings.Ports[port]?.length),
  'mcp-mock is not agentcc-mcpmock as the mcp profile runs it');
  const env = containerEnvironment(c);
  requireSafe(env.E2E_MCP_MOCK_AUTH === subfeatureDeclaration().mockAuth, 'mcp-mock auth does not match the declared selection');
  const expectedRegistration = catalogOAuthFixture() ? '1' : undefined;
  requireSafe(env[DISTINCT_REGISTRATION_ENV] === expectedRegistration,
    'mcp-mock registration mode does not match the declared selection');
  validateEnvironmentEntries(MCP_MOCK.service, env, STANDALONE, true);
}

export function standaloneMockStack(evalBackground: boolean, profile: WalkGatewayProfile = 'stock'): MockStack {
  const replica = replicaDeclared();
  return {
    profile,
    project: 'futureagi-e2e-standalone',
    extraNetworks: { app: ['link-public'] },
    services: [...standaloneServices(profile), ...(replica ? ['agentcc-gateway-2'] : [])],
    networkNamespace: replica ? { 'agentcc-gateway-2': 'app' } : undefined,
    publicMembers: PUBLIC_NETWORK.members.standalone.filter(service => !PROFILE_RUNS_MCP_MOCK[profile] || service !== MCP_MOCK.service),
    publicOnly: PROFILE_RUNS_MCP_MOCK[profile] ? PUBLIC_NETWORK.publicOnly.mcp : [],
    // The overlay adds the agentcc-gateway alias for flows that register the
    // Distributed gateway URL. docker-compose.yml no longer maps code-executor into
    // the app (the Standalone executor has its own routing).
    extraHosts: { app: ['agentcc-gateway:127.0.0.1'] },
    endpoints: [
      ...(replica ? [['app', '8081/tcp', process.env.E2E_GATEWAY_REPLICA_URL ?? 'http://localhost:28091'] as [string, string, string]] : []),
      ['app', '3000/tcp', E2E.appUrl], ['app', '8000/tcp', E2E.apiUrl], ['app', '8080/tcp', E2E.gatewayUrl],
      ['postgres', '5432/tcp', E2E.pgUrl], ['clickhouse', '8123/tcp', E2E.chUrl],
      ['mock-llm', '8080/tcp', E2E.mockLlmUrl], ['webhook-sink', '8080/tcp', E2E.webhookSinkUrl],
      ['smtp-sink', '8025/tcp', E2E.mailSinkUrl],
    ],
    sources: [
      ...(replica ? [['agentcc-gateway-2', '/etc/futureagi/secrets/agentcc.yaml', profileFile(profile),
        ['--config', '/etc/futureagi/secrets/agentcc.yaml'], profileMountReason(profile)] as [string, string, string, string[], string]] : []),
      ...([
        ['settings_e2e.py', '/app/backend/tfc/settings/e2e.py'],
        ['urls_e2e.py', '/app/backend/tfc/urls_e2e.py'],
        ['e2e_clean_signup.py', '/app/backend/accounts/views/e2e_clean_signup.py'],
        ['e2e_feed_issue.py', '/app/backend/tracer/views/e2e_feed_issue.py'],
      ] as [string, string][]).map(([source, destination]): [string, string, string] =>
        ['app', destination, fileURLToPath(new URL(`../stack/backend/${source}`, import.meta.url))]),
      ['app', '/etc/futureagi/secrets/agentcc.yaml', profileFile(profile), undefined, profileMountReason(profile)],
      ['mock-llm', '/srv/server.mjs', mockFile, ['node', '/srv/server.mjs']],
      ['webhook-sink', '/srv/server.mjs', sinkFile, ['node', '/srv/server.mjs']],
    ],
    check: ({ selected }) => {
      validateStandaloneCredentialMounts(selected.app.Mounts);
      validateStandaloneAppEnvironment(containerEnvironment(selected.app), evalBackground);
      if (replica) validateReplicaContainer(selected['agentcc-gateway-2'], selected.app, profile);
      if (PROFILE_RUNS_MCP_MOCK[profile]) validateMcpMockContainer(selected[MCP_MOCK.service]);
      return undefined;
    },
  };
}
