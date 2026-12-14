// Which browser request is the Skills version-cohort projection (OBS-E2E-070). The page sends
// other POSTs with differently shaped bodies first or concurrently; the trace list, for one,
// sends `filters` as a JSON string. So identify the endpoint before reading `filters`, never
// assume their shape, and never throw: a waiter predicate that throws ends the wait.
export interface CohortTarget {
  projectId: string;
  versionId: string;
}

const COHORT_PATH = '/tracer/trace/skill-projection/';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function filtersTheVersion(entry: unknown, versionId: string): boolean {
  if (!isRecord(entry) || !isRecord(entry.filter_config)) return false;
  const config = entry.filter_config;
  return entry.column_id === 'skill.version_id'
    && config.col_type === 'SKILL'
    && config.filter_type === 'text'
    && config.filter_op === 'equals'
    && config.filter_value === versionId
    && (entry.group ?? 0) === 0;
}

export function isSkillCohortRequest(method: string, pathname: string, body: unknown, target: CohortTarget): boolean {
  if (method !== 'POST' || !pathname.endsWith(COHORT_PATH) || !isRecord(body)) return false;
  if (body.projection !== 'cohort' || body.project_id !== target.projectId) return false;
  if (typeof body.from !== 'string' || typeof body.to !== 'string') return false;
  const from = Date.parse(body.from);
  const to = Date.parse(body.to);
  if (!(Number.isFinite(from) && Number.isFinite(to) && from < to)) return false;
  return Array.isArray(body.filters) && body.filters.some((entry) => filtersTheVersion(entry, target.versionId));
}

// One non-secret line about the observed cohort response, for CI summaries: the HTTP status, the
// error envelope's `code` (or `none`), and the request's own elapsed time. No body, headers or ids.
// e2e/scripts/skills-coverage.py prints only lines that match this exact shape.
export const OBSERVATION_TYPE = 'skills-observation';

export function cohortObservationLine(status: number | null, code: unknown, elapsedMs: number | null): string {
  const safeStatus = typeof status === 'number' && Number.isInteger(status) && status >= 100 && status <= 599 ? String(status) : '000';
  const safeCode = typeof code === 'string' && /^[A-Za-z0-9_.-]{1,64}$/.test(code) ? code.toLowerCase()
    : code === undefined || code === null ? 'none' : 'other';
  const ms = typeof elapsedMs === 'number' && Number.isFinite(elapsedMs) && elapsedMs >= 0 ? Math.min(Math.round(elapsedMs), 9_999_999) : 0;
  return `cohort status=${safeStatus} code=${safeCode} elapsed_ms=${ms}`;
}

// One non-secret timing line per named step of a Skills flow, so a slow step is visible in CI
// summaries even when the test then times out. skills-coverage.py prints only this exact shape.
export function stepObservationLine(step: string, elapsedMs: number): string {
  const safeStep = /^[a-z0-9_.-]{1,64}$/.test(step) ? step : 'other';
  const ms = Number.isFinite(elapsedMs) && elapsedMs >= 0 ? Math.min(Math.round(elapsedMs), 9_999_999) : 0;
  return `step ${safeStep} elapsed_ms=${ms}`;
}

// The trace list request (TraceGrid). It sends `filters` as a JSON string in the query (GET) or
// body (POST).
export const TRACE_LIST_PATH = '/tracer/trace/list_traces_of_session/';
// The span list request (SpanGrid). It sends `filters` the same way.
export const SPAN_LIST_PATH = '/tracer/observation-span/list_spans_observe/';
const MAX_LISTED_FILTERS = 16;

/** The `filters` a trace- or span-list request carried, or null when they can't be read. Never throws. */
export function traceListFilters(method: string, url: string, postJson: () => unknown): unknown[] | null {
  try {
    let raw: unknown;
    if (method === 'POST') {
      const body = postJson();
      raw = isRecord(body) ? body.filters : undefined;
    } else {
      raw = new URL(url).searchParams.get('filters');
    }
    const items = typeof raw === 'string' ? JSON.parse(raw) : raw;
    return Array.isArray(items) ? items : null;
  } catch {
    return null;
  }
}

export function hasSkillItem(items: unknown[] | null): boolean {
  return Array.isArray(items) && items.some((entry) => isRecord(entry) && isRecord(entry.filter_config)
    && entry.filter_config.col_type === 'SKILL');
}

// A run of 8 hex characters: every UUID has one (its first group), as do longer ids and tokens.
const ID_LIKE = /[0-9a-f]{8}/;

// A filter as column/operator/group: never its value. A column id that is not a plain lowercase
// name, or that looks like it holds an id (ID_LIKE, e.g. an evaluation column's UUID), prints as
// `other`.
function filterTriple(entry: unknown): string {
  if (!isRecord(entry)) return 'other/other/0';
  const column = typeof entry.column_id === 'string' && /^[a-z][a-z0-9_.-]{0,63}$/.test(entry.column_id)
    && !ID_LIKE.test(entry.column_id) ? entry.column_id : 'other';
  const config = isRecord(entry.filter_config) ? entry.filter_config : {};
  const op = typeof config.filter_op === 'string' && /^[a-z_]{1,32}$/.test(config.filter_op) ? config.filter_op : 'other';
  const group = typeof entry.group === 'number' && Number.isInteger(entry.group) && entry.group >= 0 && entry.group <= 9999
    ? entry.group : 0;
  return `${column}/${op}/${group}`;
}

export type ListOutcome = { status: number } | { failure: string } | null;

// One non-secret line per trace- or span-list request seen after a navigation: its method, each
// filter's column/operator/group (no values), whether it carried the filters the test waits for,
// its HTTP status, failure text or `pending`, and when it was sent (ms since the navigation
// started). Span-list lines say `endpoint=spans`; trace-list lines name no endpoint. No ids,
// bodies or headers. skills-coverage.py prints only this exact shape.
export function listObservationLine(method: string, items: unknown[] | null, matched: boolean,
  outcome: ListOutcome, elapsedMs: number, endpoint: 'traces' | 'spans' = 'traces'): string {
  const safeMethod = /^[A-Z]{1,7}$/.test(method) ? method : 'OTHER';
  const filters = items === null ? 'unreadable' : items.length === 0 ? 'none'
    : items.length > MAX_LISTED_FILTERS ? 'many' : items.map(filterTriple).join('+');
  let safeOutcome = 'pending';
  if (outcome && 'status' in outcome) {
    safeOutcome = Number.isInteger(outcome.status) && outcome.status >= 100 && outcome.status <= 599
      ? `status-${outcome.status}` : 'status-000';
  } else if (outcome && 'failure' in outcome) {
    const text = String(outcome.failure).toLowerCase().replace(/[^a-z0-9_.-]/g, '_').slice(0, 64);
    safeOutcome = `failed-${text && !ID_LIKE.test(text) ? text : 'other'}`;
  }
  const ms = Number.isFinite(elapsedMs) && elapsedMs >= 0 ? Math.min(Math.round(elapsedMs), 9_999_999) : 0;
  return `list ${endpoint === 'spans' ? 'endpoint=spans ' : ''}method=${safeMethod} filters=${filters} matched=${matched} outcome=${safeOutcome} elapsed_ms=${ms}`;
}
