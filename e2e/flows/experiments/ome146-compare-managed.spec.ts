import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { setTimeout as pause } from 'node:timers/promises';
import type { BrowserContext, Page, Request } from '@playwright/test';
import { ApiError } from '../../lib/api-client';
import { E2E } from '../../lib/env';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import type { TestActor } from '../../lib/provisioning';
import { POLL, type StateProbe } from '../../lib/state-probe';
import { MockUpstream } from '../../lib/upstream';

// Seed wires: row-runs-tab.spec.ts, run-control-seed.ts, pairwise-judge-fixture.ts,
// and the OME-146 r9 F1 managed seed receipts (docs/qa/ome146-walk-r9f1/walk.md).
const EXPERIMENTS = '/model-hub/experiments/v2/';
const TEMPLATES = '/model-hub/eval-templates/create-v2/';
const IMMUTABLE_409 = 'Immutable run evidence is incomplete or incompatible with analysis.';
// OME-146 design spec §3(a) and §3(h); used for evidence capture, not assertions.
const INLINE = "Analysis isn't available for these runs: their recorded evidence is incomplete.";
const VALIDATOR = /expected a uuid|must contain uuids|must be (?:a|a valid) uuid|no more than 36 characters/i;
const UUID = /\b[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\b/i;
// README Writing a flow; default app retry delay starts at 1 s, so wait at
// least 1.7 s after last tracked activity (including failure) per phase.
const UI_READY = 60_000;
const QUIET_MS = 1_700;
const OBSERVE_MAX = 8_000;
const VIEWPORTS = [
  { width: 1440, height: 900, theme: 'light' }, { width: 390, height: 844, theme: 'light' },
  { width: 360, height: 780, theme: 'light' }, { width: 1440, height: 900, theme: 'dark' },
  { width: 768, height: 1024, theme: 'light' },
] as const;

type Viewport = (typeof VIEWPORTS)[number];
type Tab = 'data' | 'summary';
type Envelope<T> = { result: T };
type Run = { run_id: string; experiment_id: string; dataset_version_id: string; status: string };
type Detail = { status: string; opens_in_full_results: boolean; runs: Run[] | null };
type Dataset = { dataset: string; col: string; sourceRow: string };
type Pair = { dataset: string; runs: [string, string]; row?: string };
type ApiReceipt = { path: string; query: Record<string, string>; status: number; body?: unknown };
type Seed = {
  organizationId: string; workspaceId: string;
  classic: Pair; mixed: Pair; 'no-example': Pair; incomplete?: Pair;
  identities: Record<string, unknown>; preflight: { noExample?: ApiReceipt; incomplete: ApiReceipt[] };
  issues: string[];
};
type Kind = 'classic' | 'mixed' | 'no-example' | 'incomplete' | 'unrelated-409';

const datasetPath = (id: string, suffix: string) => `/model-hub/datasets/${id}/${suffix}/`;
const developPath = (id: string, suffix: string) => `/model-hub/develops/${id}/${suffix}/`;
const seedScope = (actor: TestActor, dataset: string) => [dataset, actor.organizationId, actor.workspaceId];
const shortError = (error: unknown) => error instanceof Error ? error.message.split('\n')[0] : String(error);

async function scopedRows(actor: TestActor, probe: StateProbe, dataset: string) {
  return probe.pg<{ id: string }>(`SELECT r.id FROM model_hub_row r
    JOIN model_hub_dataset d ON d.id=r.dataset_id
    WHERE d.id=$1 AND d.organization_id=$2 AND d.workspace_id=$3 AND NOT d.deleted AND NOT r.deleted
    ORDER BY r."order", r.id`, seedScope(actor, dataset));
}

async function makeDataset(actor: TestActor, probe: StateProbe, name: string): Promise<Dataset> {
  const created = await actor.api.post<Envelope<{ dataset_id: string }>>('/model-hub/develops/create-dataset-manually/',
    { dataset_name: name, number_of_rows: 1, number_of_columns: 1 });
  const dataset = created.result.dataset_id;
  const rows = await scopedRows(actor, probe, dataset);
  const cols = await probe.pg<{ id: string }>(`SELECT c.id FROM model_hub_column c
    JOIN model_hub_dataset d ON d.id=c.dataset_id
    WHERE d.id=$1 AND d.organization_id=$2 AND d.workspace_id=$3 AND NOT d.deleted AND NOT c.deleted`,
  seedScope(actor, dataset));
  expect(rows).toHaveLength(1);
  expect(cols).toHaveLength(1);
  const sourceRow = rows[0].id;
  const col = cols[0].id;
  await actor.api.post(developPath(dataset, 'update_cell_value'),
    { row_id: sourceRow, column_id: col, new_value: `Input for ${name}` });
  return { dataset, col, sourceRow };
}

async function experiment(actor: TestActor, body: Record<string, unknown>) {
  const created = await actor.api.post<Envelope<string>>(EXPERIMENTS, body);
  const id = /experiment_id=([\da-f-]{36})/i.exec(created.result)?.[1];
  expect(id, created.result).toMatch(UUID);
  return id!;
}

async function getDetail(actor: TestActor, id: string) {
  return (await actor.api.get<Envelope<Detail>>(`${EXPERIMENTS}${id}/`)).result;
}

async function classicPair(actor: TestActor, ds: Dataset, prefix: string, model: string, codeEval: string): Promise<Pair> {
  const ids = await Promise.all(['one', 'two'].map(label => {
    const name = `${prefix}-${label}`;
    return experiment(actor, {
      name, dataset_id: ds.dataset, column_id: ds.col, experiment_type: 'tts',
      prompt_config: [{ name, model, messages: [{ role: 'user', content: [{ type: 'text', text: 'Read the input.' }] }] }],
      user_eval_metrics: [{ template_id: codeEval, name, config: { mapping: { output: ds.col } } }],
    });
  }));
  await expect.poll(async () => {
    const details = await Promise.all(ids.map(id => getDetail(actor, id)));
    return details.map(d => d.status);
  }, POLL.ASYNC_JOB).toEqual(ids.map(() => expect.stringMatching(/^(Completed|Failed|Error|Cancelled)$/i)));
  for (const id of ids) {
    const detail = await getDetail(actor, id);
    expect(detail.opens_in_full_results, id).toBe(false);
    expect(detail.runs ?? [], id).toHaveLength(0);
  }
  return { dataset: ds.dataset, runs: [`legacy:${ids[0]}`, `legacy:${ids[1]}`] };
}

async function makeBinding(actor: TestActor, name: string, model: string, marker: string) {
  const template = await actor.api.post<Envelope<{ id: string }>>(TEMPLATES, {
    name, model, eval_type: 'llm', output_type: 'pass_fail', pass_threshold: 0.5,
    instructions: `${marker}: assess {{output}}.`, check_internet: false, error_localizer_enabled: false,
  });
  const template_id = template.result.id;
  const versions = await actor.api.get<Envelope<{ versions: { id: string; version_number: number }[] }>>(
    `/model-hub/eval-templates/${template_id}/versions/`);
  expect(versions.result.versions.map(v => v.version_number)).toEqual([1]);
  const version = versions.result.versions[0];
  // Experiment submission stores the version label in config, not the UUID.
  // The source binding must match it exactly for both runs to share this metric.
  return { name, model, template_id, pinned_version_id: version.id,
    config: { mapping: { output: 'output' }, reason_column: true, version_pin: `v${version.version_number}` } };
}

type Binding = Awaited<ReturnType<typeof makeBinding>>;

async function nativeRun(actor: TestActor, probe: StateProbe, ds: Dataset, name: string, binding: Binding,
  version?: string) {
  const { model } = binding;
  const temperature = 0;
  const max_tokens = 128;
  const messages = [{ role: 'user', content: [{ type: 'text', text: `Return the marker ${name}.` }] }];
  const prompt = await actor.api.post<Envelope<{ id: string }>>('/model-hub/prompt-templates/create-draft/', {
    name, is_draft: false, variable_names: {}, prompt_config: [{ messages,
      configuration: { model, model_detail: { value: model }, temperature, max_tokens } }],
  });
  const prompt_id = prompt.result.id;
  const versions = await probe.pg<{ id: string }>(`SELECT v.id FROM model_hub_promptversion v
    JOIN model_hub_prompttemplate p ON p.id=v.original_template_id
    WHERE p.id=$1 AND p.organization_id=$2 AND p.workspace_id=$3 AND v.template_version='v1' AND NOT v.deleted AND NOT v.is_draft`,
  [prompt_id, actor.organizationId, actor.workspaceId]);
  expect(versions).toHaveLength(1);
  const prompt_version = versions[0].id;
  const id = await experiment(actor, {
    name, dataset_id: ds.dataset, experiment_type: 'llm',
    ...(version ? { dataset_version_id: version } : {}),
    prompt_config: [{ name, prompt_id, prompt_version, model, model_params: { temperature, max_tokens } }],
    user_eval_metrics: [binding],
  });
  const nativeReady = { ...POLL.EVAL_RESULT, timeout: POLL.EVAL_RESULT.timeout + POLL.ASYNC_JOB.timeout };
  await expect.poll(async () => (await getDetail(actor, id)).runs?.map(r => r.status), nativeReady).toEqual(['completed']);
  const detail = await getDetail(actor, id);
  const run = detail.runs![0];
  expect(detail.opens_in_full_results, id).toBe(true);
  expect(run.run_id).toMatch(UUID);
  expect(run.dataset_version_id).toMatch(UUID);
  expect(run.experiment_id).toBe(id);
  if (version) expect(run.dataset_version_id).toBe(version);
  // Keep identities only: the detail also supplies non-ID comparison digests.
  return { run_id: run.run_id, experiment_id: run.experiment_id, dataset_version_id: run.dataset_version_id,
    status: run.status, prompt_id, prompt_version, name };
}

async function receipt(actor: TestActor, path: string, query: Record<string, string>, retainSuccess = false): Promise<ApiReceipt> {
  try {
    // These two read views return 200 on success; ApiClient exposes raw status/body on error.
    const body = await actor.api.get(path, query);
    return { path, query, status: 200, ...(retainSuccess ? { body } : {}) };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return { path, query, status: error.status, body: error.body };
  }
}

async function preflightIncomplete(actor: TestActor, pair: Pair, into: ApiReceipt[]) {
  const [a, b] = pair.runs;
  const results = datasetPath(pair.dataset, 'results');
  const analysis = datasetPath(pair.dataset, 'results/analysis');
  const pairedResults = await receipt(actor, results, { runs: `${a},${b}`, baseline: a });
  into.push(pairedResults);
  const singles = await Promise.all([a, b].map(run => receipt(actor, analysis,
    { runs: run, baseline: 'none', include: 'root_causes' })));
  into.push(...singles);
  const paired = await receipt(actor, analysis, { runs: `${a},${b}`, baseline: a, include: 'root_causes' }, true);
  // Always retain the actual paired body, including a 200 or the wrong 409.
  into.push(paired);
  expect(pairedResults.status, 'paired Results preflight').toBe(200);
  expect(singles.map(r => r.status), 'single-run root-causes preflights').toEqual([200, 200]);
  expect(paired.status, 'paired root-causes preflight').toBe(409);
  expect(paired.body, 'paired 409 body').toEqual(expect.objectContaining({ detail: IMMUTABLE_409 }));
}

async function seedData(actor: TestActor, probe: StateProbe, prefix: string, issues: string[]): Promise<Seed> {
  const mock = new MockUpstream();
  const marker = `${prefix}-verdict`;
  const model = `${prefix}-model`;
  await mock.registerReplyRules(prefix, [{ user_contains: marker,
    body: JSON.stringify({ result: 'Pass', explanation: `${prefix}: reviewed the generated answer` }) }]);
  // Same scoped, stack-local mock custom-model path as pairwise-judge-fixture.ts.
  // The product and comparison endpoints are real and no browser API is mocked.
  const localModel = await actor.api.post<Envelope<{ data: { id: string } }>>('/model-hub/custom_models/create/', {
    model_provider: 'openai', model_name: model, input_token_cost: 0, output_token_cost: 0,
    config_json: { key: 'ome146-local-mock-only', api_base: `${mock.baseUrl(prefix)}/v1` },
  });
  const code = await actor.api.post<Envelope<{ id: string }>>(TEMPLATES, {
    name: `${prefix}-classic-eval`, eval_type: 'code', code_language: 'python', output_type: 'pass_fail',
    code: 'def evaluate(output, **kwargs):\n    return bool(output)\n', pass_threshold: 0.5,
    check_internet: false, error_localizer_enabled: false,
  });
  const ds = await makeDataset(actor, probe, `${prefix}-classic`);
  const classic = await classicPair(actor, ds, `${prefix}-classic`, model, code.result.id);
  const mixedBinding = await makeBinding(actor, `${prefix}-mixed-eval`, model, marker);
  const mixedRun = await nativeRun(actor, probe, ds, `${prefix}-mixed-run`, mixedBinding);
  const catalog = await actor.api.get<Envelope<{ results: Run[] }>>(datasetPath(ds.dataset, 'runs'));
  expect(catalog.result.results.map(r => r.run_id)).toEqual([mixedRun.run_id]);
  const mixed: Pair = { dataset: ds.dataset, runs: [classic.runs[0], mixedRun.run_id] };

  const empty = await makeDataset(actor, probe, `${prefix}-no-example`);
  const noExample = await classicPair(actor, empty, `${prefix}-no-example`, model, code.result.id);
  await actor.api.post(developPath(empty.dataset, 'add_empty_rows'), { num_rows: 1 });
  const rows = await scopedRows(actor, probe, empty.dataset);
  expect(rows).toHaveLength(2);
  expect(rows[0].id).toBe(empty.sourceRow);
  noExample.row = rows[1].id;
  const noExampleReceipt = await receipt(actor, datasetPath(empty.dataset, 'task-compare'),
    { runs: noExample.runs.join(','), row: noExample.row });
  expect(noExampleReceipt.status).toBe(404);
  expect(noExampleReceipt.body).toEqual(expect.objectContaining({ detail: 'Row not found' }));

  const seeded: Seed = { organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    classic, mixed, 'no-example': noExample, preflight: { noExample: noExampleReceipt, incomplete: [] }, issues,
    identities: { localModel: localModel.result.data.id, classicDataset: ds, noExampleDataset: empty,
      codeEval: code.result.id, mixedBinding: mixedBinding.template_id, mixedRun } };
  try {
    const dsIncomplete = await makeDataset(actor, probe, `${prefix}-incomplete`);
    seeded.identities.incompleteDataset = dsIncomplete;
    const binding = await makeBinding(actor, `${prefix}-shared-eval`, model, marker);
    seeded.identities.incompleteBinding = { id: binding.template_id, version: binding.pinned_version_id };
    await actor.api.post(developPath(dsIncomplete.dataset, 'add_user_eval'), { ...binding, run: false });
    const a = await nativeRun(actor, probe, dsIncomplete, `${prefix}-incomplete-a`, binding);
    seeded.identities.incompleteA = a;
    const b = await nativeRun(actor, probe, dsIncomplete, `${prefix}-incomplete-b`, binding, a.dataset_version_id);
    seeded.identities.incompleteB = b;
    const pair: Pair = { dataset: dsIncomplete.dataset, runs: [a.run_id, b.run_id] };
    await preflightIncomplete(actor, pair, seeded.preflight.incomplete);
    seeded.incomplete = pair;
  } catch (error) {
    if (error instanceof ApiError) seeded.preflight.incomplete.push({ path: error.path, query: {},
      status: error.status, body: error.body });
    issues.push(`Incomplete-evidence seed did not qualify; browser arms skipped: ${shortError(error)}`);
  }
  return seeded;
}

function compareLink(pair: Pair, tab: Tab) {
  const params = new URLSearchParams({ runs: pair.runs.join(','), baseline: pair.runs[0], cand: pair.runs[1] });
  if (pair.row) params.set('row', pair.row);
  return `/dashboard/develop/${pair.dataset}/compare/${tab}?${params}`;
}

type Endpoint = 'results' | 'analysis' | 'taskCompare';
type Read = { endpoint: Endpoint; method: string; path: string; query: Record<string, string>; at: number;
  status?: number; failure?: string; settledAt?: number };

function observeReads(page: Page) {
  const requests = new Map<Request, Read>();
  const started = Date.now();
  let lastActivity = started;
  page.on('request', req => {
    const url = new URL(req.url());
    const method = req.method();
    const endpoint = url.pathname.endsWith('/task-compare/') ? 'taskCompare'
      : method !== 'GET' ? null : url.pathname.endsWith('/results/analysis/') ? 'analysis'
      : url.pathname.endsWith('/results/') ? 'results' : null;
    if (url.pathname.endsWith('/runs/') || endpoint) lastActivity = Date.now();
    if (!endpoint) return;
    requests.set(req, { endpoint, method, path: url.pathname, query: Object.fromEntries(url.searchParams),
      at: Date.now() - started });
  });
  page.on('response', res => {
    const read = requests.get(res.request());
    if (read) {
      lastActivity = Date.now();
      read.status = res.status();
      read.settledAt = lastActivity - started;
    }
    if (new URL(res.url()).pathname.endsWith('/runs/')) lastActivity = Date.now();
  });
  page.on('requestfailed', req => {
    const read = requests.get(req);
    if (!read) return;
    lastActivity = Date.now();
    read.failure = req.failure()?.errorText ?? 'unknown failure';
    read.settledAt = lastActivity - started;
  });
  const reads = () => [...requests.values()].map(read => ({ ...read }));
  return { reads, async settle() {
    const begin = Date.now();
    while (Date.now() - begin < OBSERVE_MAX) {
      if (Date.now() - Math.max(begin, lastActivity) >= QUIET_MS &&
        [...requests.values()].every(read => read.settledAt !== undefined)) return true;
      await pause(100);
    }
    return false;
  } };
}

function tally(reads: Read[]) {
  const counts = (set: Read[]) => ({ total: set.length,
    byStatus: set.reduce<Record<string, number>>((out, r) => {
      const key = r.status !== undefined ? String(r.status) : r.failure ? 'failed' : 'pending';
      out[key] = (out[key] ?? 0) + 1;
      return out;
    }, {}) });
  return {
    results: counts(reads.filter(r => r.endpoint === 'results')),
    analysis: counts(reads.filter(r => r.endpoint === 'analysis')),
    rootCauses: counts(reads.filter(r => r.endpoint === 'analysis' && r.query.include?.split(',').includes('root_causes'))),
    taskCompare: counts(reads.filter(r => r.endpoint === 'taskCompare')),
  };
}

async function observeDocument(page: Page, theme: string) {
  // settings-provider.jsx / theme/index.jsx; SnackbarProvider and ClampedMessage.jsx.
  await page.addInitScript(mode => {
    localStorage.setItem('settings', JSON.stringify({ themeMode: mode }));
    const seen = new WeakMap<Element, { text: string; atMs: number }>();
    const toasts: { text: string; atMs: number }[] = [];
    Object.assign(window, { ome146ToastMessages: toasts });
    const selector = '.notistack-SnackbarContainer #notistack-snackbar';
    const scan = (node: Node) => {
      if (!(node instanceof Element)) return;
      const messages = [...(node.matches(selector) ? [node] : []), ...node.querySelectorAll(selector)];
      for (const message of messages) {
        const clone = message.cloneNode(true) as Element;
        clone.querySelectorAll('button, [role="button"]').forEach(button => button.remove());
        const text = (clone.textContent ?? '').replace(/\s+/g, ' ').trim();
        if (!text) continue;
        const previous = seen.get(message);
        if (previous) previous.text = text;
        else {
          const entry = { text, atMs: Math.round(performance.now()) };
          seen.set(message, entry);
          toasts.push(entry);
        }
      }
    };
    new MutationObserver(records => {
      scan(document.documentElement);
      for (const record of records) for (const node of record.addedNodes) scan(node);
    }).observe(document, { childList: true, subtree: true, characterData: true });
  }, theme);
}

async function snapshot(page: Page, reads: Read[], quiet: boolean) {
  const dom = await page.evaluate(() => {
    const visible = (el: Element) => {
      const style = getComputedStyle(el);
      return !!el.getClientRects().length && style.visibility === 'visible' && style.display !== 'none';
    };
    const text = (el: Element) => ((el as HTMLElement).innerText ?? el.textContent ?? '').trim();
    const main = document.querySelector('main, [role="main"]') ?? document.body;
    const elements = (selector: string, parent: Element = main) => [...parent.querySelectorAll(selector)]
      .filter(el => visible(el) && !el.closest('.notistack-SnackbarContainer'));
    const texts = (selector: string, parent?: Element) => elements(selector, parent).map(text).filter(Boolean);
    const headings = texts('h1, h2, h3, h4, h5, h6, [role="heading"]');
    const actions = elements('button, a, [role="button"]').map(el => ({ text: text(el),
      enabled: !el.matches(':disabled, [aria-disabled="true"]') })).filter(action => action.text);
    const stateHeading = elements('h1, h2, h3, h4, h5, h6, [role="heading"]')
      .find(el => /available for classic|can.t be compared|unable to|couldn.t load|selection not supported/i.test(text(el)));
    const alertPanels = texts('[role="alert"]');
    const panels = stateHeading ? text(stateHeading.parentElement!) : alertPanels[0] ?? null;
    const backgrounds = [main, ...[document.body, document.documentElement].filter(el => el !== main)]
      .map(el => ({ element: el.tagName, color: getComputedStyle(el).backgroundColor }));
    const background = backgrounds.find(bg => !/^(transparent|rgba\(0, 0, 0, 0\))$/.test(bg.color))?.color;
    const rgb = background?.match(/\d+/g)?.slice(0, 3).map(Number);
    // Geometry for the walk (SPEC §3(a)/§3(h) layout rules): target sizes,
    // pointer hit tests at the centre, page X overflow and the toast stack's
    // position against the heading row.
    const box = (el: Element | null | undefined) => {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      const hit = document.elementFromPoint(cx, cy);
      return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height),
        bottom: Math.round(r.bottom), hitsSelf: !!hit && (hit === el || el.contains(hit)),
        hitBy: hit && !(hit === el || el.contains(hit)) ? (hit.closest('[class]')?.className?.toString().slice(0, 60) ?? hit.tagName) : null };
    };
    const byText = (re: RegExp, sel = 'button, a, [role="button"]') => [...document.querySelectorAll(sel)]
      .find(el => visible(el) && re.test(text(el)));
    const scroller = document.scrollingElement ?? document.documentElement;
    const toastBoxes = [...document.querySelectorAll('.notistack-SnackbarContainer .notistack-MuiContent, .notistack-SnackbarContainer [role="alert"]')]
      .filter(visible).map(el => box(el));
    const inlineEl = [...document.querySelectorAll('[data-testid="compare-analysis-incomplete"], [role="status"]')]
      .find(el => visible(el) && /recorded evidence is incomplete/.test(text(el)));
    const drawerClose = [...document.querySelectorAll('[data-testid="result-drawer-overlay"] button, [data-fa-overlay-panel] button')]
      .find(el => visible(el) && /close/i.test(el.getAttribute('aria-label') ?? text(el)));
    const geometry = {
      pageOverflowX: scroller.scrollWidth - scroller.clientWidth,
      back: box(byText(/^Back$/)),
      title: box([...document.querySelectorAll('main *')].find(el => visible(el) && el.children.length === 0 && text(el) === 'Compare runs')),
      primary: box(byText(/^(Back to Experiments|Open run on its own|Retry(?:\s+R)?)$/i)),
      inline: box(inlineEl),
      drawerClose: box(drawerClose),
      drawerPanel: box(document.querySelector('[data-testid="result-drawer-overlay"]')),
      band: box(document.querySelector('[data-testid="compare-analysis-status"]')),
      toasts: toastBoxes,
    };
    return { geometry, title: document.title, headings, bodyText: text(main).slice(0, 8_000), paragraphs: texts('p'),
      statusTexts: texts('[role="status"]'), alertPanels,
      stateHeading: stateHeading ? text(stateHeading) : alertPanels[0]?.split('\n')[0] ?? null,
      statePanelText: panels, primaryAction: actions.find(a =>
        /^(Back to Experiments|Open run on its own|Retry(?:\s+R)?)$/i.test(a.text)) ?? null,
      retryVisible: actions.some(a => /^Retry(?:\s|$)/i.test(a.text)), actions,
      htmlTheme: document.documentElement.dataset.theme ?? null, backgrounds, effectiveBackground: background ?? null,
      darkBackground: rgb ? rgb.every(v => v < 96) : null,
      toasts: (window as unknown as { ome146ToastMessages?: { text: string; atMs: number }[] }).ome146ToastMessages ?? [],
    };
  });
  const inlineVisibleCount = await page.getByText(INLINE, { exact: true }).filter({ visible: true }).count();
  const drawerVisible = await page.getByTestId('result-drawer-overlay').isVisible();
  return { url: page.url(), quiet, counts: tally(reads), inlineVisibleCount, inlineVisible: inlineVisibleCount > 0,
    drawerVisible, ...dom, toasts: dom.toasts.map(toast => ({ ...toast, uuid: UUID.test(toast.text),
      legacyToken: /\blegacy:/i.test(toast.text), validatorPhrase: VALIDATOR.test(toast.text) })) };
}

type Snapshot = Awaited<ReturnType<typeof snapshot>>;
type ArmFacts = { kind: Kind; tab: Tab; viewport: Viewport; inputUrl: string; ready: boolean;
  initial?: Snapshot; afterRow?: Snapshot; afterFocusReconnect?: Snapshot;
  screenshots: string[]; observations: string[]; requests: Read[] };

async function observeArm(context: BrowserContext, kind: Kind, tab: Tab, pair: Pair, viewport: Viewport,
  out: string): Promise<ArmFacts> {
  const page = await context.newPage();
  const trace = observeReads(page);
  const { width, height, theme } = viewport;
  const facts: ArmFacts = { kind, tab, viewport, inputUrl: compareLink(pair, tab), ready: false,
    screenshots: [], observations: [], requests: [] };
  const capture = async (label: string) => {
    const path = join(out, `${label}-${tab}-${width}-${theme}.png`);
    try {
      await page.screenshot({ path, fullPage: false, animations: 'disabled', timeout: 5_000 });
      facts.screenshots.push(path);
    } catch (error) { facts.observations.push(`Screenshot: ${shortError(error)}`); }
  };
  const record = async () => {
    const quiet = await trace.settle();
    return snapshot(page, trace.reads(), quiet);
  };
  try {
    await page.setViewportSize({ width, height });
    await observeDocument(page, theme);
    if (kind === 'unrelated-409') {
      await page.route(/\/results\/analysis\/\?.*include=root_causes/, route => route.fulfill({
        status: 409, contentType: 'application/json',
        body: JSON.stringify({ status: false, result: 'These runs share no evaluator.', message: 'These runs share no evaluator.' }),
      }));
    }
    await page.goto(facts.inputUrl, { waitUntil: 'domcontentloaded', timeout: UI_READY });
    // Blocked pages deliberately replace the tablist. Compare runs is chrome
    // shared by both builds; missing chrome is an observation, not a failure.
    try {
      await page.getByText('Compare runs', { exact: true }).filter({ visible: true }).first()
        .waitFor({ timeout: UI_READY });
      facts.ready = true;
    } catch (error) { facts.observations.push(`Compare chrome: ${shortError(error)}`); }
    facts.initial = await record();
    if (facts.initial.htmlTheme !== theme || facts.initial.darkBackground !== (theme === 'dark'))
      facts.observations.push(`Theme requested ${theme}; got ${facts.initial.htmlTheme}, background ${facts.initial.effectiveBackground}`);
    if (kind === 'incomplete' && tab === 'data') {
      await capture(kind);
      // ResultsGrid opens the drawer on a non-selection gridcell click.
      const cell = page.locator('.ag-center-cols-container .ag-row[row-index="0"]')
        .getByRole('gridcell').filter({ visible: true }).first();
      try { await cell.click({ timeout: 4_000 }); }
      catch (error) { facts.observations.push(`Open first row: ${shortError(error)}`); }
      facts.afterRow = await record();
      await capture('incomplete-drawer');
    }
    await page.evaluate(() => {
      window.dispatchEvent(new Event('focus'));
      document.dispatchEvent(new Event('visibilitychange', { bubbles: true }));
    });
    await context.setOffline(true);
    await pause(150);
    await context.setOffline(false);
    facts.afterFocusReconnect = await record();
    if (kind !== 'incomplete' || tab !== 'data') await capture(kind);
    if (kind !== 'incomplete' && kind !== 'unrelated-409') {
      // Keyboard focus on the blocked state's primary action is visible.
      try {
        const action = page.getByRole('link', { name: /^(Back to Experiments|Open run on its own)$/ })
          .or(page.getByRole('button', { name: /^(Back to Experiments|Open run on its own)$/ })).first();
        await action.focus({ timeout: 3_000 });
        await page.keyboard.press('Shift+Tab');
        await page.keyboard.press('Tab');
        const ring = await action.evaluate(el => {
          const st = getComputedStyle(el);
          return { focused: document.activeElement === el, focusVisible: el.matches(':focus-visible'),
            outline: `${st.outlineStyle} ${st.outlineWidth} ${st.outlineColor}`, boxShadow: st.boxShadow,
            color: st.color, background: st.backgroundColor };
        });
        facts.observations.push(`focus ${JSON.stringify(ring)}`);
      } catch (error) { facts.observations.push(`Focus check: ${shortError(error)}`); }
    }
  } catch (error) {
    facts.observations.push(shortError(error));
    if (!facts.screenshots.length) await capture(kind);
  } finally {
    facts.requests = trace.reads();
    await context.setOffline(false);
    await page.close();
  }
  return facts;
}

// Keep Chromium off external networks without Playwright routing, which
// disables the HTTP cache and reloads the entire app bundle on every fresh page.
// Inference still uses the stack-local mock model behind the real backend.
test.use({ launchOptions: { args: [
  '--proxy-server=http://127.0.0.1:9', '--proxy-bypass-list=localhost;127.0.0.1;[::1]',
] } });

test('EXP-E2E-014: record Compare runs states for Classic and incomplete evidence links', {
  tag: ['@flow', '@experiments-serial'],
  annotation: flowAnnotation({
    id: 'EXP-E2E-014', area: 'experiments',
    userGoal: 'Understand why a saved comparison cannot be analyzed and whether its recorded rows are still usable',
    steps: ['open saved Classic, mixed and missing-example Data and Summary links at desktop and phone sizes',
      'record the page, notifications and network reads before and after focus and reconnect',
      'open a recorded row from the incomplete-evidence comparison and record whether analysis gets requested again'],
    backendChecks: ['API and ASYNC_JOB: each selected Classic experiment is terminal, with no canonical run',
      'API and EVAL_RESULT + ASYNC_JOB: the mixed selection contains a completed canonical run from the same dataset catalog',
      'API: the source row created after the Classic runs cannot be joined by task-compare (404)',
      'API: the incomplete-evidence arm runs only after paired Results and both single analyses succeed, and the paired root-causes read returns the exact immutable-evidence 409'],
  }),
}, async ({ context, actor, probe }, testInfo) => {
  test.setTimeout(3_000_000); // Seed: 2×60 s + 3×150 s + API overhead; 38 browser arms × 60 s plus headroom.
  for (const url of [E2E.appUrl, E2E.apiUrl, E2E.mockLlmUrl]) {
    expect(new URL(url).hostname, 'managed local stack only').toBe('localhost');
  }
  const out = process.env.OME146_OUT ?? '/tmp/o146/managed-base';
  const seedOutput = '/tmp/o146/managed-seed.json';
  const factsFile = join(out, 'facts.json');
  mkdirSync(out, { recursive: true });
  mkdirSync('/tmp/o146', { recursive: true });
  const facts: ArmFacts[] = [];
  writeFileSync(factsFile, '[]\n');
  const issues: string[] = [];
  let seed: Seed | undefined;
  const reuse = process.env.OME146_SEED_FILE;
  if (reuse && existsSync(reuse)) {
    const saved = JSON.parse(readFileSync(reuse, 'utf8')) as Seed;
    if (saved.organizationId === actor.organizationId && saved.workspaceId === actor.workspaceId) {
      seed = saved;
      if (seed.incomplete) {
        seed.preflight.incomplete = [];
        try { await preflightIncomplete(actor, seed.incomplete, seed.preflight.incomplete); }
        catch (error) {
          seed.issues.push(`Reused incomplete pair did not qualify: ${shortError(error)}`);
          delete seed.incomplete;
        }
      }
    } else issues.push('Seed file belongs to a different org/workspace; this run provisions a new actor and re-seeds.');
  }
  seed ??= await test.step('Seed and preflight through the actor API', () =>
    seedData(actor, probe, `e2e-exp014-${testInfo.workerIndex}-${Date.now().toString(36)}`, issues));
  const seedText = `${JSON.stringify(seed, null, 2)}\n`;
  writeFileSync(seedOutput, seedText);
  writeFileSync(join(out, 'seed.json'), seedText);
  await testInfo.attach('ome146-seeded-ids-and-preflights', { contentType: 'application/json', body: seedText });
  // a2 (mocked network on the real app): an unrelated 409 from the Data
  // root-causes read keeps its ordinary toast; record where the toast sits
  // against Back and the title at phone widths, and the focus ring on the
  // blocked shell's primary action.
  if (seed.incomplete && (!process.env.OME146_ONLY || process.env.OME146_ONLY.includes('unrelated-409'))) {
    for (const viewport of VIEWPORTS.filter(v => v.width < 600)) {
      const arm = await test.step(`unrelated-409 / data / ${viewport.width}`, () =>
        observeArm(context, 'unrelated-409', 'data', seed!.incomplete!, viewport, out));
      facts.push(arm);
      writeFileSync(factsFile, `${JSON.stringify(facts, null, 2)}\n`);
    }
  }
  // OME146_ONLY=incomplete (comma list) narrows a rerun to some kinds.
  const only = (process.env.OME146_ONLY ?? '').split(',').filter(Boolean);
  for (const kind of ['classic', 'mixed', 'no-example', 'incomplete'] as const) {
    const pair = seed[kind];
    if (!pair || (only.length && !only.includes(kind))) continue;
    for (const tab of ['data', 'summary'] as const) {
      for (const viewport of VIEWPORTS) {
        if (kind === 'incomplete' && viewport.width === 768) continue;
        const arm = await test.step(`${kind} / ${tab} / ${viewport.width} ${viewport.theme}`, () =>
          observeArm(context, kind, tab, pair, viewport, out));
        facts.push(arm);
        writeFileSync(factsFile, `${JSON.stringify(facts, null, 2)}\n`);
      }
    }
  }
});
