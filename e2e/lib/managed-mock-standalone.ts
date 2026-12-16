import { fileURLToPath } from 'node:url';
// Standalone's stack for inspectManagedMock (lib/managed-mock.ts), used only
// when E2E_STACK=standalone (bin/e2e targets docker-compose.yml +
// e2e/stack/docker-compose.standalone-e2e.yml, project futureagi-e2e-standalone).
//
// The one inspector checks what both stacks share: localhost endpoints and an
// explicit local Docker context; every service running in the managed project
// on its one bridge network; the harness ports; the mock's read-only sources;
// and gateway.e2e.yaml routing every model to mock-llm only. In Standalone the
// gateway, API, workers and UI all run in the single `app` container, so this
// adds what differs:
//   - the gateway reads e2e/stack/gateway.e2e.yaml from a read-only bind;
//   - `app`'s only extra host is the in-app sandbox, and `agentcc-gateway` is a
//     default-network alias of `app` (its bridge address, never loopback: custom
//     model API bases refuse loopback);
//   - the Google credential file is the read-only /dev/null suppression;
//   - `app` carries no real provider key, licence, notification credential or
//     proxy, its gateway wiring stays on loopback, and telemetry is off.
// Not re-expressed: the Python constructor attestation of the background eval
// client (managed-mock-background.py pins Distributed hostnames such as
// temporal:7233 and agentcc-gateway:8080). evalBackground therefore adds only
// the environment pins Distributed's backend and worker carry (requiredMockValues).
import { E2E } from './env';
import { containerEnvironment, gatewayFile, mockFile, mockWireFile, requiredMockValues, requireSafe, validateEnvironmentEntries, validateGoogleFixtureMounts,
  type Container, type MockStack, type MockTopology } from './managed-mock';

// docker-compose.yml app: the gateway, the API it syncs from and Temporal share the container.
const STANDALONE: MockTopology = { gateway: 'http://127.0.0.1:8080', controlPlane: 'http://127.0.0.1:8000',
  temporal: '127.0.0.1:7233', settingsModule: 'tfc.settings.e2e' };

export function validateStandaloneAppEnvironment(env: Record<string, string>, evalBackground: boolean): void {
  // One container runs the gateway and the workers, so the strict checks always apply.
  validateEnvironmentEntries('app', env, STANDALONE, true);
  for (const [key, value] of Object.entries(requiredMockValues(STANDALONE, evalBackground))) {
    requireSafe(env[key] === value, `required app ${key} mismatch`);
  }
}

/** agentcc-gateway names `app` on the default network only, never another
 * container or a fixture network, so flows reach the in-app gateway. */
export function validateStandaloneGatewayAlias(selected: Record<string, Container>, network: string): void {
  requireSafe(Object.entries(selected).every(([service, c]) => Object.entries(c.NetworkSettings.Networks).every(
    ([name, attached]) => attached.Aliases.includes('agentcc-gateway') === (service === 'app' && name === network))),
  'agentcc-gateway alias mismatch');
}

export function standaloneMockStack(evalBackground: boolean): MockStack {
  return {
    project: 'futureagi-e2e-standalone',
    extraNetworks: { app: ['link-public'] },
    services: ['app', 'mock-llm', 'mock-google', 'postgres', 'clickhouse'],
    // docker-compose.yml maps code-executor to the in-app sandbox. Flows that register
    // the Distributed gateway URL reach `app` through its agentcc-gateway network alias.
    extraHosts: { app: ['code-executor:127.0.0.1'] },
    endpoints: [
      ['mock-google', '28443/tcp', E2E.googleMockUrl],
      ['app', '3000/tcp', E2E.appUrl], ['app', '8000/tcp', E2E.apiUrl], ['app', '8080/tcp', E2E.gatewayUrl],
      ['postgres', '5432/tcp', E2E.pgUrl], ['clickhouse', '8123/tcp', E2E.chUrl],
    ],
    sources: [
      ['mock-google', '/srv/server.py', fileURLToPath(new URL('../stack/mock-google/server.py', import.meta.url)), ['/srv/server.py']],
      ...([
        ['settings_e2e.py', '/app/backend/tfc/settings/e2e.py'],
        ['urls_e2e.py', '/app/backend/tfc/urls_e2e.py'],
        ['e2e_clean_signup.py', '/app/backend/accounts/views/e2e_clean_signup.py'],
        ['e2e_google.py', '/app/backend/tfc/views/e2e_google.py'],
        ['e2e_feed_issue.py', '/app/backend/tracer/views/e2e_feed_issue.py'],
      ] as [string, string][]).map(([source, destination]): [string, string, string] =>
        ['app', destination, fileURLToPath(new URL(`../stack/backend/${source}`, import.meta.url))]),
      ['app', '/etc/futureagi/secrets/agentcc.yaml', gatewayFile],
      ['mock-llm', '/srv/server.mjs', mockFile, ['node', '/srv/server.mjs']],
      ['mock-llm', '/srv/wire.mjs', mockWireFile],
    ],
    check: ({ network, selected }) => {
      validateStandaloneGatewayAlias(selected, network);
      validateGoogleFixtureMounts(selected.app, selected['mock-google']);
      const vertex = selected.app.Mounts.filter(m => m.Destination === '/etc/futureagi/secrets/vertex.json');
      requireSafe(vertex.length === 1 && vertex[0].Source === '/dev/null' && !vertex[0].RW,
        'app Google credential mount must be the read-only /dev/null suppression');
      validateStandaloneAppEnvironment(containerEnvironment(selected.app), evalBackground);
      return undefined;
    },
  };
}
