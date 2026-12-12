// HR-CJ-01 part 2 consumer. Real qualification passes main's composed API ORM
// executor and deployed-copy exports. Unit doubles prove this consumer's
// fallibility only; they never certify Console or turn a release part ON.
import { ConsoleAdmission, type ConsoleOrmExecutor } from './console-admission';
import { HostAssertionClient, type RouteIdentityAssertion } from './host-assertion';
import { bindLM708, type LM708, type StackIdentity } from './lm708';
import { compareRouteManifests, type RouteCopies } from './public-ingress';
import type { ScopeActor } from './scope-actors';

type Actor = Pick<ScopeActor, 'organizationId' | 'workspaceId' | 'tokens'>;
export interface ConsoleAdmissionProofInput {
  manifest: LM708;
  stack: StackIdentity;
  routeCopies: RouteCopies;
  /** Executes the supplied exact public fixture script in the composed FA API.
   * No compose files or private EE sources are opened by this consumer. */
  orm: ConsoleOrmExecutor;
  actors: readonly [Actor, Actor];
  hosts: { api: string; public: string };
  embed: { path: string; contentType: string; allowed: RouteIdentityAssertion; denied: RouteIdentityAssertion };
}

export async function verifyConsoleAdmission(input: ConsoleAdmissionProofInput) {
  if (input.actors.length !== 2 || input.actors[0].organizationId === input.actors[1].organizationId)
    throw new Error('Console admission proof requires two distinct organizations');
  if (typeof input.orm !== 'function') throw new Error('HARNESS-GAP HR-CJ-01: composed API ORM executor required');
  // Both witnesses precede the first mutation. Never silently substitute local
  // source manifests for deployed copies or infer applicability from HTTP.
  bindLM708(input.manifest, input.stack);
  const manifests = compareRouteManifests(input.routeCopies, input.manifest);
  const controls: ConsoleAdmission[] = [];
  const clients: HostAssertionClient[] = [];
  const phases: string[] = [];
  const check = (condition: boolean) => { if (!condition) throw new Error('Console admission proof observation mismatch'); };
  const capabilities = async (client: HostAssertionClient): Promise<boolean> => {
    const result = await client.assert('api', '/api/capabilities/', {
      status: 200, contentType: 'application/json', route: { label: 'console-capabilities', matches: r => {
        const body = JSON.parse(r.body.toString());
        return typeof body.features?.omega_console?.allowed === 'boolean';
      } },
    });
    return JSON.parse(result.body.toString()).features.omega_console.allowed;
  };
  const observe = async (a: boolean, b: boolean) => {
    for (const [i, allowed] of [a, b].entries()) {
      check(await capabilities(clients[i]) === allowed);
      const state = await controls[i].read();
      check(state.admitted === allowed && state.paused === false && state.entryPresent === true);
      await clients[i].assert('public', input.embed.path, { status: allowed ? 200 : 404,
        contentType: input.embed.contentType, route: allowed ? input.embed.allowed : input.embed.denied });
    }
  };
  let failed = false;
  try {
    for (const actor of input.actors) {
      clients.push(await HostAssertionClient.open(input.hosts, { kind: 'session', actor }));
      controls.push(await ConsoleAdmission.open(actor.organizationId, input.orm));
    }
    const original = await Promise.all(clients.map(capabilities));
    for (const [i, control] of controls.entries()) {
      const state = await control.read();
      check(state.entryPresent === false && state.admitted === original[i] && state.paused === false);
      check((await control.deny()).admitted === false);
    }
    await observe(false, false);
    phases.push('both-denied');
    check((await controls[0].admit()).admitted === true);
    await observe(true, false);
    phases.push('a-admitted-b-denied');
    check((await controls[0].deny()).admitted === false);
    await observe(false, false);
    phases.push('both-denied-again');
    for (const control of controls) await control.dispose();
    for (const [i, client] of clients.entries()) check(await capabilities(client) === original[i]);
    phases.push('restored');
  } catch {
    failed = true;
  } finally {
    // Dispose every opened resource even if another cleanup fails. Admission
    // cleanup must precede client teardown, and a cleanup failure fails proof.
    const removed = await Promise.allSettled(controls.map(control => control.dispose()));
    const closed = await Promise.allSettled(clients.map(client => client.dispose()));
    failed ||= [...removed, ...closed].some(result => result.status === 'rejected');
  }
  if (failed) throw new Error('Console admission proof failed (details withheld)');
  return { schemaVersion: 'console-admission-proof/v1', passed: true, releaseAccepted: false,
    lm708Digest: input.manifest.digest, manifests, phases,
    admission: controls.map(control => control.receipts), hosts: clients.map(client => client.receipts) };
}
