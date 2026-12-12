import { createHash } from 'node:crypto';

// J03.L3 (HR-JRN-12): a complete org-A graph reader and public-path fixtures for
// the revoked-template / version-pin / foreign-KB legs. Everything here is pure or
// goes through a caller-supplied sender; nothing writes SQL and nothing calls a
// model or provider (every add_user_eval body sets run:false, so the attempt is an
// authorization probe on resolution only, never on execution).
//
// Product facts (backend paths are relative to futureagi/):
//  * Tables use Django default names: model_hub/models/develop_dataset.py (Dataset:98,
//    Column:245, Row:284, Cell:341, KnowledgeBaseFile:415), models/experiments.py
//    (ExperimentDatasetTable:45, ExperimentsTable:82 incl. user_eval_template_ids and
//    experiments_datasets M2M, ExperimentPromptConfig:332, ExperimentAgentConfig:430,
//    ExperimentComparison:467), models/evals_metric.py (EvalTemplate:114,
//    UserEvalMetric:309 with pinned_version FK, EvalTemplateVersion:760),
//    models/column_config.py (ColumnConfig:10). No model above sets db_table.
//  * The KB a request can reference is KnowledgeBaseFile, not models/kb.py:KnowledgeBase:
//    model_hub/utils/workspace_scope.py:151 scoped_knowledge_base_queryset and :186
//    knowledge_base_in_scope both read KnowledgeBaseFile.
//  * Soft delete (tfc/utils/base_model.py `deleted`) keeps the row, so no query filters
//    on `deleted`: a revoke, restore or soft delete must show as a changed fingerprint.

export type PgLike = (text: string, values?: unknown[]) => Promise<Array<Record<string, unknown>>>;

/** Same digest the spec uses: sha256 over JSON.stringify. */
export const fingerprint = (value: unknown) =>
  `sha256:${createHash('sha256').update(JSON.stringify(value)).digest('hex')}`;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const UUID_G = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;
const uuidOrThrow = (name: string, value: unknown): string => {
  if (typeof value !== 'string' || !UUID.test(value)) throw new Error(`grid-graph: ${name} is not a uuid`);
  return value;
};

// ---------------------------------------------------------------------------
// (1) Complete org-A graph reader
// ---------------------------------------------------------------------------

export const GRAPH_KINDS = [
  'dataset', 'row', 'column', 'cell', 'column_config',
  'experiment', 'experiment_dataset', 'experiment_prompt_config', 'experiment_agent_config',
  'experiment_comparison', 'experiment_eval_link', 'experiment_dataset_column_link',
  'user_eval_metric', 'eval_template', 'eval_template_version',
  'knowledge_base', 'knowledge_base_file',
] as const;
export type GraphKind = (typeof GRAPH_KINDS)[number];

export interface GraphScope {
  organizationId: string;
  datasetId: string;
  /** Org-A eval templates a fixture created (live or revoked). Templates the dataset's metrics use are always included. */
  templateIds?: string[];
  /** Org-A knowledge-base ids (KnowledgeBaseFile ids) the attempts may reference. */
  kbIds?: string[];
}
export interface GraphQuery { kind: GraphKind; sql: string; params: unknown[] }

// Experiments of the dataset, or whose snapshot is the dataset; the dataset's org is bound ($2).
const EXP = `SELECT e.id FROM model_hub_experimentstable e JOIN model_hub_dataset d ON d.id = e.dataset_id
    WHERE d.organization_id = $2 AND (e.dataset_id = $1 OR e.snapshot_dataset_id = $1)`;
// Both the experiment FK and the legacy experiments_datasets M2M (models/experiments.py:45-80, :115-117).
const EDT = `SELECT x.id FROM model_hub_experimentdatasettable x WHERE x.experiment_id IN (${EXP})
    OR x.id IN (SELECT l.experimentdatasettable_id FROM model_hub_experimentstable_experiments_datasets l
      WHERE l.experimentstable_id IN (${EXP}))`;
const DS = 'd.id = $1 AND d.organization_id = $2';
const TEMPLATE_SCOPE = `t.organization_id = $2 AND (t.id = ANY($3::uuid[]) OR t.id IN (
    SELECT m.template_id FROM model_hub_userevalmetric m WHERE m.dataset_id = $1 AND m.organization_id = $2))`;

/** One parameterised, ordered, organisation-scoped, read-only SELECT per kind. */
export function graphQueries(scope: GraphScope): GraphQuery[] {
  const org = uuidOrThrow('organizationId', scope.organizationId);
  const dataset = uuidOrThrow('datasetId', scope.datasetId);
  const templates = (scope.templateIds ?? []).map(id => uuidOrThrow('templateIds[]', id));
  const kbs = (scope.kbIds ?? []).map(id => uuidOrThrow('kbIds[]', id));
  const base = [dataset, org];
  const q = (kind: GraphKind, sql: string, params: unknown[] = base): GraphQuery => ({ kind, sql, params });
  const state = (alias: string) => `to_jsonb(${alias})::text AS state`;
  const out: GraphQuery[] = [
    q('dataset', `SELECT ${state('d')} FROM model_hub_dataset d WHERE ${DS} ORDER BY state`),
    q('row', `SELECT ${state('r')} FROM model_hub_row r JOIN model_hub_dataset d ON d.id = r.dataset_id
      WHERE ${DS} ORDER BY state`),
    q('column', `SELECT ${state('c')} FROM model_hub_column c JOIN model_hub_dataset d ON d.id = c.dataset_id
      WHERE ${DS} ORDER BY state`),
    q('cell', `SELECT ${state('c')} FROM model_hub_cell c JOIN model_hub_dataset d ON d.id = c.dataset_id
      WHERE ${DS} ORDER BY state`),
    // ColumnConfig.identifier names the table's subject (models/column_config.py:24-26).
    q('column_config', `SELECT ${state('cc')} FROM model_hub_columnconfig cc
      WHERE cc.organization_id = $2 AND cc.identifier = $1::text ORDER BY state`),
    q('experiment', `SELECT ${state('e')} FROM model_hub_experimentstable e WHERE e.id IN (${EXP}) ORDER BY state`),
    q('experiment_dataset', `SELECT ${state('x')} FROM model_hub_experimentdatasettable x
      WHERE x.id IN (${EDT}) ORDER BY state`),
    q('experiment_prompt_config', `SELECT ${state('p')} FROM model_hub_experimentpromptconfig p
      WHERE p.experiment_dataset_id IN (${EDT}) ORDER BY state`),
    q('experiment_agent_config', `SELECT ${state('a')} FROM model_hub_experimentagentconfig a
      WHERE a.experiment_dataset_id IN (${EDT}) ORDER BY state`),
    q('experiment_comparison', `SELECT ${state('k')} FROM model_hub_experimentcomparison k
      WHERE k.experiment_id IN (${EXP}) ORDER BY state`),
    // M2M ExperimentsTable.user_eval_template_ids (models/experiments.py:100-102).
    q('experiment_eval_link', `SELECT jsonb_build_object('experiment', l.experimentstable_id,
      'metric', l.userevalmetric_id)::text AS state FROM model_hub_experimentstable_user_eval_template_ids l
      WHERE l.experimentstable_id IN (${EXP}) ORDER BY state`),
    // M2M ExperimentDatasetTable.columns (models/experiments.py:53-55).
    q('experiment_dataset_column_link', `SELECT jsonb_build_object('experiment_dataset', l.experimentdatasettable_id,
      'column', l.column_id)::text AS state FROM model_hub_experimentdatasettable_columns l
      WHERE l.experimentdatasettable_id IN (${EDT}) ORDER BY state`),
    // pinned_version_id is a column of UserEvalMetric (models/evals_metric.py:~431), so a pin shows here.
    q('user_eval_metric', `SELECT ${state('m')} FROM model_hub_userevalmetric m
      WHERE m.organization_id = $2 AND (m.dataset_id = $1 OR m.template_id = ANY($3::uuid[])) ORDER BY state`,
    [dataset, org, templates]),
    q('eval_template', `SELECT ${state('t')} FROM model_hub_evaltemplate t WHERE ${TEMPLATE_SCOPE} ORDER BY state`,
      [dataset, org, templates]),
    q('eval_template_version', `SELECT ${state('v')} FROM model_hub_evaltemplateversion v
      JOIN model_hub_evaltemplate t ON t.id = v.eval_template_id WHERE ${TEMPLATE_SCOPE} ORDER BY state`,
    [dataset, org, templates]),
    // Stable projection only: KnowledgeBaseFile.status/last_error/updated_at change while the
    // asynchronous ingestion runs (develop_dataset.py:17095-17110), which is not an attempt effect.
    q('knowledge_base', `SELECT jsonb_build_object('id', k.id, 'name', k.name, 'organization_id', k.organization_id,
      'workspace_id', k.workspace_id, 'deleted', k.deleted, 'size', k.size, 'created_by', k.created_by)::text AS state
      FROM model_hub_knowledgebasefile k WHERE k.organization_id = $1 AND k.id = ANY($2::uuid[]) ORDER BY state`,
    [org, kbs]),
    q('knowledge_base_file', `SELECT jsonb_build_object('kb', l.knowledgebasefile_id, 'file', f.id, 'name', f.name,
      'deleted', f.deleted)::text AS state FROM model_hub_knowledgebasefile_files l
      JOIN model_hub_files f ON f.id = l.files_id JOIN model_hub_knowledgebasefile k ON k.id = l.knowledgebasefile_id
      WHERE k.organization_id = $1 AND k.id = ANY($2::uuid[]) ORDER BY state`, [org, kbs]),
  ];
  return out;
}

export type GraphFingerprints = Record<string, string>;

/** Labelled per-kind fingerprints; run the reads as A's graph before and after every B attempt. */
export async function readGraph(pg: PgLike, scope: GraphScope): Promise<GraphFingerprints> {
  const out: GraphFingerprints = {};
  for (const query of graphQueries(scope)) out[query.kind] = fingerprint(await pg(query.sql, query.params));
  return out;
}

/** Kind names whose fingerprint differs (or that exist on one side only), in graph order. */
export function changedKinds(before: GraphFingerprints, after: GraphFingerprints): string[] {
  const keys = new Set([...Object.keys(before), ...Object.keys(after)]);
  const ordered = [...GRAPH_KINDS.filter(k => keys.has(k)), ...[...keys].filter(k => !(GRAPH_KINDS as readonly string[]).includes(k)).sort()];
  return ordered.filter(k => before[k] !== after[k]);
}

// ---------------------------------------------------------------------------
// (2) Fixtures through public endpoints
// ---------------------------------------------------------------------------

export type SendResult = { status: number; body: unknown };
/** Adapt ScopeActors.send: (a, m, p, d) => scopes.send(a, m, p, d). */
export type Send<A> = (actor: A, method: string, path: string, data?: unknown) => Promise<SendResult>;

const MODEL = 'gpt-4o-mini'; // as flows/datasets/experiment-scope-seed.ts; never executed here (run:false)
const CREATE_V2 = '/model-hub/eval-templates/create-v2/';
const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';

async function step<A>(send: Send<A>, label: string, actor: A, method: string, path: string, data: unknown) {
  const response = await send(actor, method, path, data);
  // Status and step name only: a body can carry customer values.
  if (response.status !== 200) throw new Error(`grid-graph seed step "${label}" (${path.replace(UUID_G, ':id')}) answered ${response.status}`);
  return response.body as { result?: Record<string, unknown> };
}
const resultId = (label: string, body: { result?: Record<string, unknown> }, key = 'id') =>
  uuidOrThrow(`${label}.${key}`, body.result?.[key]);

const evalCreateBody = (name: string) => ({
  name, eval_type: 'llm', model: MODEL, instructions: 'Classify {{output}}.',
  output_type: 'pass_fail', pass_threshold: 0.5, check_internet: false, error_localizer_enabled: false,
});

export interface RevokedTemplate { templateId: string; versionId: string; versionNumber: number | null }

/**
 * Org A: create an eval template, add a version, then delete (revoke) the template.
 *  - EvalTemplateCreateV2View.post, separate_evals.py:2856; request contract
 *    EvalTemplateCreateV2RequestSerializer, serializers/contracts.py:2629; response result.id.
 *  - EvalTemplateVersionCreateView.post, separate_evals.py:4081 (contracts.py:2832); response
 *    CreateVersionResponse id/version_number (separate_evals.py:~4185).
 *  - DeleteEvalTemplateView.post, separate_evals.py:8574 (DeleteEvalTemplateSerializer,
 *    serializers/eval_runner.py:362): soft-deletes the template and its UserEvalMetrics but leaves
 *    EvalTemplateVersion rows deleted=False, so the version id still exists after revocation.
 * Take the A-graph baseline AFTER this returns: the delete is A's own write, not an attempt effect.
 */
export async function seedRevokedTemplate<A>(send: Send<A>, owner: A, suffix: string): Promise<RevokedTemplate> {
  const created = await step(send, 'create template', owner, 'POST', CREATE_V2, evalCreateBody(`e2e-l3-revoked-${suffix}`));
  const templateId = resultId('create-v2', created);
  const version = await step(send, 'create version', owner, 'POST',
    `/model-hub/eval-templates/${templateId}/versions/create/`, { criteria: 'e2e l3 version', model: MODEL });
  const versionId = resultId('versions/create', version);
  await step(send, 'revoke template', owner, 'POST', '/model-hub/delete-eval-template/', { eval_template_id: templateId });
  const n = version.result?.version_number;
  return { templateId, versionId, versionNumber: typeof n === 'number' ? n : null };
}

export interface OwnFixtures { datasetId: string; templateId: string }

/**
 * Org B's own disposable dataset and eval template, so a refusal is about the A id, not about a
 * missing B parent. ManualDatasetCreateRequestSerializer (model_hub/urls.py create-dataset-manually,
 * result.dataset_id as the spec uses) and create-v2 above.
 */
export async function seedOwnFixtures<A>(send: Send<A>, actor: A, suffix: string): Promise<OwnFixtures> {
  const dataset = await step(send, 'create own dataset', actor, 'POST', CREATE_DATASET,
    { dataset_name: `e2e-l3-own-b-${suffix}`, number_of_rows: 1, number_of_columns: 1 });
  const template = await step(send, 'create own template', actor, 'POST', CREATE_V2, evalCreateBody(`e2e-l3-own-b-eval-${suffix}`));
  return { datasetId: resultId('create-dataset-manually', dataset, 'dataset_id'), templateId: resultId('create-v2', template) };
}

/** One B request and the exact refusal the backend code produces for it. */
export interface Attempt {
  label: string; method: string; path: string; data?: unknown;
  /** Exact statuses the backend can answer for a refusal; any other status is a failure. */
  expected: number[];
  /** Backend file:line the status and body shape are derived from. */
  source: string;
}

export interface AttemptIds {
  aTemplateId: string; aVersionId: string; aDatasetId: string; aColumnId: string; aKbId: string;
  bDatasetId: string; bTemplateId: string; aExperimentId?: string;
}

// UserEvalMutationRequestSerializer, contracts.py:3842-3861: name<=50, template_id, config required;
// kb_id UUID; pinned_version_id string<=36. run:false keeps it a resolution-only probe.
const bind = (name: string, templateId: string, extra: Record<string, unknown> = {}) => ({
  name, template_id: templateId, model: MODEL, run: false,
  config: { mapping: {}, config: {}, reason_column: false }, ...extra,
});
const addEval = (datasetId: string) => `/model-hub/develops/${datasetId}/add_user_eval/`;
const ADD_EVAL_ORDER = 'AddUserEvalView.post develop_dataset.py:10178 resolves in order: dataset (:10218-10220 404), '
  + 'template (:10247-10249 404, _request_eval_template_queryset develop_dataset.py:780 filters deleted=False and the caller org), '
  + 'version (:10251-10257, dataset_eval_version_selection.py:13-22 ValueError -> 400), KB (:10264-10266 404)';

/**
 * Revoked template and new version pin. B names A's deleted template, and A's version, on B's own
 * dataset; plus the template-level writes (version create, set-default, delete) on A's template.
 */
export function revokedTemplateAttempts(ids: Pick<AttemptIds, 'aTemplateId' | 'aVersionId' | 'aDatasetId' | 'bDatasetId' | 'bTemplateId'>): Attempt[] {
  return [
    { label: 'B pins revoked A template and A version on B dataset', method: 'POST', path: addEval(ids.bDatasetId),
      data: bind('l3-revoked', ids.aTemplateId, { pinned_version_id: ids.aVersionId }), expected: [404],
      source: `${ADD_EVAL_ORDER}; the template lookup fails first (foreign and revoked)` },
    // The pin is checked against the resolved (B) template's own live versions: A's id is not among them.
    { label: 'B pins A version on its own template', method: 'POST', path: addEval(ids.bDatasetId),
      data: bind('l3-pin', ids.bTemplateId, { pinned_version_id: ids.aVersionId }), expected: [400],
      source: 'develop_dataset.py:10251-10257 -> dataset_eval_version_selection.py:13-22 "Selected version not found" (ValueError) -> bad_request 400; this is the backend answer, not 403/404' },
    { label: 'B binds A dataset with its own template', method: 'POST', path: addEval(ids.aDatasetId),
      data: bind('l3-adataset', ids.bTemplateId), expected: [404],
      source: 'develop_dataset.py:10218-10220 _request_dataset_queryset(request) is org-scoped (:438-448)' },
    { label: 'B creates a version on A template', method: 'POST', path: `/model-hub/eval-templates/${ids.aTemplateId}/versions/create/`,
      data: { criteria: 'e2e-foreign' }, expected: [404],
      source: 'EvalTemplateVersionCreateView.post separate_evals.py:4081, lookup organization=B owner=USER deleted=False -> :4123' },
    { label: 'B sets default version on A template', method: 'PUT',
      path: `/model-hub/eval-templates/${ids.aTemplateId}/versions/${ids.aVersionId}/set-default/`, data: {}, expected: [404],
      source: 'SetDefaultVersionView.put separate_evals.py:4459, template lookup -> :4493' },
    { label: 'B deletes A template', method: 'POST', path: '/model-hub/delete-eval-template/',
      data: { eval_template_id: ids.aTemplateId }, expected: [404],
      source: 'DeleteEvalTemplateView.post separate_evals.py:8574, lookup organization=B -> :8601 MISSING_EVAL_TEMPLATE (404)' },
  ];
}

/**
 * Foreign KB reference: B's own eval binding on B's own dataset names an A KB id. Create the A KB
 * with lib/kb-upload.ts uploadKnowledgeDocument (public CreateKnowledgeBaseView.post); its kbId is aKbId.
 */
export function foreignKbAttempts(ids: Pick<AttemptIds, 'aKbId' | 'bDatasetId' | 'bTemplateId'>): Attempt[] {
  return [{ label: 'B binds A knowledge base to its own eval', method: 'POST', path: addEval(ids.bDatasetId),
    data: bind('l3-kb', ids.bTemplateId, { kb_id: ids.aKbId }), expected: [404],
    source: 'develop_dataset.py:10264-10266 knowledge_base_in_scope(request, kb_id) -> workspace_scope.py:186-195 -> :151-161 (org-scoped KnowledgeBaseFile) -> 404 "Knowledge base not found"' }];
}

/**
 * NOT a refusal gate. create-v2 and update-v2 store `knowledge_bases` ids in the template config
 * without any scope check, so B can persist an A KB id there today. Report it; do not assert a refusal.
 */
export const KB_REFERENCE_PRODUCT_GAP = {
  accepts: 'POST /model-hub/eval-templates/create-v2/ knowledge_bases',
  also: 'POST /model-hub/eval-templates/{id}/update/ knowledge_bases',
  evidence: [
    'model_hub/views/separate_evals.py:3099 config["knowledge_bases"] = req.knowledge_bases with no knowledge_base_in_scope call in :2856-3260',
    'model_hub/views/separate_evals.py:3877-3880 template.config["knowledge_bases"] = req.knowledge_bases, same absence',
    'serializers/contracts.py:~2690 knowledge_bases is ListField(CharField): no UUID or ownership validation',
  ],
  missing: 'an org/workspace scope check (knowledge_base_in_scope) on knowledge_bases ids at template save; the runtime reader (EE) was not read',
} as const;

/**
 * Experiment-configuration and column endpoints B hits with A ids. Experiment-id attempts are only
 * produced when aExperimentId is given (creating an A experiment needs a run-capable seed such as
 * flows/datasets/experiment-scope-seed.ts; this module never starts one).
 */
export function gridConfigAttempts(ids: Pick<AttemptIds, 'aDatasetId' | 'aColumnId' | 'bDatasetId' | 'bTemplateId' | 'aExperimentId'>): Attempt[] {
  const out: Attempt[] = [
    // ExperimentsTableSerializer.dataset_id/column_id are PrimaryKeyRelatedField over the caller's scoped
    // querysets (serializers/experiments.py:202-233), so a foreign pk fails validation: validated_request
    // answers bad_request 400 (tfc/utils/api_contracts.py:~497-500). ExperimentsTableView.post then never
    // creates anything (views/experiments.py:836-852 OLDER_CREATE_REFUSAL).
    { label: 'B creates legacy experiment on A dataset and column', method: 'POST', path: '/model-hub/experiments/',
      data: { name: 'e2e-l3-exp', dataset_id: ids.aDatasetId, column_id: ids.aColumnId }, expected: [400],
      source: 'serializers/experiments.py:199-233 scoped PrimaryKeyRelatedField -> validated_request 400 (views/experiments.py:836-852)' },
    { label: 'B changes A column type', method: 'PUT', path: `/model-hub/develops/${ids.aDatasetId}/update_column_type/${ids.aColumnId}/`,
      data: { new_column_type: 'text', preview: true, force_update: false }, expected: [404],
      source: 'UpdateColumnTypeView.put develop_dataset.py:7340, DatasetUpdateColumnTypeRequestSerializer contracts.py:3806, dataset lookup :7358 -> 404' },
    { label: 'B changes A column type through its own dataset', method: 'PUT', path: `/model-hub/develops/${ids.bDatasetId}/update_column_type/${ids.aColumnId}/`,
      data: { new_column_type: 'text', preview: true, force_update: false }, expected: [404],
      source: 'develop_dataset.py:7361 get_object_or_404(Column, id=column_id, dataset=dataset) mismatched parent' },
    { label: 'B deletes A column', method: 'DELETE', path: `/model-hub/develops/${ids.aDatasetId}/delete_column/${ids.aColumnId}/`,
      expected: [404], source: 'DeleteColumnView.delete develop_dataset.py:5552, dataset lookup :5560 -> 404' },
    { label: 'B deletes A column through its own dataset', method: 'DELETE', path: `/model-hub/develops/${ids.bDatasetId}/delete_column/${ids.aColumnId}/`,
      expected: [404], source: 'develop_dataset.py:5563 get_object_or_404(Column, id=column_id, dataset=dataset)' },
    { label: 'B adds empty columns to A dataset', method: 'POST', path: `/model-hub/develops/${ids.aDatasetId}/add_empty_columns/`,
      data: { num_cols: 1 }, expected: [404],
      source: 'AddEmptyColumnsView.post develop_dataset.py:5128, DatasetAddEmptyColumnsRequestSerializer contracts.py:3607, dataset lookup :5144 -> 404' },
    { label: 'B reads A column configuration', method: 'GET', path: `/model-hub/column-config/${ids.aColumnId}/`,
      expected: [404], source: 'ColumnConfigView.get develop_dataset.py:2015-2023 get_object_or_404 over _request_column_queryset (:451-458, org-scoped)' },
  ];
  if (ids.aExperimentId) {
    const e = ids.aExperimentId;
    out.push(
      { label: 'B adds an eval to A experiment', method: 'POST', path: `/model-hub/experiments/${e}/add-eval/`,
        data: bind('l3-exp-eval', ids.bTemplateId), expected: [404],
        source: 'AddExperimentEvalView.post views/experiments.py:3797 (UserEvalMutationRequestSerializer, reject_unknown_fields), experiment lookup -> :3828 404' },
      { label: 'B deletes A experiment', method: 'DELETE', path: '/model-hub/experiments/delete/',
        data: { experiment_ids: [e] }, expected: [404],
        source: 'ExperimentDeleteView.delete views/experiments.py:4156, scoped queryset empty -> :4176 "No experiments found"' },
      { label: 'B re-runs A experiment', method: 'POST', path: '/model-hub/experiments/re-run/',
        data: { experiment_ids: [e] }, expected: [404],
        source: 'ExperimentRerunView.post views/experiments.py:4192, missing ids -> :4223 404 before any workflow start' });
  }
  return out;
}

export const isExpectedRefusal = (attempt: Attempt, status: number | null) =>
  status !== null && attempt.expected.includes(status);

/** An attachment-safe view: every UUID in path and body becomes its sha256 fingerprint. */
export function redactAttempt(attempt: Attempt) {
  const scrub = (text: string) => text.replace(UUID_G, id => fingerprint(id.toLowerCase()));
  return {
    label: attempt.label, method: attempt.method, path: scrub(attempt.path),
    data: attempt.data === undefined ? undefined : JSON.parse(scrub(JSON.stringify(attempt.data))),
    expected: attempt.expected, source: attempt.source,
  };
}
