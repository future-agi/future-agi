import { createHash } from 'node:crypto';
import type { APIRequestContext } from '@playwright/test';
import { uploadKnowledgeDocument, type KnowledgeActor } from './kb-upload';

/**
 * HR-JRN-11 / J03.L2 fixture + readers for the eval-playground foreign-KB leg.
 * Everything here is read-only except seedPlaygroundKb, which goes through the
 * public CreateKnowledgeBaseView upload path. No model/provider request is made.
 *
 * Backend facts (futureagi/):
 * - Playground route: model_hub/urls.py:1161 eval-playground/ -> EvalPlayGroundAPIView.
 * - Body contract: EvalPlayGroundSerializer, model_hub/serializers/eval_runner.py:262-278
 *   (template_id UUID optional, kb_id UUID nullable, config/mapping JSON, reject_unknown_fields
 *   at model_hub/views/separate_evals.py:7633).
 * - Order of refusals in post(): separate_evals.py:7648-7667 template access (400 MISSING_EVAL_TEMPLATE)
 *   and jev gate; 7676-7684 turing_oss gate (402 possible, skipped for eval_type 'code' per
 *   tfc/ee_gates.py:467); THEN 7687-7689 `knowledge_base_in_scope` -> not_found("Knowledge base not found")
 *   = HTTP 404 (tfc/utils/general_methods.py:292). All of that is before config handling and before
 *   _create_eval_instance (separate_evals.py:8114), which re-checks scope at eval_runner.py:3222-3234.
 *   So a 404 "Knowledge base not found" proves refusal at scope, before any dispatch.
 * - Scope predicate: knowledge_base_in_scope (eval_runner.py via helper at the file defining
 *   knowledge_base_id_for, org + workspace queryset).
 * - KB list: ListKnowledgeBaseDetailsView, model_hub/views/develop_dataset.py:17468-17505, GET
 *   knowledge-base/list/ (model_hub/urls.py:1146), result.table_data[{id,name}] filtered by organization.
 * - KB files: ExistingKnowledgeBaseView, develop_dataset.py:17520-17680, POST knowledge-base/files/
 *   (urls.py:1156), request LegacyKnowledgeBaseFilesRequestSerializer (serializers/contracts.py:841,
 *   page_size max MAX_PAGE_SIZE=100 model_hub/constants.py:25); response result.table_data
 *   [{id,name,file_size,status,updated,updated_by}], matching_file_ids, status, total_rows, last_updated
 *   (develop_dataset.py:17640-17665). Foreign/unknown kb -> 400 KNOWLEDGE_BASE_NOT_FOUND (17538-17546).
 */

export type KbResponse = { status: number; body: any };
export type KbSend = (actor: any, method: 'GET' | 'POST', path: string, body?: unknown) => Promise<KbResponse>;

const canonical = (v: unknown): unknown =>
  Array.isArray(v) ? v.map(canonical)
    : v && typeof v === 'object'
      ? Object.fromEntries(Object.entries(v as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : 1)).map(([k, x]) => [k, canonical(x)]))
      : v;

/** sha256 fingerprint of a canonical JSON value; never returns the value. */
export function fingerprint(value: unknown): string {
  return `sha256:${createHash('sha256').update(JSON.stringify(canonical(value)) ?? 'undefined').digest('hex')}`;
}

export type PlaygroundKb = {
  kbId: string; fileId: string; filename: string; name: string;
  fingerprints: { kb: string; file: string; contents: string };
};

/** Deterministic text KB with one known file, through the public upload path. */
export async function seedPlaygroundKb(req: APIRequestContext, actor: KnowledgeActor, suffix: string): Promise<PlaygroundKb> {
  const name = `e2e-pgkb-${suffix}`;
  const contents = 'Synthetic playground KB document.\nThe sky colour fixture is teal.\n';
  const seeded = await uploadKnowledgeDocument(req, actor, name, contents);
  return { ...seeded, name, fingerprints: { kb: fingerprint(seeded.kbId), file: fingerprint(seeded.fileId), contents: fingerprint(contents) } };
}

export type KbState = {
  fingerprint: string; fileCount: number; listedKbIds: string[]; indexStatus: string | null;
};

/**
 * Read-only "A KB state": list + files of the KB as its owner. Fingerprint covers the org KB list
 * (ids,names) and the KB's files (id,name,file_size) plus total_rows; volatile fields (status,
 * updated, updated_by, last_updated) are excluded because background indexing legitimately changes them.
 */
export async function readKbState(send: KbSend, actor: unknown, kbId: string): Promise<KbState> {
  const list = await send(actor, 'GET', '/model-hub/knowledge-base/list/');
  if (list.status !== 200) throw new Error(`KB list read failed with status ${list.status}`);
  const files = await send(actor, 'POST', '/model-hub/knowledge-base/files/', { kb_id: kbId, page_number: 0, page_size: 100 });
  if (files.status !== 200) throw new Error(`KB files read failed with status ${files.status}`);
  const listRows: { id: string; name: string }[] = list.body.result.table_data;
  const result = files.body.result;
  const fileRows: { id: string; name: string; file_size: number }[] = result.table_data;
  const stable = {
    list: listRows.map(({ id, name }) => ({ id, name })).sort((a, b) => (a.id < b.id ? -1 : 1)),
    files: fileRows.map(({ id, name, file_size }) => ({ id, name, file_size })).sort((a, b) => (a.id < b.id ? -1 : 1)),
    matching: [...result.matching_file_ids].sort(), total_rows: result.total_rows,
  };
  return { fingerprint: fingerprint(stable), fileCount: fileRows.length, listedKbIds: listRows.map(r => r.id), indexStatus: result.status ?? null };
}

/**
 * Playground body for org B citing org A's KB. template_id must be a template B can access (a SYSTEM
 * template, ideally eval_type 'code' so the turing gate at tfc/ee_gates.py:467 is skipped, or one of
 * B's own). No `model` is sent: the serializer default applies, and the request is refused at the KB
 * scope check before config handling or dispatch. No mapping values are provided.
 */
export function playgroundForeignKbBody(templateId: string, foreignKbId: string) {
  return { template_id: templateId, kb_id: foreignKbId, error_localizer: false, config: {}, mapping: {} };
}
export const PLAYGROUND_PATH = '/model-hub/eval-playground/';

export type RefusalClass = 'kb-scope-refused' | 'inconclusive-gated-before-kb-check' | 'accepted-or-dispatched' | 'server-error';

/** Only 404 + "Knowledge base not found" proves the scope refusal; other 4xx came from earlier gates. */
export function classifyPlaygroundRefusal(status: number, body: unknown): RefusalClass {
  if (status >= 500) return 'server-error';
  if (status >= 200 && status < 300) return 'accepted-or-dispatched';
  const text = JSON.stringify(body ?? '') ?? '';
  return status === 404 && /Knowledge base not found/.test(text) ? 'kb-scope-refused' : 'inconclusive-gated-before-kb-check';
}

export type RefusalObservation = {
  status: number; classification: RefusalClass; bodyBytes: number; elapsedMs: number;
  bodyFingerprint: string; withinBounds: boolean;
};

/** Run the refused request once and record only status/size/time/fingerprint. */
export async function boundedRefusalObservation(
  run: () => Promise<KbResponse>, bounds: { maxBytes: number; maxMs: number },
): Promise<RefusalObservation> {
  const t0 = performance.now();
  const res = await run();
  const elapsedMs = Math.round(performance.now() - t0);
  const bodyBytes = Buffer.byteLength(JSON.stringify(res.body ?? null));
  return {
    status: res.status, classification: classifyPlaygroundRefusal(res.status, res.body), bodyBytes, elapsedMs,
    bodyFingerprint: fingerprint(res.body ?? null),
    withinBounds: bodyBytes <= bounds.maxBytes && elapsedMs <= bounds.maxMs,
  };
}

/**
 * PRODUCT GAP: dispatch itself is unobservable. The only public eval call-log reader is
 * GET model-hub/get-eval-logs (urls.py:1124, GetAPICallLogView separate_evals.py:1549) which needs a
 * known log_id; no list/count/usage endpoint exists, and a refused playground request returns no log_id.
 * So "no APICallLog/usage row was created" cannot be read; only refusal class, size, time and the
 * KB list/files state before vs after are observable.
 */
export const DISPATCH_RECORD_GAP =
  'PRODUCT GAP: no public list/count of eval API call logs or usage; get-eval-logs requires a known log_id and a refused playground request returns none, so absence of dispatch cannot be read directly.';
