import pg from 'pg';
import type { ApiClient } from './api-client';

export const POLL = {
  // Collector inserts synchronously per export batch; SDK flush dominates.
  SPAN_VISIBLE: { timeout: 15_000, intervals: [500, 1000, 2000] },
  // Temporal eval task reaching completed: schedule ticks every 10s + worker latency.
  EVAL_RESULT: { timeout: 90_000, intervals: [2000, 5000] },
  // PG→ClickHouse via the PeerDB CDC mirror: ~20.7s typical, but observed
  // past 90s under parallel load. Used by any read of a CDC-fed table.
  CDC_VISIBLE: { timeout: 180_000, intervals: [2000, 5000] },
  ASYNC_JOB: { timeout: 60_000, intervals: [2000, 5000] },
  // The gateway's periodic org-config/key sync (AGENTCC_SYNC_INTERVAL 60s in
  // both stacks) plus a 15s margin: a change the save's push did not carry.
  GATEWAY_SYNC: { timeout: 75_000, intervals: [2000, 5000] },
  // A Temporal schedule's next tick after a retry backoff: a 30-60s interval
  // (agentcc_alerts.py, webhook delivery) after webhook_delivery.retry_delay's
  // 30s, plus the run itself.
  SCHEDULE_TICK: { timeout: 150_000, intervals: [2000, 5000] },
};

/** fetch's error when the server closed the socket under a request (undici's
 *  SocketError "other side closed", or a reset), as opposed to a refused
 *  connection, a DNS failure or an HTTP error status. */
function closedSocket(err: unknown): boolean {
  if (!(err instanceof TypeError)) return false;
  const code = (err as { cause?: { code?: unknown } }).cause?.code;
  return code === 'UND_ERR_SOCKET' || code === 'ECONNRESET';
}

export class StateProbe {
  private pool: pg.Pool;

  constructor(private cfg: { api: ApiClient; chUrl: string; chDatabase: string; pgUrl: string;
    chPassword: string; catalogChUrl?: string; catalogChDatabase?: string }) {
    this.pool = new pg.Pool({ connectionString: cfg.pgUrl, max: 2 });
  }

  /** Read-only ClickHouse query over HTTP, as user `default`, with server-side param binding:
   *  probe.ch('SELECT … WHERE project_id = {p:UUID}', { p: id }) */
  async ch<T>(query: string, params: Record<string, string | number> = {}): Promise<T[]> {
    return this.queryCh<T>(this.cfg.chUrl, this.cfg.chDatabase, query, params);
  }

  /** Catalog queries use unqualified table names so the configured database applies. */
  async catalogCh<T>(query: string, params: Record<string, string | number> = {}): Promise<T[]> {
    return this.queryCh<T>(this.cfg.catalogChUrl ?? this.cfg.chUrl,
      this.cfg.catalogChDatabase ?? 'property_catalog', query, params);
  }

  private async queryCh<T>(endpoint: string, database: string, query: string,
    params: Record<string, string | number>): Promise<T[]> {
    const url = new URL(endpoint);
    url.searchParams.set('database', database);
    url.searchParams.set('default_format', 'JSONEachRow');
    for (const [k, v] of Object.entries(params)) url.searchParams.set(`param_${k}`, String(v));
    // `connection: close` gives every read its own connection. Otherwise fetch
    // reuses a pooled keep-alive socket that ClickHouse may have closed while a
    // poll waited, and the read fails with "fetch failed: other side closed".
    const init = { method: 'POST', body: query,
      headers: { 'X-ClickHouse-User': 'default', 'X-ClickHouse-Key': this.cfg.chPassword,
        connection: 'close' } };
    let res: Response;
    try {
      res = await fetch(url, init);
    } catch (err) {
      // These are reads (SELECT), so sending one again is safe. Retry once, and
      // only when the socket closed under the request; anything else stands.
      if (!closedSocket(err)) throw err;
      res = await fetch(url, init);
    }
    if (!res.ok) throw new Error(`CH ${res.status}: ${await res.text()}`);
    const text = (await res.text()).trim();
    return text ? text.split('\n').map(line => JSON.parse(line) as T) : [];
  }

  async pg<T extends pg.QueryResultRow>(text: string, values: unknown[] = []): Promise<T[]> {
    return (await this.pool.query<T>(text, values)).rows;
  }

  /** The same list endpoint the UI calls — the preferred assertion lane. */
  async apiList<T>(path: string, params?: Record<string, string | number>): Promise<T[]> {
    const body = await this.cfg.api.get<{ result: { table: T[] } }>(path, params);
    return body.result.table;
  }

  async dispose() { await this.pool.end(); }
}
