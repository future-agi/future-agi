// HR-JRN-05. Status-only public ingress evidence. A frontend HTML 200 is a
// real 200, never translated into absence. No response body or auth is emitted.
import type { APIRequestContext } from '@playwright/test';
import { readFileSync } from 'node:fs';
import type { ScopeActor } from './scope-actors';
import { digestBytes, type LM708 } from './lm708';

export function ingressURL(origin: string, path: string): string {
  const base = new URL(origin);
  if (!['localhost', '127.0.0.1', '[::1]'].includes(base.hostname) ||
    !['http:', 'https:'].includes(base.protocol) || base.username || base.password ||
    base.pathname !== '/' || base.search || base.hash)
    throw new Error('public ingress reader requires a loopback origin');
  if (!path.startsWith('/') || path.startsWith('//') || path.includes('\\') || /[\r\n]/.test(path))
    throw new Error('public ingress reader requires an origin-relative path');
  const url = new URL(path, base);
  if (url.origin !== base.origin || url.hash) throw new Error('public ingress path changes origin or has a fragment');
  return url.href;
}

export async function publicIngressStatus(request: APIRequestContext, origin: string, path: string, actor?: ScopeActor) {
  const url = ingressURL(origin, path);
  const response = await request.get(url, { maxRedirects: 0, failOnStatusCode: false,
    headers: actor ? { Authorization: `Bearer ${actor.tokens.access}`,
      'X-Organization-Id': actor.organizationId, 'X-Workspace-Id': actor.workspaceId } : {} });
  try {
    const body = await response.body();
    return { status: response.status(), mediaType: (response.headers()['content-type'] ?? '').split(';')[0],
      bodyDigest: digestBytes(body), bytes: body.length, authenticated: Boolean(actor) };
  } finally { await response.dispose(); }
}

const contracts = { edge: 'routeManifestEdge', ee: 'routeManifestEE', console: 'routeManifestConsole' } as const;
export type RouteCopies = Record<keyof typeof contracts, string>;

/** Paths are explicitly supplied deployed-copy exports. Never follow candidate
 * evidence paths or substitute one local source file for all deployed copies.
 * Exact bytes must match each other AND each independently pinned LM-708 row. */
export function compareRouteManifests(paths: RouteCopies, manifest: LM708) {
  if (new Set(Object.values(paths)).size !== 3) throw new Error('three independent manifest-copy paths are required');
  const digests = {} as RouteCopies;
  for (const name of Object.keys(contracts) as (keyof RouteCopies)[]) {
    const bytes = readFileSync(paths[name]);
    const json = JSON.parse(bytes.toString());
    if (!json || typeof json !== 'object' || Array.isArray(json)) throw new Error('invalid route manifest object');
    digests[name] = digestBytes(bytes);
    const row = manifest.contracts?.[contracts[name]] as { value?: unknown; status?: string } | string | undefined;
    const expected = typeof row === 'string' ? row : row?.status === 'PENDING' ? undefined : row?.value;
    if (typeof expected !== 'string' || !/^sha256:[a-f0-9]{64}$/.test(expected))
      throw new Error(`LM-708 ${name} route manifest digest is PENDING or missing`);
    if (expected !== digests[name]) throw new Error(`${name} route manifest differs from LM-708`);
  }
  if (new Set(Object.values(digests)).size !== 1) throw new Error('edge, EE and Console route manifest copies differ');
  // This is a byte-parity witness, not release certification of the candidate.
  return { matched: true as const, digests, lm708Digest: manifest.digest };
}
