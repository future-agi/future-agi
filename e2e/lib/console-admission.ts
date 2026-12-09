import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { djangoFixtureCommand } from './django-fixture';
import { E2E } from './env';
import { localHttpUrl } from './host-assertion';

const root = fileURLToPath(new URL('../../', import.meta.url));
const script = readFileSync(new URL('./console-admission.py', import.meta.url), 'utf8');
type Operation = 'available' | 'open' | 'read' | 'admit' | 'deny' | 'dispose';
interface Result { available: boolean; admitted?: boolean; paused?: boolean; entryPresent?: boolean }
/** Main may supply an ORM executor for an already composed API service. It must
 * run this exact script in that service, not implement another admission store.
 * No private compose/config file is read by this harness. */
export type ConsoleOrmExecutor = (script: string, stdin: string) => string | Promise<string>;
export { verifyConsoleAdmission, type ConsoleAdmissionProofInput } from './console-round-trip';
export interface AdmissionReceipt {
  operation: Operation; available: boolean; admitted: boolean | null;
  paused: boolean | null; entryPresent: boolean | null;
}

const standaloneExecutor: ConsoleOrmExecutor = (body, stdin) => {
  if (process.env.E2E_STACK !== 'standalone' ||
      (process.env.E2E_PROFILE && process.env.E2E_PROFILE !== 'stock') ||
      (process.env.E2E_GATEWAY_PROFILE && process.env.E2E_GATEWAY_PROFILE !== 'stock')) {
    throw new Error('Console admission requires standalone stock or a composed API ORM executor');
  }
  localHttpUrl(E2E.apiUrl);
  const env = { ...process.env }; delete env.DOCKER_CONTEXT;
  // model_hub.apps permits shell only in explicit local management mode (the
  // same per-command pin as bin/dev manage). The running API stays mutation-free;
  // hosted environments still refuse this mode in the product guard.
  return execFileSync(`${root}bin/e2e`, ['compose', 'exec', '-T', '-e', 'NO_STARTUP_DB_MUTATIONS=false',
    'app', 'python', 'manage.py', 'shell', '-c', body],
    { env, input: stdin, encoding: 'utf8', timeout: 120_000, maxBuffer: 1024 * 1024, stdio: ['pipe', 'pipe', 'pipe'] });
};

async function execute(run: ConsoleOrmExecutor, operation: Operation, organization?: string, marker?: string): Promise<Result> {
  let out: string;
  try { out = await run(djangoFixtureCommand(script), `${JSON.stringify({ operation, organization, marker })}\n`); }
  catch { throw new Error('Console admission: ORM operation refused (details withheld)'); }
  try {
    const lines = out.split('\n').filter(line => line.startsWith('E2E-CONSOLE '));
    if (lines.length !== 1) throw new Error();
    const result = JSON.parse(lines[0].slice('E2E-CONSOLE '.length));
    if (typeof result.available !== 'boolean' || (result.available && operation !== 'available' &&
        ['admitted', 'paused', 'entryPresent'].some(k => typeof result[k] !== 'boolean'))) throw new Error();
    return result;
  } catch { throw new Error('Console admission: malformed ORM result'); }
}

/** Per-org controls for test-owned, initially unlisted organizations. The product
 * staff seed cohort permits S0 without globally enabling Console. Denies and
 * cleanup still use ops.set_access/remove_access (epoch, audit and notification).
 * Audit/epoch history is intentionally not erased on dispose. */
export class ConsoleAdmission {
  readonly receipts: AdmissionReceipt[] = [];
  private closed = false;
  private readonly marker = `e2e-console-fixture-${randomUUID()}`;
  private constructor(private readonly organization: string, private readonly run: ConsoleOrmExecutor) {}

  static async available(run: ConsoleOrmExecutor = standaloneExecutor): Promise<boolean> {
    return (await execute(run, 'available')).available;
  }

  static async open(organization: string, run: ConsoleOrmExecutor = standaloneExecutor): Promise<ConsoleAdmission> {
    if (!/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(organization)) {
      throw new Error('Console admission: invalid organization identity');
    }
    const control = new ConsoleAdmission(organization, run);
    await control.apply('open');
    return control;
  }

  private async apply(operation: Operation): Promise<AdmissionReceipt> {
    if (this.closed) throw new Error('Console admission: disposed');
    const result = await execute(this.run, operation, this.organization, this.marker);
    const receipt = { operation, available: result.available, admitted: result.admitted ?? null,
      paused: result.paused ?? null, entryPresent: result.entryPresent ?? null };
    this.receipts.push(receipt);
    if (!result.available) throw new Error('HARNESS-GAP HR-CJ-01: omega_rollout is absent from the running product');
    return receipt;
  }

  admit(): Promise<AdmissionReceipt> { return this.apply('admit'); }
  deny(): Promise<AdmissionReceipt> { return this.apply('deny'); }
  read(): Promise<AdmissionReceipt> { return this.apply('read'); }
  async dispose(): Promise<void> {
    if (this.closed) return;
    await this.apply('dispose');
    this.closed = true;
  }
}
