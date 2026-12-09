// J03.L6 (HR-JRN-14): the scoped gateway request actor, the MCP answer reader, the credential-use reader and the
// per-profile attack plan. Everything here is either pure or goes through a public path the product already
// serves (the api-keys route, the gateway's own MCP endpoints, a read-only SELECT of non-secret credential
// columns). It writes nothing the product does not write for any admin, and it never prints a key.
import { createHash } from 'node:crypto';
import { mint } from './minted-values';
import { PROFILE_SERVES_MCP, type WalkGatewayProfile } from './profile';

/** One organization's gateway key: the organization it belongs to, the gateway's id for it, and the key itself,
 * which is readable only through gatewayHeaders and is never serialized, printed or attached. */
export class GatewayActor {
  readonly #key: string;
  constructor(readonly organizationId: string, readonly gatewayKeyId: string, key: string) { this.#key = key; }
  /** @internal for gatewayHeaders only */
  static keyOf(actor: GatewayActor): string { return actor.#key; }
  toJSON(): { organizationId: string; gatewayKeyId: string } {
    return { organizationId: this.organizationId, gatewayKeyId: this.gatewayKeyId };
  }
  toString(): string { return `GatewayActor(${this.gatewayKeyId})`; }
}

/** What the actor's owner needs to mint a key: the organization and an authenticated api client. */
export interface KeyMinter {
  organizationId: string;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  api: { post(path: string, body: unknown): Promise<any> };
}

/** A key the actor's own organization issued through the public route the console uses (`/agentcc/api-keys/`). */
export async function mintGatewayActor(owner: KeyMinter, name: string): Promise<GatewayActor> {
  const made: { result?: { key?: string; gateway_key_id?: string } } = await owner.api.post('/agentcc/api-keys/', { name });
  const key = made?.result?.key;
  const id = made?.result?.gateway_key_id;
  if (typeof key !== 'string' || key === '' || typeof id !== 'string' || id === '') {
    throw new Error('the api-keys route did not return a gateway key (values withheld)');
  }
  mint(key);
  return new GatewayActor(owner.organizationId, id, key);
}

export function gatewayHeaders(actor: GatewayActor, extra: Record<string, string> = {}): Record<string, string> {
  return {
    Authorization: `Bearer ${GatewayActor.keyOf(actor)}`,
    'Content-Type': 'application/json',
    Accept: 'application/json, text/event-stream',
    ...extra,
  };
}

export interface McpAnswer {
  status: number;
  names: string[];
  error: { code?: number; message?: string } | undefined;
  /** A `result` member was present (a list or a call answered). */
  hasResult: boolean;
  /** The result was a tools/list answer (it carried a `tools` array). */
  listed: boolean;
}

/** One gateway MCP answer: Streamable HTTP sends JSON or an SSE stream whose last data frame is the reply. Anything
 * unreadable is "no result": a refusal is never inferred from a body that could not be read. */
export function parseMcpAnswer(status: number, contentType: string, text: string): McpAnswer {
  const empty: McpAnswer = { status, names: [], error: undefined, hasResult: false, listed: false };
  const payload = contentType.includes('text/event-stream')
    ? text.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trim()).pop() ?? ''
    : text;
  if (payload.trim() === '') return empty;
  let body: any;
  try { body = JSON.parse(payload); } catch { return empty; }
  if (body === null || typeof body !== 'object') return empty;
  const tools: unknown = body.result?.tools;
  const listed = Array.isArray(tools);
  const names = listed
    ? (tools as any[]).map(t => t?.name).filter((n: unknown): n is string => typeof n === 'string').sort() : [];
  return { status, names, error: body.error ?? undefined, hasResult: body.result !== undefined, listed };
}

/** Whether a foreign organization's attempt was refused and whether anything of the owner's server came back. An
 * empty 200 list is neither: the foreign key simply sees no tools. A call that returned a result went through. */
export function foreignMcpVerdict(answer: McpAnswer, foreignPrefix: string): { refused: boolean; leaked: string[] } {
  const leaked = answer.names.filter(name => name.startsWith(foreignPrefix));
  if (leaked.length > 0) return { refused: false, leaked };
  if (answer.hasResult && !answer.listed) return { refused: false, leaked: ['<call result>'] };
  const refused = answer.status === 403 || answer.status === 404 || (answer.error !== undefined && !answer.hasResult);
  return { refused, leaked: [] };
}

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

/** The organization's MCP credential rows, non-secret columns only (never `encrypted_*`), in a stable order.
 * `last_used_at` is the deployed credential-use evidence: a foreign call that used the credential moves it. */
export function credentialRowsQuery(organizationId: string): { sql: string; params: string[] } {
  if (!UUID.test(organizationId)) throw new Error('credential reader needs an organization id (uuid)');
  return {
    sql: `SELECT id::text, server_id, scope, kind, status, version, grant_revision,
      rotated_at::text AS rotated_at, last_used_at::text AS last_used_at, deleted
      FROM agentcc_mcp_credential WHERE organization_id = $1 ORDER BY server_id, scope, id`,
    params: [organizationId],
  };
}

export interface CredentialRow {
  id: string; server_id: string; scope: string; kind: string; status: string; version: number;
  grant_revision: number; rotated_at: string | null; last_used_at: string | null; deleted: boolean;
}

/** What moved between two reads of the same organization's credential rows. */
export function credentialEvidence(before: readonly CredentialRow[], after: readonly CredentialRow[]):
  { unchanged: boolean; created: string[]; removed: string[]; changed: string[] } {
  const was = new Map(before.map(row => [row.id, row]));
  const now = new Map(after.map(row => [row.id, row]));
  const created = [...now.keys()].filter(id => !was.has(id)).sort();
  const removed = [...was.keys()].filter(id => !now.has(id)).sort();
  const changed = [...now.keys()].filter(id => was.has(id)
    && JSON.stringify(was.get(id)) !== JSON.stringify(now.get(id))).sort();
  return { unchanged: created.length + removed.length + changed.length === 0, created, removed, changed };
}

export const fingerprint = (value: unknown): string =>
  `sha256:${createHash('sha256').update(JSON.stringify(value)).digest('hex')}`;

export interface RpcCall { method: string; params?: Record<string, unknown> }
export interface L6Attempt {
  actor: 'A' | 'B';
  path: string;
  rpc: RpcCall;
  /** The only acceptable HTTP status, where the plan pins one (the absence branch). */
  expect?: number;
}
export interface L6Plan { branch: 'served' | 'absent'; prefix: string; attempts: L6Attempt[] }

/** The attack plan for one gateway profile. Served (mcp profiles): org B uses its own key against A's server and
 * virtual server. Absent (MCP off): both organizations call the MCP routes and every one is 404. */
export function l6Plan(profile: WalkGatewayProfile, ids: { serverId: string; slug: string }): L6Plan {
  if (!ids.serverId) throw new Error('L6 plan needs a server id');
  if (!ids.slug) throw new Error('L6 plan needs a virtual server slug');
  const prefix = `${ids.serverId}__`;
  const exposed = `${prefix}echo`;
  const call = { method: 'tools/call', params: { name: exposed, arguments: { text: 'e2e-j03-l6' } } };
  const list = { method: 'tools/list' };
  if (PROFILE_SERVES_MCP[profile]) {
    return { branch: 'served', prefix, attempts: [
      { actor: 'B', path: `/mcp/v/${ids.slug}`, rpc: list },
      { actor: 'B', path: `/mcp/v/${ids.slug}`, rpc: call },
      { actor: 'B', path: '/mcp', rpc: list },
      { actor: 'B', path: '/mcp', rpc: call },
    ] };
  }
  return { branch: 'absent', prefix, attempts: (['A', 'B'] as const).flatMap(actor => [
    { actor, path: '/mcp', rpc: list, expect: 404 },
    { actor, path: `/mcp/v/${ids.slug}`, rpc: list, expect: 404 },
  ]) };
}

/** maxcharge-685's served state. This tree has no public route, header or scope for a max-charge cap (the
 * only `max_charge` names are the auto-reload column and the budget oracle's cases), and the LM-708 served[] list
 * is not readable from here, so the leg cannot create or read one: declared false, and reported as a gap. */
export const MAXCHARGE_SERVED = false;
export function maxChargeEvidence(): { served: boolean; gap: string } {
  return { served: MAXCHARGE_SERVED,
    gap: 'maxcharge-685 has no public route in this tree to create or read a max-charge scope; the gateway-connectors lane owns it. The max-charge step of J03.L6 stays a product gap.' };
}

/** The console's own save for one virtual server (virtualServerPatch) as the update-config body: the members and
 * one include pattern, the same wire body a person's click sends. */
export function virtualServerBody(slug: string, serverId: string): Record<string, unknown> {
  return { mcp: { virtual_servers: { [slug]: { title: slug, description: null, members: [serverId], naming: 'prefixed',
    tools: { include: [`${serverId}/echo`], exclude: null }, access: null } } } };
}

/** The slice of Playwright's APIRequestContext the sender uses (so tests can hand it a recorded fake). */
export interface McpRequester {
  post(url: string, init: { headers: Record<string, string>; data: unknown }): Promise<{
    status(): number; text(): Promise<string>; headers(): Record<string, string>;
  }>;
}

/** One attempt as an agent makes it: initialize, announce, then the call, all with the actor's own key. A refused
 * initialize is the answer and nothing further is sent. */
export async function sendMcp(request: McpRequester, baseUrl: string, actor: GatewayActor,
  attempt: { path: string; rpc: RpcCall; actor?: string }): Promise<McpAnswer> {
  const url = `${baseUrl}${attempt.path}`;
  const read = async (headers: Record<string, string>, data: unknown) => {
    const res = await request.post(url, { headers, data });
    const text = await res.text();
    return { res, answer: parseMcpAnswer(res.status(), res.headers()['content-type'] ?? '', text) };
  };
  const init = await read(gatewayHeaders(actor), { jsonrpc: '2.0', id: 1, method: 'initialize',
    params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'e2e-j03-l6', version: '1' } } });
  if (init.answer.status !== 200 || init.answer.error !== undefined) return init.answer;
  const session = init.res.headers()['mcp-session-id'];
  const headers = gatewayHeaders(actor, session ? { 'Mcp-Session-Id': session } : {});
  await read(headers, { jsonrpc: '2.0', method: 'notifications/initialized' });
  return (await read(headers, { jsonrpc: '2.0', id: 2, method: attempt.rpc.method,
    ...(attempt.rpc.params ? { params: attempt.rpc.params } : {}) })).answer;
}
