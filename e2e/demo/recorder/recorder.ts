// Records one flow in a browser: captions and cuts as events for postprocess.py, the text on screen for the
// audit, and the result of every step for the manifest. The app frame has the size of the viewport; captions go
// into a band below it, so they never cover the product.
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { expect } from '@playwright/test';
import type { Browser, FrameLocator, Locator, Page } from '@playwright/test';
import { cardHtml, overlayInit, terminalHtml } from '../overlay';
import type { Driver, Flow, Mode, Step, ViewportName } from './flow';
import { CAPTION_LIMIT, expectedLine, knownIssueLine, nameFor, requiredEnv, stepsFor, VIEWPORTS } from './flow';
import type { StepResult } from './manifest';
import { visibleText } from './screen';
import { SIGN_IN } from './sign-in';
import type { Target } from './target';
import { describe, FRAME_TITLES } from './target';
import { Terminal } from './terminal';
import { untilShown } from './until';

export interface RecordOptions { flow: Flow; viewport: ViewportName; mode: Mode; out: string; fast: boolean }
interface Event { t: number; kind: string; [key: string]: unknown }

const CARD = '/__demo/card/';
const UI_READY = 60_000;
const SAMPLE_EVERY = 500;
const TERMINAL_LINES = 22;
export const SIMULATED = 'Simulated';

export function locate(page: Page, target: Target): Locator {
  const root: Page | FrameLocator | Locator = target.within ? locate(page, target.within)
    : target.surface === 'console' || target.surface === 'studio' ? page.frameLocator(`iframe[title="${FRAME_TITLES[target.surface]}"]`) : page;
  const name = target.starts ? new RegExp(`^\\s*${target.name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`) : target.name;
  const exact = !target.starts;
  const found = target.by === 'role' ? root.getByRole(target.role!, { name, exact })
    : target.by === 'label' ? root.getByLabel(name, { exact })
      : target.by === 'placeholder' ? root.getByPlaceholder(name, { exact })
        : target.by === 'testId' ? root.getByTestId(name)
          : target.by === 'css' ? root.locator(target.name) : root.getByText(name, { exact });
  return found.nth(target.nth ?? 0);
}

export async function record(browser: Browser, { flow, viewport, mode, out, fast }: RecordOptions): Promise<StepResult[]> {
  const baseURL = requiredEnv('DEMO_APP_URL', 'the address of the app');
  const size = VIEWPORTS[viewport];
  mkdirSync(out, { recursive: true });
  const screenFile = `${out}/screen-text.jsonl`;
  writeFileSync(screenFile, '');
  const context = await browser.newContext({
    baseURL, viewport: size, ignoreHTTPSErrors: process.env.DEMO_LOCAL_CA === '1',
    storageState: process.env.DEMO_BROWSER_STATE || undefined,
    ...(viewport === 'phone' ? { isMobile: true, hasTouch: true } : {}),
    recordVideo: { dir: `${out}/video`, size },
  });
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const events: Event[] = [];
  const results: StepResult[] = [];
  const t0 = Date.now();
  const seconds = () => (Date.now() - t0) / 1000;
  const mark = (kind: string, extra: Record<string, unknown> = {}) => { events.push({ t: seconds(), kind, ...extra }); };
  await context.exposeBinding('__demoPlaceholder', (_source, on: boolean, what: string) => mark(on ? 'ph-start' : 'ph-end', { label: what }));
  await context.addInitScript(overlayInit);

  const simulated = mode === 'fixture' ? 'Model responses in this recording are simulated.'
    : flow.models === false ? '' : 'Model responses come from the real models.';
  const cards: Record<string, string> = {
    simulated: cardHtml(SIMULATED, simulated, 'No model was called. The pages and every other result are the real product.'),
    title: cardHtml(flow.title, flow.subtitle, ['Demo workspace with sample data.', simulated].filter(Boolean).join('\n')),
    end: cardHtml(flow.title, 'End of the recording.', simulated),
  };
  await context.route(`**${CARD}*`, async (route) => {
    const name = new URL(route.request().url()).pathname.split('/').pop()!;
    await route.fulfill({ status: 200, contentType: 'text/html', body: cards[name] ?? cardHtml(flow.title, '', '') });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(UI_READY);
  // Keys and links that this take made itself.
  const kept: Record<string, string> = {};
  const env = (name: string, what: string) => kept[name] ?? requiredEnv(nameFor(flow, viewport, name), what);
  const terminal = new Terminal({ ...process.env, ...Object.fromEntries((flow.once ?? []).map((name) => [name, process.env[nameFor(flow, viewport, name)]])) }, kept);
  let builtHead: string | undefined;

  // ---- The text on screen, every half second, from every frame of the page.
  let onAir = false;
  let last = '';
  const sample = async (where: string) => {
    if (!onAir) return;
    const t = seconds();
    const texts = await Promise.all(page.frames().map((frame) => frame.evaluate(visibleText).catch(() => '')));
    // A kept key on screen goes into the file as a line that the audit always stops at, never as itself.
    const text = Object.values(kept).reduce((all, key) => all.replaceAll(key, 'secret_key=KEPT0KEY0ON0SCREEN'), texts.filter(Boolean).join('\n'));
    if (!text || text === last) return;
    last = text;
    appendFileSync(screenFile, `${JSON.stringify({ t, where, text })}\n`);
  };
  let sampling = true;
  const sampler = (async () => {
    while (sampling) { await sample('screen').catch(() => undefined); await new Promise((next) => setTimeout(next, SAMPLE_EVERY)); }
  })();

  // ---- Captions: each one is held for MIN_HOLD of time that stays in the edited video.
  const MIN_HOLD = fast ? 0 : 4200;
  const cuts: { from: number; to: number; kept: number }[] = [];
  let lastCaption = 0;
  let chip = '';
  const pause = (ms: number) => page.waitForTimeout(fast ? Math.min(ms, 300) : ms);
  const keptSince = (from: number) => {
    const now = Date.now() - t0;
    let removed = 0;
    const take = (a: number, b: number, kept: number) => {
      const inside = Math.min(b, now) - Math.max(a, from);
      if (inside > 0) removed += Math.max(0, inside - kept * (inside / Math.max(1, b - a)));
    };
    for (const cut of cuts) take(cut.from, cut.to, cut.kept);
    let open: number | null = null;
    for (const event of events) {
      if (event.kind === 'ph-start' && open === null) open = event.t * 1000;
      if (event.kind === 'ph-end' && open !== null) { take(open, event.t * 1000, 0); open = null; }
    }
    if (open !== null) take(open, now, 0);
    return now - from - removed;
  };
  const settle = async () => { while (lastCaption && keptSince(lastCaption) < MIN_HOLD) await page.waitForTimeout(150); };
  const caption = async (text: string, extra: Record<string, unknown> = {}) => {
    if (text.length > CAPTION_LIMIT) throw new Error(`caption longer than one line: ${text}`);
    await settle();
    mark('caption', { label: text, chip, ...extra });
    lastCaption = Date.now() - t0;
    await sample(`caption: ${text}`);
  };
  const cut = async (kind: 'load' | 'cut' | 'hide', kept: number, work: () => Promise<unknown>, label?: string) => {
    const from = Date.now() - t0;
    mark(`${kind}-start`, label ? { label } : {});
    try { await work(); } finally { mark(`${kind}-end`, label ? { label } : {}); cuts.push({ from, to: Date.now() - t0, kept }); }
  };

  // ---- The pointer: it moves to what it uses, and rests beside text that the viewer should read.
  const center = async (target: Locator) => {
    await target.waitFor({ state: 'visible' });
    await target.evaluate((element) => element.scrollIntoView({ behavior: 'smooth', block: 'center' }));
    await pause(450);
  };
  const moveTo = async (target: Locator, beside = false) => {
    await center(target);
    const box = await target.boundingBox();
    if (box) {
      const x = beside ? Math.max(4, box.x - 22) : box.x + box.width / 2;
      await page.mouse.move(x, box.y + (beside ? Math.min(box.height / 2, 12) : box.height / 2), { steps: fast ? 2 : 12 });
    }
    await pause(180);
  };
  const at = (target: Target) => locate(page, target);
  const shown = (found: Locator) => found.isVisible().catch(() => false); // a page that is just changing shows nothing
  const click = async (target: Target) => { const found = at(target); await moveTo(found); await found.click(); await pause(500); };

  const driver: Driver = {
    viewport,
    unique: Date.now().toString(36).slice(-5),
    env,
    here: () => { const url = new URL(page.url()); return url.pathname + url.search; },
    open: (route, ready) => cut('load', 700, async () => {
      await page.goto(route, { waitUntil: 'domcontentloaded' });
      await at(ready).waitFor({ state: 'visible', timeout: 90_000 });
      await pause(400);
    }),
    click,
    async fill(target, value) { const found = at(target); await moveTo(found); await found.click(); await found.fill(value); await pause(350); },
    async press(key) { await page.keyboard.press(key); await pause(300); },
    async type(value) { await page.keyboard.insertText(value); await pause(350); },
    async choose(target, option) { await click(target); await click(option); },
    async see(target, text) {
      const found = at(target);
      await expect(found, `should be on screen: ${describe(target)}`).toBeVisible({ timeout: UI_READY });
      if (text !== undefined) await expect(found).toContainText(text, { timeout: UI_READY });
      await moveTo(found, true);
      await pause(900);
    },
    wait: (label, target, options = {}) => cut('cut', 2500, async () => {
      const timeout = (options.minutes ?? 5) * 60_000;
      const between = options.press && at(options.press);
      if (between) {
        await untilShown(() => shown(at(target)), {
          ready: async () => await shown(between) && await between.isEnabled({ timeout: 1000 }).catch(() => false),
          // It may be gone again before the pointer is there; the wait goes on and ends with the result or without it.
          press: () => between.click({ timeout: 5000 }).catch(() => undefined),
        }, { timeout });
      }
      await expect(at(target), `${label}: ${describe(target)}`).toBeVisible({ timeout: between ? 1000 : timeout });
      if (options.text !== undefined) await expect(at(target)).toContainText(options.text, { timeout });
      if (options.enabled) await expect(at(target)).toBeEnabled({ timeout });
    }, label),
    offCamera: (work) => cut('hide', 0, async () => { onAir = false; try { await work(); } finally { onAir = true; } }),
    async keep(name, copy) {
      await click(copy);
      const value = (await page.evaluate(() => navigator.clipboard.readText())).trim();
      if (!value) throw new Error(`nothing was copied for ${name}`);
      kept[name] = value;
    },
    async fetch(name, command, { env: names, match, minutes = 5 }) {
      await cut('hide', 0, async () => {
        // No error repeats the output: it may hold the very thing that was looked for.
        const run = await terminal.run(command, { env: names, seconds: minutes * 60 }).catch(() => null);
        const value = run?.code === 0 ? run.output.match(new RegExp(match))?.[0] : undefined;
        if (!value) throw new Error(`the command for ${name} ${run ? `ended with code ${run.code} and nothing to keep` : `did not end in ${minutes} minutes or could not start`}`);
        kept[name] = value;
      });
    },
    async terminal(title, command, options = {}) {
      let run = { output: '', code: null as number | null };
      await cut('cut', 2500, async () => {
        run = await terminal.run(command, { env: options.env, until: options.until, seconds: (options.minutes ?? 5) * 60 });
      }, title);
      if (options.keepAs) {
        const value = run.output.match(new RegExp(options.keepAs.match))?.[0];
        if (!value) throw new Error(`${title}: the output has nothing to keep as ${options.keepAs.name}`);
        kept[options.keepAs.name] = value;
        run.output = run.output.replaceAll(value, options.keepAs.shown);
      }
      const words = options.expect ?? options.until ?? '';
      expect(run.code === null ? 0 : run.code, `${title}: ${run.output.slice(-600)}`).toBe(0);
      if (options.clone) {
        builtHead = (await terminal.run(`git -C ${options.clone} rev-parse HEAD`, { seconds: 30 })).output;
        expect(builtHead, 'the commit of the clone').toMatch(/^[0-9a-f]{40}$/);
      }
      if (words) expect(run.output, `${title} should print the expected result`).toContain(words);
      cards.terminal = terminalHtml(title, command, run.output.split('\n').slice(-TERMINAL_LINES), words);
      await settle();
      await page.goto(`${CARD}terminal`);
      mark('card', { label: title });
      await sample(`terminal: ${title}`);
    },
    say: (text) => caption(text),
  };

  const play = async (step: Step, index: number) => {
    await settle();
    chip = `${mode === 'fixture' ? `${SIMULATED} · ` : ''}${index + 1} · ${step.name}`;
    mark('chapter', { chapter: index + 1, title: step.name, note: `${step.caption} ${expectedLine(step)}` });
    await caption(step.caption);
    const result: StepResult = { name: step.name, expected: step.expected, result: 'failed', ...(step.knownIssue ? { knownIssue: step.knownIssue } : {}) };
    results.push(result);
    if (step.knownIssue) await caption(knownIssueLine(step.knownIssue), { knownIssue: true });
    try {
      await step.run(driver);
      result.result = 'shown';
      await caption(expectedLine(step));
    } catch (error) {
      if (!step.knownIssue) throw error;
      result.result = 'known issue';
      mark('note', { label: `${step.name} ended with its known issue` });
      await caption('The step ends here because of the known issue named above.');
    }
    await settle();
  };

  let ended = false;
  try {
    if (flow.account === 'signed-in') { // before the title card, which is where the edited video starts
      await page.goto(SIGN_IN.route, { waitUntil: 'domcontentloaded' });
      await at(SIGN_IN.email).fill(env('DEMO_EMAIL', 'the synthetic account'));
      await at(SIGN_IN.password).fill(env('DEMO_PASSWORD', 'its password'));
      await at(SIGN_IN.submit).click();
      await page.waitForURL((url) => !url.pathname.startsWith('/auth/'), { timeout: UI_READY, waitUntil: 'commit' })
        .catch(() => { throw new Error('DEMO_EMAIL did not get past the sign-in page'); });
    }
    const steps = stepsFor(flow, viewport);
    const first = mode === 'fixture' ? ['simulated', 'title'] : ['title'];
    for (const card of first) {
      await page.goto(`${CARD}${card}`);
      mark('title', { label: card === 'simulated' ? simulated : flow.title });
      onAir = true;
      await pause(3600);
    }
    for (const [index, step] of steps.entries()) await play(step, index);
    await page.goto(`${CARD}end`);
    mark('end');
    await pause(3200);
    mark('stop');
    ended = true;
  } finally {
    onAir = false;
    sampling = false;
    await sampler;
    terminal.close();
    if (!ended) await page.screenshot({ path: `${out}/failure.png` }).catch(() => undefined);
    writeFileSync(`${out}/events.json`, JSON.stringify({ t0, viewport: size, mode, ended, rehearsal: flow.rehearsal === true,
      flow: { id: flow.id, title: flow.title, subtitle: flow.subtitle, models: flow.models !== false, shows: flow.shows ?? [], ownStack: flow.ownStack === true }, builtHead, steps: results, events }, null, 2));
    await context.close();
    const video = page.video();
    if (video) await video.saveAs(`${out}/raw.webm`).then(() => video.delete()).catch(() => undefined);
  }
  return results;
}
