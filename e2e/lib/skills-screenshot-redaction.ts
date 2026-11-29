import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { test as base, type BrowserContext, type Page } from '@playwright/test';

// Trace attributes, chips and tooltips can contain arbitrary text without any
// identifying markup. Mask text by default; leave only fixed UI captions. This
// keeps dialogs, checkbox states, disabled buttons and overlays diagnosable.
const captions = ['Apply', 'Cancel', 'Close', 'Display', 'Custom Columns', 'Add custom columns', 'Skills', 'Agent', 'Context'];
const privateText = `xpath=//*[not(starts-with(local-name(), 'x-pw-')) and (contains(local-name(), '-') or text()[normalize-space() and not(${captions.map(s => `normalize-space(.)="${s}"`).join(' or ')})])]`;

export async function maskedScreenshot(page: Page) {
  // Text can overflow its bounding box (or have no box, e.g. display:contents).
  // Suppress all original glyphs, including newly rendered ones. Draw only
  // literal, known captions, never text or attribute values from the page.
  await page.locator('button, span, label, h1, h2, h3, h4, h5, h6, p').evaluateAll((elements, safe) => {
    for (const el of elements) {
      const caption = el.textContent?.trim();
      if (caption && safe.includes(caption) && [...el.childNodes].some(n => n.nodeType === Node.TEXT_NODE && n.textContent?.trim() === caption))
        el.setAttribute('data-e2e-safe-caption', caption);
    }
  }, captions);
  return page.screenshot({
    timeout: 3000,
    mask: [page.locator('input:not([type="checkbox"]):not([type="radio"]), textarea, select, [contenteditable], iframe, img, video, canvas, object, embed, svg text, svg image'), page.locator(privateText)],
    style: `*, *::before, *::after, *::marker { -webkit-text-fill-color: transparent !important; text-shadow: none !important; background-image: none !important }
      *::before, *::after { content: none !important } :host { opacity: 0 !important }
      [data-e2e-safe-caption] { position: relative }
      ${captions.map(s => `[data-e2e-safe-caption="${s}"]::after { content: "${s}" !important; position: absolute; inset: 0; display: grid; place-items: center; -webkit-text-fill-color: currentColor !important }`).join('\n')}`,
  });
}

type TrackedContext = {
  context: BrowserContext;
  close: BrowserContext['close'];
  closeOptions?: Parameters<BrowserContext['close']>[0];
};
type CaptureState = { contexts: Set<TrackedContext> };
let activeCapture: CaptureState | undefined;

function shouldCapture(info: { expectedStatus: string; status?: string }) {
  return info.expectedStatus === 'passed' && (info.status === 'failed' || info.status === 'timedOut');
}

const directory = process.env.SKILLS_FAILURE_SCREENSHOT_DIR;
export const test = base.extend<{ skillsFailureScreenshot: void }>({
  // This is a worker fixture, but it is not automatic. It therefore starts the
  // browser only for tests that already request browser, page, or context.
  browser: [async ({ browser }, use) => {
    if (!directory) return use(browser);
    const original = browser.newContext;
    browser.newContext = async (options) => {
      const context = await original.call(browser, options);
      const capture = activeCapture;
      if (!capture) return context;
      const tracked: TrackedContext = { context, close: context.close };
      capture.contexts.add(tracked);
      context.close = async options => {
        if (!tracked.closeOptions) tracked.closeOptions = options;
        // Defer the real close until the test status is known. Passing tests do
        // not pay for a screenshot, while failed self-owned contexts remain live.
      };
      return context;
    };
    try {
      await use(browser);
    } finally {
      browser.newContext = original;
    }
  }, { scope: 'worker' }],
  skillsFailureScreenshot: [async ({}, use, info) => {
    if (!directory) return use();
    const capture: CaptureState = { contexts: new Set() };
    activeCapture = capture;
    try {
      await use();
    } finally {
      try {
        if (shouldCapture(info)) {
          const id = /^(SKILLS-E2E-\d+|OBS-E2E-\d+):/.exec(info.title)?.[1] ?? info.testId;
          let n = 0;
          for (const { context } of capture.contexts) {
            const sequence = ++n;
            const page = context.pages().at(-1);
            if (page && !page.isClosed()) {
              const image = await maskedScreenshot(page).catch(() => undefined);
              if (image && /^[\w-]+$/.test(id)) await writeFile(join(directory, `${id}-${sequence}.png`), image);
            }
          }
        }
      } finally {
        for (const tracked of capture.contexts) {
          tracked.context.close = tracked.close;
          await tracked.close.call(tracked.context, tracked.closeOptions).catch(() => undefined);
        }
        activeCapture = undefined;
      }
    }
  }, { auto: Boolean(directory) }],
});
