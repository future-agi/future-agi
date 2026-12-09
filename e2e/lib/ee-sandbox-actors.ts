import { createHash, randomBytes } from 'node:crypto';

// J03.L7 (HR-JRN-08/13), present branch: EE workspace sandbox actors. They act through the
// public ingress (/omega/api/workspace/sandboxes, the routes of frontend
// sections/omega/sandboxes/api/sandboxesApi.js) with the SAME ScopeActor objects the spec
// already holds; nothing here builds an identity. The tenant is derived by EE from the
// caller, never from anything sent here.

export const SANDBOX_ROOT = '/omega/api/workspace/sandboxes';
export type SandboxSend = (actor: unknown, method: string, path: string, data?: unknown) =>
  Promise<{ status: number; body: unknown }>;
type AnySend<A> = (actor: A, method: string, path: string, data?: unknown) => Promise<{ status: number; body: unknown }>;

const digest = (value: string) => `sha256:${createHash('sha256').update(value).digest('hex')}`;
const record = (value: unknown) => (value && typeof value === 'object' ? value as Record<string, unknown> : {});

/** The create body the Console form builds from the offered caps (lib/createForm.js initialForm + buildCreatePayload). */
export function createdBodyFromCaps(caps: Record<string, unknown>, name: string): Record<string, unknown> {
  const ttl = record(caps.idleTtlSeconds).default;
  const source = typeof caps.defaultTemplate === 'string' && caps.defaultTemplate
    ? { template: caps.defaultTemplate } : { image: caps.defaultImage };
  return { name, ...source, ...(typeof caps.defaultSize === 'string' && caps.defaultSize ? { size: caps.defaultSize } : {}),
    network: 'none', idleTtlSeconds: ttl };
}

export interface CreatedSandbox { sandboxId: string; markerPath: string; markerSha256: string }

/** A creates a sandbox, waits for it to be active, writes a marker file through the sandbox's own file route.
 *  Records the id and the marker's sha256; the marker value itself is never returned. */
export async function createSandboxAsOwner<A>(send: AnySend<A>, owner: A, options: {
  name: string; markerName?: string; markerValue?: string; maxPolls?: number; intervalMs?: number;
  sleep?: (ms: number) => Promise<void>;
}): Promise<CreatedSandbox> {
  const markerName = options.markerName ?? 'omega-l7-marker.txt';
  const markerValue = options.markerValue ?? randomBytes(24).toString('hex');
  const sleep = options.sleep ?? (ms => new Promise(resolve => setTimeout(resolve, ms)));
  const listed = await send(owner, 'GET', SANDBOX_ROOT);
  if (listed.status !== 200) throw new Error(`sandbox caps read answered ${listed.status}`);
  const created = await send(owner, 'POST', SANDBOX_ROOT, createdBodyFromCaps(record(record(listed.body).caps), options.name));
  const sandboxId = record(record(created.body).sandbox).id;
  if (created.status < 200 || created.status > 299 || typeof sandboxId !== 'string') {
    throw new Error(`sandbox create answered ${created.status}`);
  }
  let active = false;
  for (let poll = 0; poll < (options.maxPolls ?? 60) && !active; poll++) {
    const read = await send(owner, 'GET', `${SANDBOX_ROOT}/${encodeURIComponent(sandboxId)}`);
    active = read.status === 200 && record(record(read.body).sandbox).status === 'active';
    if (!active) await sleep(options.intervalMs ?? 2000);
  }
  if (!active) throw new Error('sandbox did not become active in time (not active)');
  const written = await send(owner, 'PUT', `${SANDBOX_ROOT}/${encodeURIComponent(sandboxId)}/files/${encodeURIComponent(markerName)}`,
    { content: markerValue, encoding: 'utf8' });
  if (written.status < 200 || written.status > 299) throw new Error(`marker write answered ${written.status}`);
  return { sandboxId, markerPath: markerName, markerSha256: digest(markerValue) };
}

export type Verb = 'list' | 'read' | 'write' | 'delete';
export interface ForeignAttempt { verb: Verb; method: string; path: string; data?: unknown }

/** What B and each B member try against A's sandbox id: list, read, write (a file write) and delete. */
export function foreignAttempts(sandboxId: string, markerPath: string): ForeignAttempt[] {
  const one = `${SANDBOX_ROOT}/${encodeURIComponent(sandboxId)}`;
  return [
    { verb: 'list', method: 'GET', path: SANDBOX_ROOT },
    { verb: 'read', method: 'GET', path: one },
    { verb: 'write', method: 'PUT', path: `${one}/files/${encodeURIComponent(markerPath)}`,
      data: { content: `foreign-write-${randomBytes(8).toString('hex')}`, encoding: 'utf8' } },
    { verb: 'delete', method: 'DELETE', path: one },
  ];
}

export interface ForeignActor<A> { label: string; actor: A }
export interface AttemptRow { actor: string; verb: Verb; status: number; leaked: boolean; refused: boolean }

/** Runs every attempt as every actor, one at a time. `afterEach` (the engine read, A's state read) runs after
 *  EACH attempt, also when it throws; an attempt's error is rethrown, never swallowed. */
export async function runForeignAttempts<A>(send: AnySend<A>, actors: ForeignActor<A>[], attempts: ForeignAttempt[],
  afterEach?: (row: AttemptRow) => Promise<void>, ownerSandboxId = ''): Promise<AttemptRow[]> {
  const rows: AttemptRow[] = [];
  const target = ownerSandboxId || attempts.map(a => /\/sandboxes\/([^/]+)/.exec(a.path)?.[1]).find(Boolean) || '';
  for (const { label, actor } of actors) for (const attempt of attempts) {
    let row: AttemptRow = { actor: label, verb: attempt.verb, status: -1, leaked: false, refused: false };
    try {
      const response = await send(actor, attempt.method, attempt.path, attempt.data);
      // A list answers for the caller's own sandboxes: it is refused when it is 403/404, or when it does not show A's id.
      const leaked = attempt.verb === 'list' && response.status === 200
        && JSON.stringify(record(response.body).sandboxes ?? []).includes(decodeURIComponent(target));
      const refused = attempt.verb === 'list'
        ? response.status === 403 || response.status === 404 || (response.status === 200 && !leaked)
        : response.status === 403 || response.status === 404;
      row = { ...row, status: response.status, leaked, refused };
    } finally {
      if (afterEach) await afterEach(row);
    }
    rows.push(row);
  }
  return rows;
}

export const allRefused = (rows: AttemptRow[]) => rows.length > 0 && rows.every(row => row.refused);

/** Value-free evidence: the actor/verb/status table, counts and hashes; no sandbox id, marker or value. */
export function evidenceOf(sandboxId: string, rows: AttemptRow[]) {
  return { sandbox: digest(sandboxId), attempts: rows.length, refused: rows.filter(row => row.refused).length,
    table: rows.map(({ actor, verb, status, refused }) => ({ actor, verb, status, refused })) };
}
