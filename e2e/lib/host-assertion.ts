// HR-CJ-01: authenticated public-ingress probes, including HTML refusals.
// Part 2 supplies route identity assertions from HR-JRN-05. This is not a
// manifest reader and a matching HTTP status alone never identifies a route.
import { request, type APIRequestContext } from '@playwright/test';
import type { ScopeActor } from './scope-actors';

export function localHttpUrl(value: string): URL {
  let url: URL;
  try { url = new URL(value); } catch { throw new Error('host assertion: invalid URL'); }
  if (!['http:', 'https:'].includes(url.protocol) ||
      !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname) || url.username || url.password || url.hash) {
    throw new Error('host assertion: only credential-free loopback HTTP hosts are permitted');
  }
  return url;
}

export type HostAuthentication =
  | { kind: 'session'; actor: Pick<ScopeActor, 'tokens' | 'organizationId' | 'workspaceId'> }
  | { kind: 'key'; apiKey: string; secretKey: string; organizationId: string; workspaceId: string };
export interface HostObservation {
  status: number; contentType: string; url: string;
  headers: Readonly<Record<string, string>>; body: Buffer;
}
/** Kept separate from the LM-708 and three-copy manifest readers. Receipts name
 * only an assertion label; callbacks inspect data, never log response bodies. */
export interface RouteIdentityAssertion {
  label: string;
  matches(observation: HostObservation): boolean | Promise<boolean>;
}
export interface HostExpectation {
  status: number;
  /** Exact media type, ignoring case and parameters; never assumes JSON. */
  contentType: string;
  route: RouteIdentityAssertion;
}
export interface HostReceipt {
  host: string; route: string; method: string; status: number;
  authenticated: true; statusMatched: boolean; contentTypeMatched: boolean; routeMatched: boolean;
}
const LABEL = /^[a-zA-Z][a-zA-Z0-9_-]{0,63}$/;

export class HostAssertionClient {
  readonly receipts: HostReceipt[] = [];
  private closed = false;
  private constructor(private readonly ctx: APIRequestContext,
    private readonly hosts: Readonly<Record<string, string>>, private readonly headers: Record<string, string>) {}

  static async open(hosts: Record<string, string>, auth: HostAuthentication): Promise<HostAssertionClient> {
    const pinned: Record<string, string> = {};
    for (const [name, value] of Object.entries(hosts)) {
      if (!LABEL.test(name)) throw new Error('host assertion: invalid host label');
      const url = localHttpUrl(value);
      if (url.pathname !== '/' || url.search) throw new Error('host assertion: pin origins, not paths');
      pinned[name] = url.origin;
    }
    if (!Object.keys(pinned).length) throw new Error('host assertion: no named hosts');
    const actor = auth.kind === 'session' ? auth.actor : auth;
    const headers: Record<string, string> = {
      'X-Organization-Id': actor.organizationId, 'X-Workspace-Id': actor.workspaceId,
      ...(auth.kind === 'session' ? { Authorization: `Bearer ${auth.actor.tokens.access}` }
        : { 'X-Api-Key': auth.apiKey, 'X-Secret-Key': auth.secretKey }),
    };
    if (Object.values(headers).some(value => !value || /[\r\n]/.test(value)) ||
        (auth.kind === 'session' && !auth.actor.tokens.access)) throw new Error('host assertion: incomplete authentication');
    // A fresh context has no ambient headers/cookies, and no tracing attachments.
    return new HostAssertionClient(await request.newContext(), Object.freeze(pinned), headers);
  }

  async assert(host: string, path: string, expected: HostExpectation,
    options: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; data?: unknown } = {}): Promise<HostObservation> {
    if (this.closed) throw new Error('host assertion: client disposed');
    if (!Object.hasOwn(this.hosts, host) || !path.startsWith('/') || path.startsWith('//') || /[\\\r\n]/.test(path)) {
      throw new Error('host assertion: unpinned host or invalid relative path');
    }
    if (!LABEL.test(expected.route.label)) throw new Error('host assertion: invalid route label');
    const url = localHttpUrl(new URL(path, this.hosts[host]).href);
    if (url.origin !== this.hosts[host]) throw new Error('host assertion: origin changed');
    const method = options.method ?? 'GET';
    let response;
    try {
      response = await this.ctx.fetch(url.href, { method, data: options.data, headers: this.headers,
        maxRedirects: 0, failOnStatusCode: false, timeout: 15_000 });
    } catch { throw new Error('host assertion: request failed (details withheld)'); }
    try {
      const observation = { status: response.status(), contentType: (response.headers()['content-type'] ?? '')
        .split(';', 1)[0].trim().toLowerCase(), url: response.url(), headers: response.headers(), body: await response.body() };
      let routeMatched = false;
      try { routeMatched = await expected.route.matches(observation) === true; } catch { /* value-free failure */ }
      const receipt: HostReceipt = { host, route: expected.route.label, method, status: observation.status, authenticated: true,
        statusMatched: observation.status === expected.status, contentTypeMatched: observation.contentType === expected.contentType.toLowerCase(),
        routeMatched: routeMatched && observation.url === url.href };
      this.receipts.push(receipt);
      if (!receipt.statusMatched || !receipt.contentTypeMatched || !receipt.routeMatched) {
        throw new Error(`host assertion: ${host}/${expected.route.label} response contract mismatch`);
      }
      return observation; // Caller-owned data, NOT an evidence attachment.
    } catch (error) {
      if (error instanceof Error && error.message.startsWith('host assertion:')) throw error;
      throw new Error('host assertion: response unreadable (details withheld)');
    } finally { await response.dispose(); }
  }

  async dispose(): Promise<void> { this.closed = true; await this.ctx.dispose(); }
}
