import pg from 'pg';
import type { ApiClient } from './api-client';

export const POLL = {
  // Collector flushes every 200ms in E2E (FI_BATCH_MAX_AGE=200ms; 5s in prod).
  SPAN_VISIBLE: { timeout: 15_000, intervals: [200, 300, 500, 1000] },
  // Temporal eval task reaching completed: E2E schedules tick every 3s.
  EVAL_RESULT: { timeout: 90_000, intervals: [500, 1000, 2000] },
  // A committed Postgres row reaching its pg_* table in TrajectDB. The mirror
  // streams, so this is well under a second; the timeout covers a busy runner.
  MIRROR_VISIBLE: { timeout: 60_000, intervals: [200, 300, 500, 1000] },
  ASYNC_JOB: { timeout: 60_000, intervals: [500, 1000, 2000] },
};

/** Columns TrajectDB also keeps among a span's `attributes`: not the sender's.
 *  As COLUMNS_AMONG_ATTRIBUTES in futureagi/tracer/services/trajectdb/span_reader.py. */
const COLUMNS_AMONG_ATTRIBUTES = new Set(['project_id', 'workspace_id', 'id', 'trace_session_id',
  'end_user_id', 'input', 'output', 'trace_name', 'prompt_version', '_version', 'attributes_extra',
  'cost_unknown', 'custom_eval_config_id', 'environment', 'eval_status', 'ingested_at_ns',
  'is_deleted', 'metadata', 'observation_type', 'org_id', 'project_version_id', 'prompt_label_id',
  'release', 'resource_attrs', 'semconv_source', 'service_name']);

export type SpanAttributes = { attrs_string: Record<string, string>;
  attrs_number: Record<string, number>; attrs_bool: Record<string, boolean> };

/** The sender's scalar attributes from a selected `attributes` column, split by
 *  type. SQL can read one key (`attrs_string['k']`, whatever its type), but
 *  selecting a whole `attrs_*` map gives NULL. Lists and objects are in `attributes_extra`; the
 *  top-level keys of the resource are copied in here too, and stay. */
export function spanAttributes(attributes: Record<string, unknown> | null): SpanAttributes {
  const split: SpanAttributes = { attrs_string: {}, attrs_number: {}, attrs_bool: {} };
  for (const [key, value] of Object.entries(attributes ?? {})) {
    if (COLUMNS_AMONG_ATTRIBUTES.has(key)) continue;
    if (typeof value === 'string') split.attrs_string[key] = value;
    else if (typeof value === 'number') split.attrs_number[key] = value;
    else if (typeof value === 'boolean') split.attrs_bool[key] = value;
  }
  return split;
}

/** One attribute by type: the value, or that type's empty value, and 1 or 0 for
 *  "stored with this type". Compare types with this, never in SQL: there
 *  `attrs_number['k']` and `mapContains(attrs_number, 'k')` answer for a key of
 *  any type. */
export function typedAttribute(attributes: Record<string, unknown> | null, key: string) {
  const { attrs_string, attrs_number, attrs_bool } = spanAttributes(attributes);
  return {
    string: attrs_string[key] ?? '', has_string: Number(Object.hasOwn(attrs_string, key)),
    number: attrs_number[key] ?? 0, has_number: Number(Object.hasOwn(attrs_number, key)),
    bool: Number(attrs_bool[key] ?? false), has_bool: Number(Object.hasOwn(attrs_bool, key)),
  };
}

/** A Postgres timestamp as trajectdb-pg-mirror stores it ("2026-12-30
 *  05:52:00.66+00"), as the ISO text with microseconds that Postgres gives for
 *  to_char(… AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'). */
export function mirroredTime(text: string): string;
export function mirroredTime(text: string | null): string | null;
export function mirroredTime(text: string | null): string | null {
  if (text === null) return null;
  const parts = /^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?\+00(?::?00)?$/.exec(text);
  if (!parts) throw new Error(`Not a mirrored UTC timestamp: ${text}`);
  return `${parts[1]}T${parts[2]}.${(parts[3] ?? '').padEnd(6, '0')}Z`;
}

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

  constructor(private cfg: { api: ApiClient; tdbUrl: string; tdbDatabase: string; tdbApiKey: string;
    pgUrl: string }) {
    this.pool = new pg.Pool({ connectionString: cfg.pgUrl, max: 2 });
  }

  /** Read-only TrajectDB SQL over HTTP, with server-side param binding:
   *  probe.tdb('SELECT … WHERE project_id = {p:String}', { p: id }).
   *
   *  Every read sees the latest version of a row. `spans` is built in;
   *  Postgres tables are mirrored as `pg_<table>`; the observed attributes are
   *  `fi_observed_attribute_keys` and `fi_observed_attribute_values`. An unknown
   *  column reads as NULL instead of failing, so check names against
   *  futureagi/tracer/services/trajectdb/schema. */
  async tdb<T>(query: string, params: Record<string, string | number> = {}): Promise<T[]> {
    const url = new URL(this.cfg.tdbUrl);
    url.searchParams.set('database', this.cfg.tdbDatabase);
    url.searchParams.set('default_format', 'JSONEachRow');
    for (const [k, v] of Object.entries(params)) url.searchParams.set(`param_${k}`, String(v));
    // `connection: close` gives every read its own connection. Otherwise fetch
    // reuses a pooled keep-alive socket that the server may have closed while a
    // poll waited, and the read fails with "fetch failed: other side closed".
    const init = { method: 'POST', body: query,
      headers: { Authorization: `Bearer ${this.cfg.tdbApiKey}`, connection: 'close' } };
    let res: Response;
    try {
      res = await fetch(url, init);
    } catch (err) {
      // These are reads (SELECT), so sending one again is safe. Retry once, and
      // only when the socket closed under the request; anything else stands.
      if (!closedSocket(err)) throw err;
      res = await fetch(url, init);
    }
    if (!res.ok) throw new Error(`TrajectDB ${res.status}: ${await res.text()}`);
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
