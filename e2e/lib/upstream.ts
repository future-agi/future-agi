// MockUpstream (H2): e2e/stack/mock-llm/server.mjs's scoped routes as an org
// provider's upstream. An org key reaches only the providers its org configured,
// and the product refuses a private base URL (Django url_safety, the gateway's
// netguard) unless AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS, which the stacks keep off;
// so the provider's base URL is the mock on the public-classified e2e-public
// network (llm.e2e-public.test), with the product's SSRF guards at their defaults.
import { createHash } from 'node:crypto';
import { E2E } from './env';
import { PUBLIC_NETWORK, SCOPE_NAME } from './public-network';

// The api_key an org provider on the mock is saved with: a random key that
// keeps every model id the provider lists (lib/provider-key.ts).
export { syntheticProviderKey } from './provider-key';

export interface RecordedRequest {
  at: string; method: string; path: string; headers: Record<string, string>; body: unknown;
}

export interface MockScenario {
  latencyMs?: number; status?: number; failures?: number;
  usage?: 'full' | 'absent' | 'input' | 'output' | 'zero';
  thinking?: boolean; image?: boolean; served?: string; cost?: number; reply?: string;
  /** Opt-in only; existing unscoped and scoped wires are unchanged. A held stream sends its
   *  role frame, then holds until release() (or the client closes it). */
  hold?: boolean;
  /** With hold: that many deterministic content chunks (1-64) are sent BEFORE the hold. */
  contentBeforeHold?: number;
  /** The completion's content is exactly this many bytes (1-1048576), not the echo. */
  outputBytes?: number;
  /** Emits exactly this declared tool, then ends after its matching result. */
  toolCall?: { name: string; arguments: Record<string, unknown> };
}
export interface RequestCheckpoint { scenario: string; instanceId: string; count: number; prefixDigest: string }
export interface StreamReceipt { attempt: number; state: 'held' | 'cancelled' | 'completed'; chunks: number }
const digest = (value: unknown) => createHash('sha256').update(JSON.stringify(value)).digest('hex');

export interface MockReplyRule {
  system_contains?: string; user_contains?: string; body: string;
}

export class MockUpstream {
  constructor(private readonly readUrl: string = E2E.mockLlmUrl) {}

  /** A provider base_url (save it with extra_config.api_path_prefix '/v1'). Without
   *  options the scenario echoes exactly like the unscoped mock (usage 7/7/14). */
  baseUrl(scenario: string, o: MockScenario = {}): string {
    if (!SCOPE_NAME.test(scenario)) throw new Error(`scenario ${JSON.stringify(scenario)} is not [A-Za-z0-9_.-]{1,80}`);
    const directives: string[] = [];
    if (o.latencyMs !== undefined) {
      if (!(Number.isInteger(o.latencyMs) && o.latencyMs >= 0 && o.latencyMs <= 120_000)) throw new Error('latencyMs is 0-120000');
      directives.push(`lat=${o.latencyMs}`);
    }
    if (o.status !== undefined) {
      if (!(Number.isInteger(o.status) && o.status >= 400 && o.status <= 599)) throw new Error('status is 400-599');
      directives.push(`status=${o.status}`);
    }
    if (o.failures !== undefined) {
      if (!Number.isInteger(o.failures) || o.failures < 0 || o.failures > 100) throw new Error('failures is 0-100');
      directives.push(`failures=${o.failures}`);
    }
    if (o.usage !== undefined) {
      if (!['full', 'absent', 'input', 'output', 'zero'].includes(o.usage)) throw new Error('invalid usage mode');
      directives.push(`usage=${o.usage}`);
    }
    if (o.served !== undefined) {
      if (o.served.length > 160 || !/^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*$/.test(o.served)) throw new Error('served must be a model fixture id');
      directives.push(`served=${encodeURIComponent(o.served)}`);
    }
    if (o.cost !== undefined) {
      if (!Number.isFinite(o.cost) || !/^\d{1,6}(?:\.\d{1,9})?$/.test(String(o.cost))) throw new Error('cost must be a bounded nonnegative decimal');
      directives.push(`cost=${o.cost}`);
    }
    if (o.reply !== undefined) {
      if (!SCOPE_NAME.test(o.reply)) throw new Error('reply is [A-Za-z0-9_.-]{1,80}');
      directives.push(`reply=${o.reply}`);
    }
    if (o.outputBytes !== undefined) {
      if (!Number.isInteger(o.outputBytes) || o.outputBytes < 1 || o.outputBytes > 1048576) throw new Error('outputBytes is 1-1048576');
      directives.push(`bytes=${o.outputBytes}`);
    }
    if (o.toolCall !== undefined) {
      const call = o.toolCall;
      if (!call || !/^[A-Za-z_][A-Za-z0-9_-]{0,63}$/.test(call.name) ||
          !call.arguments || Object.getPrototypeOf(call.arguments) !== Object.prototype ||
          o.hold || o.outputBytes !== undefined || o.image) throw new Error('invalid toolCall fixture');
      let args: string;
      try { args = JSON.stringify(call.arguments); } catch { throw new Error('invalid toolCall arguments'); }
      if (Buffer.byteLength(args) > 4096 || !args.startsWith('{')) throw new Error('invalid toolCall arguments');
      directives.push(`tool=${call.name}`, `args=${Buffer.from(args).toString('base64url')}`);
    }
    if (o.contentBeforeHold !== undefined) {
      if (!o.hold || !Number.isInteger(o.contentBeforeHold) || o.contentBeforeHold < 1 || o.contentBeforeHold > 64) {
        throw new Error('contentBeforeHold is 1-64 and needs hold');
      }
    }
    if (o.hold) directives.push('hold=1');
    if (o.contentBeforeHold !== undefined) directives.push(`before=${o.contentBeforeHold}`);
    if (o.thinking) directives.push('thinking=1');
    if (o.image) directives.push('image=1');
    return `http://${PUBLIC_NETWORK.pinned['mock-llm'].alias}:8080/s/${scenario}/${directives.join(',') || '-'}`;
  }

  /** Register exact assistant content, not JSON. Use baseUrl(scenario, { reply: name }). */
  async registerReply(scenario: string, name: string, body: string): Promise<void> {
    if (!SCOPE_NAME.test(scenario)) throw new Error(`scenario ${JSON.stringify(scenario)} is not [A-Za-z0-9_.-]{1,80}`);
    if (!SCOPE_NAME.test(name)) throw new Error('reply is [A-Za-z0-9_.-]{1,80}');
    const res = await fetch(`${this.readUrl}/__replies/${scenario}/${name}`, {
      method: 'POST', headers: { 'Content-Type': 'text/plain; charset=utf-8' }, body,
      signal: AbortSignal.timeout(10_000),
    });
    if (!res.ok) throw new Error(`mock-llm register reply ${res.status}`);
  }

  /** Replace ordered rules for non-stream scoped '-' and unscoped chat completions.
   * Every supplied selector must match, and must contain at least 12 characters. */
  async registerReplyRules(scenario: string, rules: MockReplyRule[]): Promise<void> {
    if (!SCOPE_NAME.test(scenario)) throw new Error(`scenario ${JSON.stringify(scenario)} is not [A-Za-z0-9_.-]{1,80}`);
    const res = await fetch(`${this.readUrl}/__replies/${scenario}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(rules),
      signal: AbortSignal.timeout(10_000),
    });
    if (!res.ok) throw new Error(`mock-llm register reply rules ${res.status}`);
  }

  /** Clear this scenario's names and rules, leaving its request log available. */
  async clearReplies(scenario: string): Promise<void> {
    if (!SCOPE_NAME.test(scenario)) throw new Error(`scenario ${JSON.stringify(scenario)} is not [A-Za-z0-9_.-]{1,80}`);
    const res = await fetch(`${this.readUrl}/__replies/${scenario}`, {
      method: 'DELETE', signal: AbortSignal.timeout(10_000),
    });
    if (!res.ok) throw new Error(`mock-llm clear replies ${res.status}`);
  }

  /** All inference POSTs, including unscoped managed traffic and failures.
   * Optional message marker isolates concurrent walks; neither counter resets. */
  async inferenceCount(probe?: string): Promise<number> {
    if (!['localhost', '127.0.0.1', '[::1]'].includes(new URL(this.readUrl).hostname)) throw new Error('mock counts require loopback');
    if (probe !== undefined && !/^e2e-census-[a-f0-9]{24}$/.test(probe)) throw new Error('invalid census probe');
    const res = await fetch(`${this.readUrl}/__counts${probe ? `/${probe}` : ''}`, { signal: AbortSignal.timeout(10_000) });
    if (!res.ok) throw new Error(`mock-llm counts ${res.status}`);
    const body = await res.json() as { inferenceRequests: number };
    if (!Number.isSafeInteger(body.inferenceRequests) || body.inferenceRequests < 0) throw new Error('mock counts invalid');
    return body.inferenceRequests;
  }

  /** Every request the scenario received, oldest first. */
  async requests(scenario: string): Promise<RecordedRequest[]> {
    if (!SCOPE_NAME.test(scenario)) throw new Error(`scenario ${JSON.stringify(scenario)} is not [A-Za-z0-9_.-]{1,80}`);
    const res = await fetch(`${this.readUrl}/__requests/${scenario}`);
    if (!res.ok) throw new Error(`mock-llm read ${res.status}`);
    return ((await res.json()) as { requests: RecordedRequest[] }).requests;
  }
  private async readHistory(scenario: string) {
    if (!SCOPE_NAME.test(scenario)) throw new Error(`scenario ${JSON.stringify(scenario)} is not [A-Za-z0-9_.-]{1,80}`);
    const res = await fetch(`${this.readUrl}/__requests/${scenario}`, { redirect: 'error', signal: AbortSignal.timeout(15_000) });
    if (!res.ok) throw new Error(`mock-llm read ${res.status}`);
    const body = await res.json() as { scenario: string; requests: RecordedRequest[] };
    if (body.scenario !== scenario || !Array.isArray(body.requests)) throw new Error('mock request history malformed');
    return { requests: body.requests, instanceId: res.headers.get('x-e2e-mock-instance') };
  }

  /** Value-free evidence. A shortened or changed prefix is never a no-dispatch PASS.
   * Take the final checkpoint AFTER the consumer's terminal-state/readback barrier;
   * no finite sample alone proves that a later asynchronous dispatch cannot occur. */
  async checkpoint(scenario: string): Promise<Readonly<RequestCheckpoint>> {
    const { requests: rows, instanceId } = await this.readHistory(scenario);
    if (!instanceId || !/^[a-f0-9-]{36}$/.test(instanceId)) throw new Error('mock instance identity missing');
    return Object.freeze({ scenario, instanceId, count: rows.length, prefixDigest: digest(rows) });
  }

  /** Requests the scenario received since `before`, which must be exactly `expected`. */
  async dispatchSince(before: RequestCheckpoint, expected: number) {
    const { requests: rows, instanceId } = await this.readHistory(before.scenario);
    if (!instanceId || instanceId !== before.instanceId) throw new Error('mock instance changed');
    if (!Number.isSafeInteger(before.count) || before.count < 0 || rows.length < before.count ||
        digest(rows.slice(0, before.count)) !== before.prefixDigest) throw new Error('mock request history changed');
    const count = rows.length - before.count;
    if (!Number.isSafeInteger(expected) || expected < 0 || count !== expected) throw new Error('mock dispatch count mismatch');
    return { passed: true as const, scenario: before.scenario, instanceId, count, beforeDigest: before.prefixDigest, afterDigest: digest(rows) };
  }

  /** The scenario's held streams, oldest first, with their state and chunk count. */
  async streams(scenario: string): Promise<StreamReceipt[]> {
    if (!SCOPE_NAME.test(scenario)) throw new Error('invalid stream scenario');
    const response = await fetch(`${this.readUrl}/__streams/${scenario}`, { redirect: 'error', signal: AbortSignal.timeout(15_000) });
    if (!response.ok) throw new Error('mock stream read failed');
    const body = await response.json() as { scenario: string; streams: StreamReceipt[] };
    if (body.scenario !== scenario || !Array.isArray(body.streams) || body.streams.some(r =>
      !Number.isSafeInteger(r.attempt) || r.attempt < 1 || !['held', 'completed', 'cancelled'].includes(r.state) ||
      !Number.isSafeInteger(r.chunks) || r.chunks < 1)) throw new Error('mock stream receipt malformed');
    return body.streams;
  }

  /** Lets the held stream of this attempt finish; rejects when it is not held. */
  async release(scenario: string, attempt: number): Promise<void> {
    if (!SCOPE_NAME.test(scenario) || !Number.isSafeInteger(attempt) || attempt < 1) throw new Error('invalid stream control');
    const response = await fetch(`${this.readUrl}/__streams/${scenario}/${attempt}/release`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15_000),
    });
    if (response.status !== 200) throw new Error('mock stream is not held');
    await response.arrayBuffer();
  }
}
