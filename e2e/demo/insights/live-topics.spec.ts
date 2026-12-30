import { openProjectTopics, topicPath, changesPath } from './topics-navigation';
import { randomBytes, randomUUID } from 'node:crypto';
import { recordJourney } from './record';
import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { E2E } from '../../lib/env';
import { sendOtlpExport, type OtlpSpan } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { seedProject } from '../../flows/insights-hub/hub-seed';

// These are the only inputs. No report, fact, taxonomy, category, embedding,
// map point, or workflow is seeded or advanced by the test.
const requests = [
  [
    'Where is my delayed package? Track my delivery.',
    'The package tracking page is stuck. When will the courier deliver?',
    'My package has not arrived yet. Please check the delivery status.',
    'I need the tracking number to follow my delivery.',
  ],
  [
    'Please resend the billing invoice PDF.',
    'I lost my invoice. Can you email a PDF for accounting?',
    'Where can I download a copy of my billing invoice?',
    'Our finance team needs a PDF invoice for this month.',
  ],
  [
    'I forgot my password and need an account reset.',
    'Please reset my password so I can log in again.',
    'I cannot sign in. Where do I reset my password?',
    'My password reset link expired. Can you send another?',
  ],
  [
    'Cancel my monthly subscription before the renewal.',
    'How do I stop my subscription from renewing automatically?',
    'I want to cancel this subscription and end future payments.',
    'Can I turn off automatic renewal for the monthly subscription?',
  ],
  [
    'How can I exchange a jacket for a larger size?',
    'My jacket is too small. Can I exchange it for a larger one?',
    'Where do I exchange the jacket for another size?',
    'The size is wrong. Please help me exchange this jacket.',
  ],
  [
    'I returned an item and need a refund to my credit card.',
    'Why has the credit card refund not appeared yet?',
    'Please refund the return to the original card.',
    'Can you check if the refund was sent back to my bank card?',
  ],
];
// An uneven mix over six days exercises both real overlap and new phrasing.
const mix = [0, 1, 2, 3, 4, 5, 0, 1, 2, 3, 4, 5, 0, 1, 2, 0, 1, 0];
const initial = 108;
const incremental = 12;
const asAttributes = (d: Record<string, string>) => Object.entries(d)
  .map(([key, stringValue]) => ({ key, value: { stringValue } }));

function session(i: number, at: number): OtlpSpan {
  const start = BigInt(at) * 1_000_000n;
  const topic = mix[i % mix.length];
  const variation = Math.floor(i / mix.length) % requests[topic].length;
  const fail = topic === 5 ? i % 3 !== 1 : (i * 7 + topic) % 13 < 2;
  return {
    traceId: randomUUID().replaceAll('-', ''), spanId: randomBytes(8).toString('hex'),
    name: 'Support request', kind: 1,
    startTimeUnixNano: String(start), endTimeUnixNano: String(start + 110_000_000n),
    attributes: asAttributes({
      'session.id': `conversation-${i}`, 'user.id': `customer-${i % 47}`,
      'input.value': requests[topic][variation],
      'output.value': fail ? 'I could not process that request.' : 'Your request has been processed.',
      'llm.prompt_template.version': i % 2 ? 'v2.3' : 'v2.4',
      'support.channel': i % 2 ? 'web' : 'phone',
    }),
    status: fail ? {code: 2, message: 'Service unavailable'} : {code: 1},
  };
}

test('Discover live topics from raw conversations and classify a later batch', async ({
  actor, probe, page,
}, info) => {
  test.setTimeout(900_000);
  let finishMovie: (()=>Promise<void>) | undefined;
  const recording = process.env.E2E_RECORD_VIDEO === '1';
  page.setDefaultTimeout(75_000);
  const premature: number[] = [];
  page.on('response', (response) => {
    if (new URL(response.url()).pathname === '/tracer/topics/overview/' && response.status() >= 400) {
      premature.push(response.status());
    }
  });
  const project = await seedProject(actor, probe, info, 'live-support');
  const store = async (first: number, count: number) => {
    const req = await request.newContext();
    try {
      const at = Date.now();
      const rows = Array.from({ length: count }, (_, i) =>
        session(first+i, first === 0 ? at - 7_200_000 - i * 4_800_000 : at - 1000 - i));
      for (let i=0; i<rows.length; i+=48) {
        await sendOtlpExport(req, {
          collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
        }, {
          resourceSpans: [{
            resource: {attributes: asAttributes({
              project_name:project.name, project_type:'observe', 'service.name':project.name,
            })},
            scopeSpans:[{scope:{name:'insights-live'},spans:rows.slice(i,i+48)}],
          }],
        });
      }
    } finally { await req.dispose(); }
    await expect.poll(async () => {
      const [row]=await probe.tdb<{n:string|number}>(
        'SELECT count() AS n FROM curated_trace_sessions FINAL WHERE project_id={pid:UUID} AND is_deleted=0',
        {pid:project.id});
      return Number(row?.n);
    },POLL.SPAN_VISIBLE).toBe(first+count);
  };
  const snapshot = async (name: string) => {
    await page.mouse.move(0,0);
    await page.evaluate(()=>document.fonts.ready.then(()=>undefined));
    const path=info.outputPath(name+'.png');
    await page.screenshot({path,animations:'disabled',caret:'hide'});
    await info.attach(name,{path,contentType:'image/png'});
    if (recording && finishMovie) await page.waitForTimeout(2400);
  };
  const assignments = async () => {
    const [row] = await probe.pg<{units:number; topics:number; basic:number; vectors:number}>(
      `SELECT count(DISTINCT a.unit_id)::int AS units,
              count(DISTINCT a.topic_id)::int AS topics,
              count(*) FILTER (WHERE f.reading_mode='basic')::int AS basic,
              count(*) FILTER (WHERE jsonb_array_length(f.embeddings->'want')>0)::int AS vectors
       FROM tracer_topic_assignment a
       JOIN tracer_topic_session_fact f ON f.id=a.fact_id AND f.project_id=a.project_id
       JOIN tracer_project p ON p.id=f.project_id
       WHERE a.project_id=$1 AND p.organization_id=$2 AND p.workspace_id=$3
         AND a.lens='want' AND NOT a.deleted AND NOT f.deleted`,
      [project.id,actor.organizationId,actor.workspaceId]);
    return row;
  };
  const discover = async (n:number) => {
    await expect.poll(async()=>await assignments(),{
      intervals:[1200,3000,5000],timeout:300_000,
      message:'Waiting for the real Topics worker to classify sessions',
    }).toMatchObject({units:n,basic:n,vectors:n});
    const row=await assignments();
    expect(row.topics).toBeGreaterThanOrEqual(3);
    const [model] = await probe.pg<{embed_model:string}>(
      'SELECT embed_model FROM tracer_topic_config WHERE project_id=$1 AND NOT deleted', [project.id]);
    if (process.env.E2E_TOPICS_SEMANTIC === '1') expect(model.embed_model).toMatch(/^onnx:minilm|^serving/);
    console.log('Stored assignments', JSON.stringify({...row, model:model.embed_model}));
    await info.attach(`discovery-${n}`,{body:JSON.stringify(row),contentType:'application/json'});
  };
  const button=(name:string)=>page.getByRole('button',{name,exact:true});
  // New topics and Settings sit in the page's ⋯ menu, at the right end of
  // the hub's tab row. The design's menu has no Refresh, so a fresh read is
  // a reload of the page.
  const more=button('More topic actions');
  const fromMenu=async (item:string|RegExp) => {
    await more.click();
    await page.getByRole('menuitem',{name:item}).click();
    await expect(page.getByRole('menu')).toBeHidden();
  };
  const refresh=()=>page.reload();
  const statusLine=page.getByTestId('topics-status');
  const choose=async (label:string,next:string|RegExp) => {
    await page.getByRole('button',{name:new RegExp(`^${label}: `)}).click();
    const menu = page.getByRole('menu',{name:label,exact:true});
    await menu.getByRole('menuitem',{name:next,exact:true}).click();
    await expect(menu).toBeHidden();
  };
  await test.step('Ingest 108 unlabelled conversations through the collector', async()=>{
    await store(0,initial);
    expect((await assignments()).units).toBe(0);
  });
  await test.step('Sign in, open the project and enable Basic sorting', async()=>{
    await signInThroughPage(page,actor);
    await openProjectTopics(page, project.id, project.name);
    // The empty state reads a sample; Set up Topics walks what is read,
    // the preview and Turn on, Basic by default.
    await expect(page.getByText('What users want, where your AI falls short.')).toBeVisible();
    await button('Set up Topics').click();
    await button('Next: preview topics').click();
    await expect(button('Next: turn on')).toBeEnabled({timeout:60_000});
    await button('Next: turn on').click();
    await expect(page.getByRole('radio',{name:'Basic'})).toBeChecked();
    if (recording) finishMovie = await recordJourney(page, info);
    await snapshot('01-live-setup');
    const enabled=page.waitForResponse(r=>r.request().method()==='POST'&&
      new URL(r.url()).pathname==='/tracer/topics/setup/enable/');
    await button('Turn on').click();
    expect((await enabled).status()).toBe(200);
    await expect(more).toBeVisible();
    await expect(statusLine).toBeVisible();
    // A minute's wait after the last message, so the sweep sorts soon.
    await fromMenu('Settings');
    const form=page.getByRole('dialog',{name:'Topics settings'});
    await form.getByRole('spinbutton',{name:'Minutes'}).fill('1');
    await form.getByRole('button',{name:'Save',exact:true}).click();
    await expect(form).toBeHidden();
  });
  await test.step('Verify persisted assignments and the live overview', async()=>{
    await discover(initial);
    await expect.poll(async()=>{
      const [status]=await probe.pg<{status:string;basic_only:boolean;readiness_s:number}>(
        'SELECT status, basic_only, readiness_s FROM tracer_topic_config WHERE project_id=$1 AND NOT deleted',
        [project.id]);
      return status;
    },{timeout:90_000,intervals:[2000,3000]}).toMatchObject({status:'live',basic_only:true,readiness_s:60});
    await refresh();
    // One quiet status line: the count alone means live (sorting and paused
    // say so first); the detail is its tooltip.
    await expect(statusLine).toHaveText('108 sessions',{timeout:90000});
    await expect(statusLine).toHaveAttribute('title',/^Live · 108 (of 108 )?sessions sorted/);
    await expect(button('Saved reports')).toHaveCount(0);
    await expect(page.getByRole('region',{name:'Worth your attention'})).toBeVisible();
    await expect(page.locator('a[href*="source=live"]').first()).toBeVisible();
    expect(premature).toEqual([]);
    await expect(page.getByRole('slider',{name:'Daily sessions'})).toHaveAttribute('aria-valuemax','7');
    // On a wide screen the floating assistant button stands in for the tab
    // row's, which shows on phones only. As on every page, an organization
    // without Falcon AI gets no floating button.
    const caps=await actor.api.get<{features:Record<string,{allowed:boolean}|undefined>}>('/api/capabilities/');
    const fab=page.getByTestId('falcon-ai-fab');
    if (caps.features.falcon_ai?.allowed) await expect(fab).toBeInViewport();
    else await expect(fab).toHaveCount(0);
    await expect(button('Ask Falcon AI')).toBeHidden();
    await snapshot('02-live-discovery');
  });
  await test.step('Send genuinely later sessions through the same collector',async()=>{
    await store(initial,incremental);
  });
  await test.step('Use project measures and inspect the computed map',async()=>{
    await expect(button('Measure: Hit an error')).toBeVisible();
    await button('Measure: Hit an error').click();
    await expect(page.getByRole('menuitem',{name:'Resolution rate'})).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(button('Measure: Hit an error')).toBeVisible();
    await choose('View','Map');
    const map=page.getByRole('region',{name:'Conversation map'});
    await expect(map).toBeVisible({timeout:150_000});
    await expect(map.getByRole('status')).toContainText('mapped examples');
    await expect(map.getByRole('group',{name:'Session clusters'})).toBeVisible();
    await expect(button('Spread overlaps')).toHaveAttribute('aria-pressed','true');
    await button('Spread overlaps').click();
    await expect(button('Spread overlaps')).toHaveAttribute('aria-pressed','false');
    await button('Spread overlaps').click();
    await snapshot('03-live-map');
    if (recording) {
      const plot = map.getByRole('group',{name:'Session clusters'});
      for(let i=0;i<7;i++) await plot.press('ArrowRight',{delay:50});
      await plot.press('f');
    }
    const group=map.getByRole('group',{name:'Session clusters'});
    await group.getByRole('button').first().click();
    const panel=map.getByRole('complementary',{name:'Cluster details'});
    await expect(panel).toBeVisible();
    await expect(panel).not.toContainText(/% resolved/);
    await snapshot('03b-live-cluster');
    await panel.getByRole('button',{name:'Close cluster'}).click();
    await choose('View',/^(Session|Outcome) bars$/);
    await fromMenu(/^New topics/);
    const review=page.getByRole('dialog',{name:/^Review new topics/});
    await expect(review).toBeVisible();
    await review.getByRole('button',{name:'Close',exact:true}).click();
  });
  await test.step('The periodic sweep ingests later sessions exactly once',async()=>{
    await discover(initial+incremental);
    await refresh();
    await expect(page.getByRole('region',{name:'Worth your attention'})).toBeVisible();
    await expect(statusLine).toHaveText('120 sessions',{timeout:90000});
    await expect(statusLine).toHaveAttribute('title',/^Live · 120 of 120 sessions sorted/,{timeout:90000});
    await snapshot('04-live-incremental');
    await finishMovie?.();
    finishMovie = undefined;
    if (process.env.E2E_TOPICS_CONCURRENCY === '1') {
      // The same authenticated actor opens four views concurrently. Compare
      // every response with the distinct stored session count.
      const end = Date.now();
      const params = new URLSearchParams({project_id:project.id, lens:'want', measure:'error_share',
        compare:'prev7',start:new Date(end-7*86400000).toISOString(),end:new Date(end).toISOString()});
      const durations:number[]=[];
      for(let round=0;round<5;round++){
        await Promise.all(Array.from({length:4},async()=>{
          const started = performance.now();
          const data=await actor.api.get<{result:{totals:{matched_sessions:number}}}>(
            '/tracer/topics/overview/?'+params.toString());
          durations.push(performance.now()-started);
          expect(data.result.totals.matched_sessions).toBe(initial+incremental);
        }));
      }
      durations.sort((a,b)=>a-b);
      console.log('Concurrent HTTP overview',JSON.stringify({count:durations.length,concurrency:4,
        sessions:initial+incremental, p50_ms:Math.round(durations[9]), p95_ms:Math.round(durations[18]),
        max_ms:Math.round(durations[19])}));
    }
    await page.setViewportSize({width:390,height:844});
    await expect(page.getByRole('button',{name:/^View: (Session|Outcome) bars$/})).toBeInViewport();
    await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)).toBeLessThanOrEqual(1);
    await snapshot('05-live-mobile');
    await page.emulateMedia({colorScheme:'dark'});
    await expect(page.locator('body')).toHaveAttribute('data-theme','dark');
    await snapshot('06-live-mobile-dark');
    await choose('View','Map');
    const map=page.getByRole('region',{name:'Conversation map'});
    await expect(map.getByRole('status')).toContainText('mapped examples');
    await map.evaluate(el => el.scrollIntoView({block:'start'}));
    // The accessible input sits in the thumb and is visually clipped by MUI.
    // Check the visible timeline and exercise the real keyboard interaction.
    const slider=map.getByRole('slider',{name:'Include sessions through'});
    await expect(map.locator('.MuiSlider-root')).toBeInViewport({ratio:0.99});
    await expect(slider).toHaveValue('6');
    await slider.press('ArrowLeft');
    await expect(slider).toHaveValue('5');
    await slider.press('End');
    await expect(slider).toHaveValue('6');
    await slider.blur();
    // On a phone the tab row's own assistant button stands in for the
    // floating one, which is hidden there.
    await expect(button('Ask Falcon AI')).toBeInViewport();
    await expect(page.getByTestId('falcon-ai-fab')).toBeHidden();
    await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)).toBeLessThanOrEqual(1);
    await snapshot('07-live-mobile-map');
    const [row]=await probe.pg<{n:number}>(
      'SELECT count(*)::int AS n FROM tracer_insight_run WHERE project_id=$1',[project.id]);
    expect(row.n).toBe(0);
  });
  await test.step('Keep one Observe session through a live topic and its explanation', async()=>{
    await page.setViewportSize({width:1500,height:980});
    await page.emulateMedia({colorScheme:'light'});
    await choose('View','Session bars');
    const [target] = await probe.pg<{unit_id:string; topic_id:string}>(`
      SELECT a.unit_id, a.topic_id FROM tracer_topic_assignment a
        JOIN tracer_project p ON p.id=a.project_id
      WHERE a.project_id=$1 AND p.organization_id=$2 AND p.workspace_id=$3
        AND a.lens='want' AND NOT a.deleted AND a.topic_id IS NOT NULL AND a.started_at < now()-interval '2 hours'
      ORDER BY a.started_at ASC LIMIT 1`,[project.id,actor.organizationId,actor.workspaceId]);
    const [catalog] = await probe.tdb<{external_session_id:string}>(
      'SELECT external_session_id FROM curated_trace_sessions FINAL WHERE project_id={pid:UUID} AND trace_session_id={id:UUID} AND is_deleted=0',
      {pid:project.id,id:target.unit_id});
    expect(catalog.external_session_id).toBeTruthy();
    await button('Filter').click();
    await button('Property').click();
    await page.getByPlaceholder('Search properties...').fill('Session ID');
    await page.locator('[data-filter-property-option="session_id"]').click();
    await page.locator('[data-filter-value-trigger="session_id"]').click();
    await page.getByPlaceholder('Search values...').fill(catalog.external_session_id);
    const choice=page.locator(`[data-filter-value-option="${target.unit_id}"][role="checkbox"]`);
    await expect(choice).toBeVisible();
    const scoped=page.waitForResponse(r=>{
      const url = new URL(r.url());
      return url.pathname==='/tracer/topics/overview/' && Boolean(url.searchParams.get('filters')?.includes(target.unit_id));
    });
    await choice.click();
    await page.keyboard.press('Escape');
    await expect(page.getByPlaceholder('Search values...')).toBeHidden();
    await page.keyboard.press('Escape');
    const response=await scoped;
    expect(response.status()).toBe(200);
    expect((await response.json()).result.totals.matched_sessions).toBe(1);
    const link=page.locator(`a[href*="${target.topic_id}"][href*="cohort="]`).first();
    const selected=page.waitForResponse(r=>new URL(r.url()).pathname===`/tracer/topics/${target.topic_id}/`);
    await link.click();
    const topic = topicPath(project.id, 'want', target.topic_id);
    await expect(page).toHaveURL(url => url.pathname === topic && url.searchParams.get('source') === 'live');
    const detailResponse=await selected;
    expect(detailResponse.status()).toBe(200);
    expect((await detailResponse.json()).result.topic.sessions).toBe(1);
    await expect(page.getByText(/1 active filter/).first()).toBeVisible();
    expect(page.url()).not.toContain(target.unit_id);
    await button('Explain change').click();
    const dialog=page.getByRole('dialog',{name:'Explain this topic'});
    const submit=page.waitForResponse(r=>r.request().method()==='POST' && new URL(r.url()).pathname==='/tracer/why/explanations/');
    await dialog.getByRole('button',{name:'Start analysis'}).click();
    const posted=await submit;
    expect(posted.status()).toBe(200);
    const id=(await posted.json()).result.id as string;
    await expect(page).toHaveURL(url => url.pathname === changesPath(project.id, id));
    await expect(page.getByRole('region',{name:'Topic evidence'})).toBeVisible({timeout:120_000});
    const {result: detail}=await actor.api.get<{result:{request:{scope:{filter_count:number}};result:{series:{points:{n:number}[]}}}}>(`/tracer/why/explanations/${id}/`);
    expect(detail.request.scope.filter_count).toBe(1);
    expect(JSON.stringify(detail)).not.toContain(target.unit_id);
    expect(detail.result.series.points.reduce((s,p)=>s+p.n,0)).toBe(1);
    const reopen=page.getByRole('link',{name:'Open topic',exact:true});
    await expect(reopen).toHaveAttribute('href',/cohort=/);
    await reopen.click();
    await expect(page).toHaveURL(url => url.pathname === topic && url.searchParams.has('cohort'));
    await expect(page.getByText(/1 active filter/).first()).toBeVisible();
    await snapshot('08-filtered-return');
    await page.reload();
    await expect(page.getByText(/This selection is unavailable/)).toBeVisible();
    console.log('Scoped session verified across overview, topic, explanation, return and expired link');
  });
});
