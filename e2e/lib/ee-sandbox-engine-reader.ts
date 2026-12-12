import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';

// J03.L7 (HR-JRN-08/13): the engine-bound intact-state reader. Read-only, host-side, on the
// selfhost rig: it finds A's sandbox container by EE's labels and reads it with
// `docker ps`, `docker container inspect` and `docker cp <container>:<path> -` only.
// Never exec, compose, run, rm or any write; the argv it may send is checked before it runs.
// Evidence is hashes and booleans: container ids, images and tenant labels are compared,
// not published, and the marker's bytes are only hashed.
//
// The marker's directory comes from the engine: the one mount in `container inspect` .Mounts
// whose Destination is the sandbox workspace (/workspace, frontend sections/omega/sandboxes
// lib/runOptions.js WORKSPACE_ROOT). A served engine that cannot be read this way (no or two
// matching containers, labels that do not re-check, no or two workspace mounts) is BLOCKED.
// Assumption to confirm on the rig: EE's sandbox containers carry the labels below.

export const LABEL_SANDBOX = 'omega.workspace-sandbox';
export const LABEL_ID = 'omega.workspace-sandbox.id';
export const LABEL_TENANT = 'omega.workspace-sandbox.tenant';
// The warm pool's neutral label. A container the pool started keeps it (Docker labels are immutable) and has
// no id or tenant label until it is claimed; a claim renames it to EE's customer name (runtime/run-args.ts):
// omega-wsbx-<tenant digest, first 8 hex>-<sandbox id without non-alphanumerics, last 16>-<12 hex>.
export const LABEL_POOL = 'omega.workspace-sandbox.pool';

export const WORKSPACE_DESTINATION = '/workspace';

export class EngineReadError extends Error {
  constructor(message: string) { super(`sandbox engine read: ${message}`); this.name = 'EngineReadError'; }
}

// L7_TENANT_DIGEST_MISMATCH: no container is claimed under A's tenant prefix but exactly one is claimed for the
// sandbox under some other prefix. A diagnostic only: that container is never inspected or read.
export type BlockedReason = 'NO_CONTAINER' | 'AMBIGUOUS_CONTAINER' | 'LABEL_MISMATCH' | 'NO_WORKSPACE_MOUNT'
  | 'AMBIGUOUS_WORKSPACE_MOUNT' | 'L7_TENANT_DIGEST_MISMATCH';
/** The engine is served but A's sandbox cannot be read from it. The message is value-free. */
export class EngineBlocked extends EngineReadError {
  constructor(readonly reason: BlockedReason) {
    super(reason);
    this.name = 'EngineBlocked';
    this.message = `BLOCKED: ${reason}`;
  }
}

/** Runs one docker command and returns its stdout. */
export type DockerRun = (args: string[]) => Buffer | string;

export interface EngineSnapshot {
  containerId: string; image: string; running: boolean; startedAt: string;
  tenantDigest: string; markerSha256: string;
  /** Found by its claim name (a warm-pool container), not by the id label; hashes and booleans only. */
  claimed: boolean; nameSha256: string;
}

const digest = (value: Buffer | string) => `sha256:${createHash('sha256').update(value).digest('hex')}`;
// EE sandbox ids (sbx_ and 24 characters in the frontend fixtures), at most this strict set.
export const SANDBOX_ID = /^[A-Za-z0-9_-]{1,128}$/;
const MARKER_NAME = /^[A-Za-z0-9_.-]{1,200}$/;
const MARKER_PATH = /^\/[A-Za-z0-9_.\-/]{1,300}$/;
const CONTAINER_ID = /^[0-9a-f]{64}$/;

/** The one file of a `docker cp <container>:<file> -` ustar stream. */
export function extractTarFile(archive: Buffer): Buffer {
  if (archive.length < 512 || archive.subarray(0, 512).every(byte => byte === 0)) throw new EngineReadError('empty archive');
  const size = parseInt(archive.subarray(124, 136).toString('utf8').replace(/\0.*$/, '').trim() || '0', 8);
  if (!Number.isFinite(size) || size < 0 || 512 + size > archive.length) throw new EngineReadError('malformed archive');
  return Buffer.from(archive.subarray(512, 512 + size));
}

const psArgs = (sandboxId: string) => ['ps', '--all', '--quiet', '--no-trunc', '--filter', `label=${LABEL_SANDBOX}=1`,
  '--filter', `label=${LABEL_ID}=${sandboxId}`];
const ID_FILTER = `label=${LABEL_ID}=`;
// A's tenant digest, as hex (at most this long); the claim name carries its first 8 characters.
const TENANT_DIGEST = /^[0-9a-f]{8,128}$/;
const TENANT_PREFIX = /^[0-9a-f]{8}$/;
const CLAIM_ID = /^[A-Za-z0-9]{1,16}$/;
const claimId = (sandboxId: string) => sandboxId.replace(/[^a-zA-Z0-9]/g, '').slice(-16);
const claimNameFilter = (prefix: string, id: string) => `name=^/?omega-wsbx-${prefix}-${id}-[0-9a-f]{12}$`;
const claimedPsArgs = (prefix: string, id: string) => ['ps', '--all', '--quiet', '--no-trunc', '--filter', `label=${LABEL_SANDBOX}=1`,
  '--filter', `label=${LABEL_POOL}=1`, '--filter', claimNameFilter(prefix, id)];
const CLAIM_FILTER = /^name=\^\/\?omega-wsbx-([0-9a-f]{8})-([A-Za-z0-9]{1,16})-\[0-9a-f\]\{12\}\$$/;
// The diagnostic: the claim-name ps with the tenant prefix left as the literal pattern [0-9a-f]{8}.
const ANY_PREFIX = '[0-9a-f]{8}';
const ANY_PREFIX_FILTER = /^name=\^\/\?omega-wsbx-\[0-9a-f\]\{8\}-([A-Za-z0-9]{1,16})-\[0-9a-f\]\{12\}\$$/;
const sameArgs = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every((arg, i) => arg === b[i]);

/** The only docker argv the reader may send: the exact ps for one well-formed sandbox id, the one exact ps for
 *  a claimed container's name (tenant prefix and sandbox id suffix, nothing else in the filter), the same ps with
 *  the prefix as the literal [0-9a-f]{8} (the mismatch diagnostic),
 *  `container inspect <64-hex>` and `cp <64-hex>:<abs path> -`. */
export function allowedDockerArgs(args: readonly string[]): boolean {
  if (args[0] === 'ps') {
    const last = args[args.length - 1] ?? '';
    const claim = CLAIM_FILTER.exec(last);
    if (claim) return TENANT_PREFIX.test(claim[1]) && CLAIM_ID.test(claim[2]) && sameArgs(args, claimedPsArgs(claim[1], claim[2]));
    const any = ANY_PREFIX_FILTER.exec(last);
    if (any) return CLAIM_ID.test(any[1]) && sameArgs(args, claimedPsArgs(ANY_PREFIX, any[1]));
    const id = last.startsWith(ID_FILTER) ? last.slice(ID_FILTER.length) : '';
    return SANDBOX_ID.test(id) && sameArgs(args, psArgs(id));
  }
  if (args[0] === 'container') return args.length === 3 && args[1] === 'inspect' && CONTAINER_ID.test(args[2]);
  if (args[0] === 'cp' && args.length === 3 && args[2] === '-') {
    const at = args[1].indexOf(':');
    const path = args[1].slice(at + 1);
    return at === 64 && CONTAINER_ID.test(args[1].slice(0, at)) && MARKER_PATH.test(path) && !path.split('/').includes('..');
  }
  return false;
}

export class EeSandboxEngineReader {
  constructor(private readonly docker: DockerRun) {}

  private run(args: string[]): Buffer {
    if (!allowedDockerArgs(args)) throw new EngineReadError('refused a docker command outside ps, container inspect and cp');
    try {
      return Buffer.from(this.docker(args));
    } catch {
      // execFileSync's message carries the argv and docker's stderr (ids, paths): report the verb only.
      throw new EngineReadError(`docker ${args[0] === 'container' ? 'container inspect' : args[0]} failed`);
    }
  }

  private ids(args: string[]): string[] {
    return this.run(args).toString('utf8').split('\n').map(line => line.trim()).filter(Boolean);
  }

  /** Reads A's sandbox container and the marker `markerName` A wrote at the root of its workspace.
   *  `tenantDigest` (A's tenant digest, hex) lets it find a CLAIMED warm-pool container by EE's claim name when
   *  no container carries the id label; without it only the id label finds the container. */
  read(sandboxId: string, markerName: string, tenantDigest?: string): EngineSnapshot {
    if (!SANDBOX_ID.test(sandboxId)) throw new EngineReadError('bad sandbox id');
    if (!MARKER_NAME.test(markerName) || markerName === '.' || markerName === '..') throw new EngineReadError('bad marker name');
    if (tenantDigest !== undefined && !TENANT_DIGEST.test(tenantDigest)) throw new EngineReadError('bad tenant digest');
    let ids = this.ids(psArgs(sandboxId));
    let claim: { prefix: string; name: RegExp } | undefined;
    if (ids.length === 0 && tenantDigest !== undefined) {
      const prefix = tenantDigest.slice(0, 8);
      const id = claimId(sandboxId);
      if (TENANT_PREFIX.test(prefix) && CLAIM_ID.test(id)) {
        claim = { prefix, name: new RegExp(`^omega-wsbx-${prefix}-${id}-[0-9a-f]{12}$`) };
        ids = this.ids(claimedPsArgs(prefix, id));
        // None under A's prefix: one claimed for this sandbox under another prefix is a distinct BLOCKED. Counted
        // only; the container is never inspected, read or compared.
        if (ids.length === 0 && this.ids(claimedPsArgs(ANY_PREFIX, id)).length === 1) throw new EngineBlocked('L7_TENANT_DIGEST_MISMATCH');
      }
    }
    if (ids.length === 0) throw new EngineBlocked('NO_CONTAINER');
    if (ids.length > 1) throw new EngineBlocked('AMBIGUOUS_CONTAINER');
    const containerId = ids[0];
    const [info] = JSON.parse(this.run(['container', 'inspect', containerId]).toString('utf8')) as Array<{
      Id?: string; Name?: string; Image?: string; State?: { Running?: boolean; StartedAt?: string };
      Config?: { Labels?: Record<string, string> }; Mounts?: Array<{ Destination?: unknown }> }>;
    const labels = info?.Config?.Labels ?? {};
    const name = typeof info?.Name === 'string' ? info.Name.replace(/^\//, '') : '';
    if (claim) {
      // Claimed: the pool's neutral labels, no id or tenant label, and the claim name. The name's tenant prefix
      // is a consistency check; authority stays A's own record of the sandbox.
      const neutral = labels[LABEL_SANDBOX] === '1' && labels[LABEL_POOL] === '1' && !(LABEL_ID in labels) && !(LABEL_TENANT in labels);
      if (!info || !neutral || !claim.name.test(name)) throw new EngineBlocked('LABEL_MISMATCH');
    } else if (!info || labels[LABEL_SANDBOX] !== '1' || labels[LABEL_ID] !== sandboxId) throw new EngineBlocked('LABEL_MISMATCH');
    const workspace = (Array.isArray(info.Mounts) ? info.Mounts : []).filter(mount => mount?.Destination === WORKSPACE_DESTINATION);
    if (workspace.length === 0) throw new EngineBlocked('NO_WORKSPACE_MOUNT');
    if (workspace.length > 1) throw new EngineBlocked('AMBIGUOUS_WORKSPACE_MOUNT');
    const marker = extractTarFile(this.run(['cp', `${containerId}:${workspace[0].Destination as string}/${markerName}`, '-']));
    return {
      containerId: info.Id ?? containerId, image: info.Image ?? '', running: info.State?.Running === true,
      startedAt: info.State?.StartedAt ?? '', tenantDigest: digest(labels[LABEL_TENANT] ?? ''), markerSha256: digest(marker),
      claimed: claim !== undefined, nameSha256: claim ? digest(name) : '',
    };
  }
}

/** "Intact": same container Id, Image and StartedAt, still running, same tenant label, marker hash equal. A claimed
 *  container has no tenant label: its Name (hashed) is compared instead, and it must stay claimed. */
export function compareIntact(baseline: EngineSnapshot, now: EngineSnapshot): { intact: boolean; differences: string[] } {
  const differences: string[] = [];
  if (baseline.containerId !== now.containerId) differences.push('containerId');
  if (baseline.image !== now.image) differences.push('image');
  if (baseline.startedAt !== now.startedAt) differences.push('startedAt');
  if (!now.running) differences.push('running');
  if (baseline.claimed !== now.claimed) differences.push('claimed');
  if (baseline.claimed && now.claimed) {
    if (baseline.nameSha256 !== now.nameSha256) differences.push('name');
  } else if (baseline.tenantDigest !== now.tenantDigest) differences.push('tenant');
  if (baseline.markerSha256 !== now.markerSha256) differences.push('marker');
  return { intact: differences.length === 0, differences };
}

/** The host's docker through the daemon in DOCKER_HOST (never a context), as the other harness readers do. */
export const hostDocker: DockerRun = args => {
  const env = { ...process.env };
  delete env.DOCKER_CONTEXT;
  return execFileSync('docker', args, { env, timeout: 60_000, maxBuffer: 16 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'] });
};
