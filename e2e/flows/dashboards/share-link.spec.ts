import { randomUUID } from 'node:crypto';
import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';

// The owner is the lib/page-sign-in worker actor: the dashboard is seeded through its API client, then
// the owner signs in on the sign-in page and reaches the dashboard through the sidebar and the
// dashboards list, as a customer does. The viewer is a second browser context with no init script,
// cookies or storage: someone who is not signed in. Nothing is stubbed: the flow drives the real share
// dialog, resolver, access rules and narrowed serializer.

// One browser action's first paint: SPA boot, the dashboard detail, one dialog read or write.
const UI_READY = 60_000;
// A toast from the global query error handler lands within a moment of a failed read; long enough to
// have seen one if it was coming. Copied from flows/error-feed/shared-issue.spec.ts (ERR-E2E-005).
const TOAST_SETTLE = 2_000;
// One toast element. Every toast is StyledNotistack, styled(MaterialDesignContent) with the product's own
// CSS on &.notistack-MuiContent (frontend/src/components/snackbar/styles.js:18-22), and every variant
// renders through ClampedContent (frontend/src/components/snackbar/snackbar-provider.jsx:58-64).
const TOAST = '.notistack-MuiContent';
// frontend/src/utils/axios.js endpoints.dashboard (list, create, query): the signed-in dashboard API.
const DASHBOARD_API = '/tracer/dashboard/';
// frontend/src/utils/axios.js endpoints.sharedLinks.list/create/update; the dialog's reads and writes.
const SHARED_LINKS = '/tracer/shared-links/';
// frontend/src/utils/axios.js endpoints.sharedLinks.resolve; futureagi/tracer/urls.py resolve_shared_link.
const resolvePath = (token: string) => `/tracer/shared/${token}/`;
// futureagi/tracer/views/shared_link.py _check_shared_link_access: a restricted link with no session.
const SIGN_IN_MESSAGE = 'Authentication required to access this link';
// futureagi/tfc/utils/api_errors.py build_error_envelope for a 401 with a string message; ERR-E2E-005
// captured the same body (flows/error-feed/shared-issue.spec.ts).
const UNAUTHENTICATED_BODY = { status: false, type: 'authentication_error', code: 'not_authenticated',
  detail: SIGN_IN_MESSAGE, message: SIGN_IN_MESSAGE, error: SIGN_IN_MESSAGE, result: SIGN_IN_MESSAGE };
// frontend/src/pages/shared/SharedView.jsx SHARED_LINK_ERROR_COPY[401].
const SIGN_IN_COPY = 'Sign in with an account that has access to view this.';
// The narrowed public payload, sorted: futureagi/tracer/views/shared_link.py resolve_shared_link and
// _serialize_shared_dashboard / _serialize_shared_dashboard_widget / _serialize_shared_dashboard_metric;
// the same sets futureagi/tracer/tests/test_shared_link_resolve.py pins (SHARED_*_KEYS and
// _assert_shared_dashboard_keys).
const ENVELOPE_KEYS = ['access_type', 'data', 'resource_id', 'resource_type'];
const DASHBOARD_KEYS = ['description', 'name', 'widget_count', 'widgets'];
const WIDGET_KEYS = ['chart_config', 'description', 'height', 'id', 'name', 'query_config', 'width'];
const CHART_CONFIG_KEYS = ['chart_type'];
const QUERY_CONFIG_KEYS = ['metrics', 'time_range'];
const TIME_RANGE_KEYS = ['preset'];
const METRIC_KEYS = ['aggregation', 'display_name'];
const UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;

type LinkDetail = { id: string; token: string };
type Write = { method: string; path: string; body: unknown };
type SharedWidget = { id: string; name: string; description: string; width: number; height: number;
  chart_config: { chart_type: string };
  query_config: { metrics: { display_name: string; aggregation: string }[]; time_range: { preset: string } } };
type Resolved = { resource_type: string; resource_id: string; access_type: string;
  data: { name: string; description: string; widget_count: number; widgets: SharedWidget[] } };
type DashboardRow = { name: string; description: string; workspace_id: string; created_by_id: string; updated_by_id: string };
type WidgetRow = { id: string; name: string; description: string; position: number; width: number; height: number;
  chart_config: { chart_type: string }; query_config: { time_range: { preset: string } } };

const bodyOf = (raw: string | null): unknown => {
  if (raw === null) return null;
  try { return JSON.parse(raw); } catch { return raw; }
};

test('DASH-E2E-020: a dashboard owner shares a public link from the Share dialog, a signed-out viewer reads it, and Restricted leaves only the sign-in screen', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DASH-E2E-020', area: 'dashboards',
    userGoal: "A dashboard owner uses the dashboard's Share button to make a public link that someone who is not signed in can open and read but cannot change or query, and once the owner switches the link to Restricted, that person sees only the sign-in screen.",
    steps: [
      "As the owner, seed through the public API: a dashboard with a minted name and description; two widgets with minted names, metric labels, one widget description, layouts and presets; a decoy project id in widget 0's saved query",
      'As the owner, sign in on the sign-in page',
      'Open Dashboards from the sidebar, click the dashboard in the list, and click Share dashboard',
      'The Share dialog makes the link, with Restricted selected. Choose Anyone with the link',
      'Click Copy',
      'In a separate browser with no session, open the copied link',
      'Read the page: the title, the description, "2 widgets", "View only", the widget names in order and the metric labels. See no edit or refresh control',
      'As the owner, close the dialog, click Share dashboard again and choose Restricted',
      'In the signed-out browser, reload the link',
      `See "Sign in required", its fixed copy and a "Sign in to continue" link, with none of the dashboard's names on the page`,
    ],
    backendChecks: [
      'opening Share on the dashboard sends exactly one POST /tracer/shared-links/ with {resource_type: dashboard, resource_id: the dashboard, access_type: restricted} and gets 201; choosing Anyone with the link sends exactly one PATCH /tracer/shared-links/<link>/ with {access_type: public} and gets 200; the dialog shows, and Copy puts on the clipboard, <app origin>/shared/<token> for the created token',
      "the link is one PG tracer_sharedlink row for the dashboard: the created id and token, resource_type dashboard, access_type public, active, no expiry, not deleted, created by the owner in the owner's organization and workspace, with no tracer_sharedlinkaccess rows",
      "the signed-out page's own resolve, GET /tracer/shared/<token>/ sent with no Authorization header, returns 200 and exactly {resource_type, resource_id, access_type, data}; data is exactly {name, description, widget_count, widgets}; each widget is exactly {id, name, description, width, height, chart_config, query_config}; chart_config is exactly {chart_type}; query_config is exactly {metrics, time_range}; time_range is exactly {preset}; each metric is exactly {display_name, aggregation}; and the body equals the value built from the PG tracer_dashboard and tracer_dashboardwidget rows, with widgets in position order",
      "that body names no author, workspace, organization, project or link: the set of UUID-shaped strings in its raw text is exactly the dashboard id (resource_id) and the two widget ids, although PG holds the owner's user id and workspace on the dashboard and a project id in widget 0's query_config",
      'the signed-out page sends no request to the signed-in dashboard API (/tracer/dashboard/), where widget queries run',
      'the page shows the minted title and description, 2 widgets and View only, the widget names exactly [w0, w1] in order, the metric labels exactly [count m0, count m1, count trace_count] in order, no dashboard id, and no Share dashboard, Dashboard options, Refresh or Copy ID control',
      'reopening Share sends no second POST and shows the same link as Anyone with the link; choosing Restricted sends exactly one PATCH {access_type: restricted} and gets 200; the same PG tracer_sharedlink row (same id and token) reads access_type restricted and is still the only row for the dashboard',
      'reloading the link signed out, the resolve returns 401 and its body is exactly {status: false, type: authentication_error, code: not_authenticated, detail, message, error, result}, the last four all the fixed message, so it carries no dashboard data; the page shows Sign in required, its fixed copy and a Sign in to continue link back to this URL, stays on /shared/<token>, shows no toast, and has zero elements containing the minted prefix',
    ],
  }),
}, async ({ page, context, browser, baseURL, actor, probe }, testInfo) => {
  test.setTimeout(840_000);
  // Seed 20 s + sign-in UI_READY 60 s + sidebar → list → dashboard 2 × UI_READY 120 s + A, B, C, D
  // 4 × (2 × UI_READY) 480 s + two PG reads 2 s + E (2 × UI_READY + TOAST_SETTLE) 122 s + headroom 36 s
  // = 840 s. Each browser stage is its own step, so a slow run fails on the stage that ran out, not on
  // this ceiling.
  const attach = (name: string, body: unknown) =>
    testInfo.attach(name, { contentType: 'application/json', body: JSON.stringify(body, null, 2) });
  const uiExpect = expect.configure({ timeout: UI_READY });

  const prefix = `e2e-dash20-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const dashboardName = `${prefix}-dashboard`;
  const description = `${prefix} shared read-only`;
  const w0 = `${prefix}-w0`, w1 = `${prefix}-w1`, d0 = `${prefix} first widget`;
  const m0 = `${prefix}-m0`, m1 = `${prefix}-m1`;
  // A minted id that names no project. Widget create stores it as posted (DashboardWidgetSerializer
  // validate_query_config returns the value; project_ids has no existence check), so it proves a stored
  // project id is not echoed. Widget 0's own read on the owner page fails its workspace scope check
  // (views/dashboard.py _materialize_dashboard_query_scope); nothing about that read is asserted.
  const decoyProjectId = randomUUID();
  // Wire bodies: futureagi/tracer/serializers/dashboard.py DashboardWidgetSerializer and
  // DashboardQuerySerializer; the system_metric/traces/count shape DASH-E2E-018 posts
  // (flows/dashboards/preset-burst-requests.spec.ts). 7D/30D are DASHBOARD_TIME_RANGE_PRESETS, line/bar
  // DASHBOARD_CHART_TYPES, count DASHBOARD_AGGREGATIONS (futureagi/tracer/constants/dashboard.py).
  const widgetBodies = [
    { name: w0, description: d0, position: 0, width: 6, height: 4,
      query_config: { workflow: 'observability', project_ids: [decoyProjectId], time_range: { preset: '7D' },
        granularity: 'day',
        metrics: [{ id: 'trace_count', name: 'trace_count', display_name: m0, type: 'system_metric',
          source: 'traces', aggregation: 'count' }] },
      chart_config: { chart_type: 'line' } },
    { name: w1, description: '', position: 1, width: 12, height: 3,
      query_config: { workflow: 'observability', time_range: { preset: '30D' }, granularity: 'day',
        metrics: [
          { id: 'span_count', name: 'span_count', display_name: m1, type: 'system_metric', source: 'traces', aggregation: 'count' },
          // No display_name on purpose: a system metric's shared label falls back to its name
          // (futureagi/tracer/views/shared_link.py _serialize_shared_dashboard_metric).
          { id: 'trace_count', name: 'trace_count', type: 'system_metric', source: 'traces', aggregation: 'count' },
        ] },
      chart_config: { chart_type: 'bar' } },
  ];
  // The shared labels the resolver builds from those metrics, per widget.
  const sharedLabels = [[m0], [m1, 'trace_count']];

  const { dashboardId, w0Id, w1Id, userId } = await test.step('seed: a dashboard and two widgets through the API', async () => {
    const dashboard = await actor.api.post<{ result: { id: string } }>(DASHBOARD_API, { name: dashboardName, description });
    const ids: string[] = [];
    for (const body of widgetBodies) {
      const widget = await actor.api.post<{ result: { id: string } }>(`${DASHBOARD_API}${dashboard.result.id}/widgets/`, body);
      ids.push(widget.result.id);
    }
    // TestActor carries no user id (lib/provisioning.ts); read it as flows/annotations/digest-email-links.spec.ts does.
    const users = await probe.pg<{ id: string }>('SELECT id FROM accounts_user WHERE email = $1', [actor.email]);
    expect(users).toHaveLength(1);
    return { dashboardId: dashboard.result.id, w0Id: ids[0], w1Id: ids[1], userId: users[0].id };
  });
  await attach('seeded-ids', { prefix, dashboardId, widgetIds: [w0Id, w1Id], decoyProjectId, userId,
    email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId });

  // Presence anchors for check 4: the author, the workspace and the decoy project id are stored for this
  // dashboard before the shared body is shown not to carry them.
  const dashboardRows = await probe.pg<DashboardRow>(
    'SELECT name, description, workspace_id, created_by_id, updated_by_id FROM tracer_dashboard WHERE id = $1', [dashboardId]);
  expect(dashboardRows).toEqual([{ name: dashboardName, description, workspace_id: actor.workspaceId,
    created_by_id: userId, updated_by_id: userId }]);
  const widgetRows = await probe.pg<WidgetRow>(
    'SELECT id, name, description, position, width, height, chart_config, query_config FROM tracer_dashboardwidget '
    + 'WHERE dashboard_id = $1 AND NOT deleted ORDER BY position, created_at', [dashboardId]);
  expect(widgetRows).toEqual(widgetBodies.map((body, i) => ({ id: [w0Id, w1Id][i], ...body })));

  // Every write the owner page sends to the shared-links API, in order. GETs are list reads (the dialog
  // reads on every open and after each write) and are not counted; OPTIONS is a CORS preflight.
  const writes: Write[] = [];
  page.on('request', req => {
    const path = new URL(req.url()).pathname;
    if (!path.startsWith(SHARED_LINKS) || ['GET', 'HEAD', 'OPTIONS'].includes(req.method())) return;
    writes.push({ method: req.method(), path, body: bodyOf(req.postData()) });
  });
  // frontend/src/components/share-dialog/useShareLink.js: the auto-create after a fresh empty read.
  const createWrite: Write = { method: 'POST', path: SHARED_LINKS,
    body: { resource_type: 'dashboard', resource_id: dashboardId, access_type: 'restricted' } };
  // frontend/src/components/share-dialog/useShareAccess.js changeMode; the id goes into the path
  // (frontend/src/api/shared-links.js useUpdateSharedLink).
  const patchWrite = (linkId: string, access_type: string): Write =>
    ({ method: 'PATCH', path: `${SHARED_LINKS}${linkId}/`, body: { access_type } });
  // frontend/src/api/shared-links.js useGetSharedLinks.
  const listRead = (r: Response) => {
    const url = new URL(r.url());
    return r.request().method() === 'GET' && url.pathname === SHARED_LINKS
      && url.searchParams.get('resource_type') === 'dashboard' && url.searchParams.get('resource_id') === dashboardId;
  };
  const patchOf = (linkId: string) => (r: Response) =>
    r.request().method() === 'PATCH' && new URL(r.url()).pathname === `${SHARED_LINKS}${linkId}/`;

  // frontend/src/sections/dashboards/DashboardDetailView.jsx: the Share button (aria-label) and the
  // inline-edit title, an h4. The breadcrumb repeats the name as plain text, so the title is the heading.
  const shareButton = page.getByRole('button', { name: 'Share dashboard', exact: true });
  // frontend/src/components/share-dialog/ShareDialog.jsx: an MUI Dialog; each access option is a
  // role="button" whose name is its label, then its description; aria-pressed only once the server confirms.
  const dialog = page.getByRole('dialog');
  const anyone = dialog.getByRole('button', { name: /Anyone with the link/ });
  const restricted = dialog.getByRole('button', { name: /Restricted/ });

  await context.grantPermissions(['clipboard-read', 'clipboard-write']);

  await test.step('UI: the owner signs in on the sign-in page', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('UI: Dashboards in the sidebar, then the dashboard from the list', async () => {
    // frontend/src/layouts/dashboard/config-navigation.jsx:276-280, the OBSERVE item, rendered as a
    // RouterLink with its title (frontend/src/components/nav-section/vertical/nav-item.jsx:196-211) inside
    // the sidebar's nav (nav-section-vertical.jsx:16); path frontend/src/routes/paths.js:154.
    await page.getByRole('navigation').getByRole('link', { name: 'Dashboards', exact: true }).click();
    await uiExpect(page).toHaveURL(exactPath('/dashboard/dashboards'));
    // frontend/src/sections/dashboards/DashboardsListView.jsx:573-608: each row is a clickable Stack with
    // no role; its name is the row's text, and a click on it reaches the row's navigate to the dashboard.
    const row = page.getByText(dashboardName, { exact: true });
    await uiExpect(row).toBeVisible();
    await row.click();
    await uiExpect(page).toHaveURL(exactPath(`/dashboard/dashboards/${dashboardId}`));
    await uiExpect(page.getByRole('heading', { name: dashboardName, exact: true })).toBeVisible();
  }, { timeout: UI_READY * 2 });

  let linkId = '', token = '', tokenUrl = '';
  await test.step('UI + API: opening Share creates one restricted link (check 1)', async () => {
    // Each wait is awaited with the action that triggers it, so a failure reports its own error and no
    // rejection is left unobserved.
    const [listed, create] = await Promise.all([
      page.waitForResponse(listRead, { timeout: UI_READY }),
      page.waitForResponse(r => r.request().method() === 'POST'
        && new URL(r.url()).pathname === SHARED_LINKS, { timeout: UI_READY }),
      shareButton.click(),
    ]);
    await uiExpect(dialog).toHaveCount(1);
    expect(listed.status()).toBe(200);
    expect(create.status()).toBe(201);
    const { result } = await create.json() as { result: LinkDetail };
    linkId = result.id;
    token = result.token;
    await attach('share-link', { linkId, token });
    expect(writes).toEqual([createWrite]);
    // useShareLink.js builds the link from the page's own origin and the token.
    tokenUrl = `${new URL(page.url()).origin}/shared/${token}`;
    const link = dialog.getByText(tokenUrl, { exact: true });
    await uiExpect(link).toBeVisible();
    // ShareDialog.jsx shows the whole link as text and gives it no title: the link names the share
    // token, and Session Replay copies an element's title into its click breadcrumbs.
    await uiExpect(link).not.toHaveAttribute('title');
    await uiExpect(restricted).toHaveAttribute('aria-pressed', 'true');
    await uiExpect(anyone).toHaveAttribute('aria-pressed', 'false');
  }, { timeout: UI_READY * 2 });

  let copiedLink = '';
  await test.step('UI + API: Anyone with the link sends one PATCH, and Copy copies the link (check 1)', async () => {
    // Until the link is ready the option has aria-disabled and no click handler, so an early click is dropped.
    await uiExpect(anyone).not.toHaveAttribute('aria-disabled', 'true');
    const [patched] = await Promise.all([
      page.waitForResponse(patchOf(linkId), { timeout: UI_READY }),
      anyone.click(),
    ]);
    expect(patched.status()).toBe(200);
    await uiExpect(anyone).toHaveAttribute('aria-pressed', 'true');
    await uiExpect(restricted).toHaveAttribute('aria-pressed', 'false');
    expect(writes).toEqual([createWrite, patchWrite(linkId, 'public')]);
    const copy = dialog.getByRole('button', { name: 'Copy', exact: true });
    await uiExpect(copy).toBeEnabled();
    await copy.click();
    // The TOAST locator's positive control: Copy raises "Link copied!" (frontend/src/components/share-dialog/
    // useCopyLink.js:44-47, autoHideDuration 1500 ms). A one-item array asserts exactly one TOAST element,
    // with that text, in one read.
    await uiExpect(page.locator(TOAST)).toHaveText(['Link copied!']);
    // Q8: the copied link is read from the clipboard itself, as SIM-E2E-043 does in CI
    // (flows/simulate/coding-agent-attempt.spec.ts), and the viewer opens exactly what was read. The
    // dialog's own text was checked against the same tokenUrl above. readText needs a focused
    // document: the viewer's browser does not exist yet, and the owner page is brought to the front.
    // A failed read returns its error as text, so the poll retries and a failure quotes it.
    await page.bringToFront();
    await expect.poll(async () => {
      // journey: a read-only evaluate in an assertion (clipboard contents).
      copiedLink = await page.evaluate(() => navigator.clipboard.readText().catch(e => `clipboard read failed: ${String(e)}`));
      return copiedLink;
    }, { timeout: UI_READY, message: 'Copy puts the share link on the clipboard' }).toBe(tokenUrl);
  }, { timeout: UI_READY * 2 });
  await attach('copied-link', { tokenUrl, copiedLink });

  // Q2: the browser, not actor.api, sends the create, so the row's workspace is the one the app's
  // workspace header names. Signed in on the page with no stored workspace, the app seeds it from
  // user-info's default_workspace_id (frontend/src/contexts/WorkspaceContext.jsx:202-214): the actor's
  // default workspace.
  const readLinkRows = () => probe.pg(
    'SELECT id, token, resource_type, resource_id, access_type, is_active, expires_at, deleted, created_by_id, '
    + 'organization_id, workspace_id FROM tracer_sharedlink WHERE resource_id = $1', [dashboardId]);
  const linkRow = (access_type: string) => ({ id: linkId, token, resource_type: 'dashboard', resource_id: dashboardId,
    access_type, is_active: true, expires_at: null, deleted: false, created_by_id: userId,
    organization_id: actor.organizationId, workspace_id: actor.workspaceId });
  await test.step('storage: one public tracer_sharedlink row and no access rows (check 2)', async () => {
    // The PATCH saves before its 200 (futureagi/tracer/views/shared_link.py partial_update): no poll.
    expect(await readLinkRows()).toEqual([linkRow('public')]);
    expect(await probe.pg('SELECT id FROM tracer_sharedlinkaccess WHERE shared_link_id = $1', [linkId])).toEqual([]);
  });

  // The viewer: no init script, no tokens, no storage. Precedent for the call:
  // flows/dashboards/preset-burst-requests.spec.ts, which then adds authInitScript; this one does not.
  const viewer = await browser.newContext({ baseURL });
  // Q9: every /tracer/ path the signed-out browser requests, per load; attached as viewer-tracer-paths.
  // Registered on the context before its first page exists, so the first navigation is recorded.
  const viewerPaths: { load: string; method: string; path: string }[] = [];
  let load = 'public';
  viewer.on('request', req => {
    const path = new URL(req.url()).pathname;
    if (path.startsWith('/tracer/')) viewerPaths.push({ load, method: req.method(), path });
  });
  try {
    const viewerPage = await viewer.newPage();
    const isResolve = (r: Response) => r.request().method() === 'GET' && new URL(r.url()).pathname === resolvePath(token);

    let publicResolve: Response | undefined;
    let publicRaw = '';
    await test.step('UI: the signed-out browser opens the copied link and reads the dashboard (check 6)', async () => {
      const [resolved] = await Promise.all([
        viewerPage.waitForResponse(isResolve, { timeout: UI_READY }),
        // journey: a share link the UI copied, read from the clipboard where the customer gets it.
        viewerPage.goto(copiedLink, { waitUntil: 'domcontentloaded' }),
      ]);
      publicResolve = resolved;
      publicRaw = await resolved.text();
      // frontend/src/pages/shared/SharedView.jsx: document title, header, SharedDashboardView and
      // DashboardWidgetPreview (metricLabel is "<aggregation> <label>").
      await uiExpect(viewerPage).toHaveTitle(`Shared Dashboard — ${dashboardName}`);
      await uiExpect(viewerPage.getByText('Shared dashboard', { exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByText('View only', { exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByRole('heading', { level: 1, name: dashboardName, exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByText(description, { exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByText('2 widgets', { exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByText(new RegExp(`^${prefix}-w\\d$`))).toHaveText([w0, w1]);
      await uiExpect(viewerPage.getByText(d0, { exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByText(/^count /)).toHaveText([`count ${m0}`, `count ${m1}`, 'count trace_count']);
      // Q1: what ships. resource_id (the dashboard id) is in the response but not on the page: the header
      // prints an id, with Copy ID, for every other shared resource and leaves it out for a dashboard.
      await expect(viewerPage.getByText(dashboardId.slice(0, 8)), 'no dashboard id on the page').toHaveCount(0);
      await expect(viewerPage.getByRole('button', { name: 'Copy ID' }), 'no Copy ID control').toHaveCount(0);
      // The in-app controls: DashboardDetailView.jsx Refresh, Share dashboard and Dashboard options.
      for (const name of ['Share dashboard', 'Dashboard options', 'Refresh']) {
        await expect(viewerPage.getByRole('button', { name }), `no ${name} control`).toHaveCount(0);
      }
    }, { timeout: UI_READY * 2 });

    await test.step('API: the anonymous resolve returns exactly the narrowed dashboard, with no other ids (checks 3, 4)', async () => {
      const resolve = publicResolve!;
      await attach('resolve-public', bodyOf(publicRaw));
      expect(resolve.status()).toBe(200);
      expect((await resolve.request().allHeaders()).authorization, 'sent with no Authorization header').toBeUndefined();
      const body = JSON.parse(publicRaw) as Resolved;
      expect(Object.keys(body).sort()).toEqual(ENVELOPE_KEYS);
      expect(Object.keys(body.data).sort()).toEqual(DASHBOARD_KEYS);
      for (const widget of body.data.widgets) {
        expect(Object.keys(widget).sort()).toEqual(WIDGET_KEYS);
        expect(Object.keys(widget.chart_config).sort()).toEqual(CHART_CONFIG_KEYS);
        expect(Object.keys(widget.query_config).sort()).toEqual(QUERY_CONFIG_KEYS);
        expect(Object.keys(widget.query_config.time_range).sort()).toEqual(TIME_RANGE_KEYS);
        for (const metric of widget.query_config.metrics) expect(Object.keys(metric).sort()).toEqual(METRIC_KEYS);
      }
      // Built from the PG rows read above (already checked against the minted values), in position order.
      const [dashboardRow] = dashboardRows;
      expect(body).toStrictEqual({
        resource_type: 'dashboard', resource_id: dashboardId, access_type: 'public',
        data: { name: dashboardRow.name, description: dashboardRow.description, widget_count: widgetRows.length,
          widgets: widgetRows.map((row, i) => ({ id: row.id, name: row.name, description: row.description,
            width: row.width, height: row.height, chart_config: { chart_type: row.chart_config.chart_type },
            query_config: { metrics: sharedLabels[i].map(display_name => ({ display_name, aggregation: 'count' })),
              time_range: { preset: row.query_config.time_range.preset } } })) },
      });
      // Q1: the ids that ship are resource_id and the two widget ids. The user, workspace and decoy
      // project ids are stored (presence anchors above) and must not appear.
      expect(new Set(publicRaw.match(UUID_RE) ?? []), 'the UUID-shaped strings in the raw body')
        .toEqual(new Set([dashboardId, w0Id, w1Id]));
    });

    await test.step('API: the signed-out page sends nothing to the signed-in dashboard API (check 5)', async () => {
      expect(viewerPaths.filter(r => r.path.startsWith(DASHBOARD_API))).toEqual([]);
    });

    await test.step('UI + API: reopening Share shows the same public link; Restricted sends one PATCH (check 7)', async () => {
      // The viewer's window was in front; the dialog from the first open is still showing.
      await page.bringToFront();
      // Dialog onClose (ShareDialog.jsx); the close icon has no accessible name.
      await page.keyboard.press('Escape');
      await uiExpect(dialog).toHaveCount(0);
      const [listed] = await Promise.all([
        page.waitForResponse(listRead, { timeout: UI_READY }),
        shareButton.click(),
      ]);
      expect(listed.status()).toBe(200);
      const link = dialog.getByText(tokenUrl, { exact: true });
      await uiExpect(link).toBeVisible();
      await uiExpect(link).not.toHaveAttribute('title');
      await uiExpect(anyone).toHaveAttribute('aria-pressed', 'true');
      await uiExpect(restricted).toHaveAttribute('aria-pressed', 'false');
      expect(writes, 'reopening sends no second POST').toEqual([createWrite, patchWrite(linkId, 'public')]);
      await uiExpect(restricted).not.toHaveAttribute('aria-disabled', 'true');
      const [patched] = await Promise.all([
        page.waitForResponse(patchOf(linkId), { timeout: UI_READY }),
        restricted.click(),
      ]);
      expect(patched.status()).toBe(200);
      await uiExpect(restricted).toHaveAttribute('aria-pressed', 'true');
      await uiExpect(anyone).toHaveAttribute('aria-pressed', 'false');
      expect(writes).toEqual([createWrite, patchWrite(linkId, 'public'), patchWrite(linkId, 'restricted')]);
    }, { timeout: UI_READY * 2 });

    await test.step('storage: the same tracer_sharedlink row reads restricted and is the only one (check 7)', async () => {
      expect(await readLinkRows()).toEqual([linkRow('restricted')]);
    });

    await test.step('UI + API: reloading the link signed out shows only the sign-in screen (check 8)', async () => {
      load = 'restricted';
      const [resolve] = await Promise.all([
        viewerPage.waitForResponse(isResolve, { timeout: UI_READY }),
        viewerPage.reload({ waitUntil: 'domcontentloaded' }),
      ]);
      const raw = await resolve.text();
      // No toast for a signed-out viewer on /shared/: the resolve query's meta.errorHandled keeps the global
      // handler quiet (frontend/src/api/shared-links.js useResolveSharedLink; utils/queryErrorHandler.js).
      // One read, TOAST_SETTLE after the 401, not a polling toHaveCount(0) that would pass once a toast hid.
      // A toast on the default autoHide (6000 ms: snackbar-provider.jsx:31, styles.js:5) raised at or after
      // the 401 is still showing then. Accepted blind spot: a toast with an explicit autoHideDuration under
      // about 2 s could come and go unseen.
      await viewerPage.waitForTimeout(TOAST_SETTLE);
      expect(await viewerPage.locator(TOAST).count(), 'no toast on the signed-out page').toBe(0);
      await attach('resolve-restricted', bodyOf(raw));
      expect(resolve.status()).toBe(401);
      expect(JSON.parse(raw)).toStrictEqual(UNAUTHENTICATED_BODY);
      // SharedView.jsx error branch: Head renders an h1 (frontend/src/sections/auth/signal/parts.jsx).
      await uiExpect(viewerPage.getByRole('heading', { name: 'Sign in required', exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByText(SIGN_IN_COPY, { exact: true })).toBeVisible();
      await uiExpect(viewerPage.getByRole('link', { name: 'Sign in to continue' }))
        .toHaveAttribute('href', `/auth/jwt/login?returnTo=${encodeURIComponent(`/shared/${token}`)}`);
      // No refresh and no redirect for a signed-out viewer on /shared/ (frontend/src/utils/axios.js
      // signedOutOnSharedLink): read last, after the settle and the screen.
      expect(new URL(viewerPage.url()).pathname).toBe(`/shared/${token}`);
      await expect(viewerPage.getByText(prefix), 'no minted name on the page').toHaveCount(0);
    }, { timeout: UI_READY * 2 + TOAST_SETTLE });
  } finally {
    await attach('viewer-tracer-paths', viewerPaths);
    await viewer.close();
  }
});
