// Shared record-only helpers for the OME-146 pre-walk flows. A flow walks a
// demo step at each viewport, saves one screenshot per step and viewport, and
// records what a reviewer needs to score it. Nothing here fails on product
// behaviour: a missing target is an observation, not a test failure.
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import type { BrowserContext, Locator, Page } from "@playwright/test";

export const OUT_ROOT = fileURLToPath(
  new URL("../../../docs/ux/ome146-pre/", import.meta.url),
);

export const WALK_VIEWPORTS = [
  { width: 1440, height: 900, theme: "light" },
  { width: 390, height: 844, theme: "light" },
  { width: 1440, height: 900, theme: "dark" },
] as const;
export type WalkViewport = (typeof WALK_VIEWPORTS)[number];

export type StepFacts = {
  step: string;
  viewport: string;
  url: string;
  reached: string[];
  observations: string[];
  toasts: string[];
  pageErrors: string[];
  failedRequests: string[];
  horizontalOverflowPx: number;
  shots: string[];
};

export const vpLabel = (v: WalkViewport) => `${v.width}x${v.height}-${v.theme}`;

/** One area's facts file at docs/ux/ome146-pre/<area>/facts.json. */
export function areaRecorder(area: string, arm: string) {
  const out = join(OUT_ROOT, area);
  mkdirSync(out, { recursive: true });
  const steps: StepFacts[] = [];
  const seeds: Record<string, unknown> = {};
  const issues: string[] = [];
  const save = () =>
    writeFileSync(
      join(out, "facts.json"),
      `${JSON.stringify({ area, arm, seeds, issues, steps }, null, 2)}\n`,
    );
  save();
  return { out, steps, seeds, issues, save };
}

/** A fresh page at the viewport with the theme preference and a toast log. */
export async function openWalkPage(
  context: BrowserContext,
  viewport: WalkViewport,
) {
  const page = await context.newPage();
  await page.setViewportSize({
    width: viewport.width,
    height: viewport.height,
  });
  await page.addInitScript((mode) => {
    localStorage.setItem("settings", JSON.stringify({ themeMode: mode }));
    const messages: string[] = [];
    Object.assign(window, { ome146PreToasts: messages });
    const selector =
      ".notistack-SnackbarContainer #notistack-snackbar, [role='alert']";
    new MutationObserver(() => {
      for (const el of document.querySelectorAll(selector)) {
        const text = el.textContent?.replace(/\s+/g, " ").trim();
        if (text && !messages.includes(text)) messages.push(text);
      }
    }).observe(document, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  }, viewport.theme);
  return page;
}

/**
 * Walk one step at one viewport. `fn` drives the page and calls `shot(name)`
 * at each state worth scoring. Errors inside `fn` are recorded, never thrown.
 */
export async function walkStep(
  context: BrowserContext,
  rec: ReturnType<typeof areaRecorder>,
  step: string,
  viewport: WalkViewport,
  fn: (w: {
    page: Page;
    shot: (name: string) => Promise<void>;
    reach: (label: string) => void;
    note: (text: string) => void;
    wait: (
      locator: Locator,
      label: string,
      timeout?: number,
    ) => Promise<boolean>;
    click: (locator: Locator, label: string) => Promise<boolean>;
  }) => Promise<void>,
) {
  const page = await openWalkPage(context, viewport);
  const facts: StepFacts = {
    step,
    viewport: vpLabel(viewport),
    url: "",
    reached: [],
    observations: [],
    toasts: [],
    pageErrors: [],
    failedRequests: [],
    horizontalOverflowPx: 0,
    shots: [],
  };
  page.on("pageerror", (e) =>
    facts.pageErrors.push(String(e.message).slice(0, 300)),
  );
  page.on("response", (r) => {
    if (
      r.status() >= 400 &&
      /\/(api|model-hub|tracer|accounts|v1)\//.test(r.url())
    )
      facts.failedRequests.push(
        `${r.status()} ${r.request().method()} ${new URL(r.url()).pathname}`,
      );
  });
  const shot = async (name: string) => {
    await page.waitForTimeout(400);
    const file = `${step}-${vpLabel(viewport)}-${name}.png`;
    try {
      await page.screenshot({
        path: join(rec.out, file),
        animations: "disabled",
        timeout: 8_000,
      });
      facts.shots.push(file);
    } catch {
      facts.observations.push(`${name}: screenshot did not complete`);
    }
    facts.horizontalOverflowPx = Math.max(
      facts.horizontalOverflowPx,
      await page
        .evaluate(
          () =>
            document.documentElement.scrollWidth -
            document.documentElement.clientWidth,
        )
        .catch(() => 0),
    );
  };
  const wait = async (locator: Locator, label: string, timeout = 10_000) => {
    try {
      await locator.first().waitFor({ state: "visible", timeout });
      facts.reached.push(label);
      return true;
    } catch {
      facts.observations.push(`${label}: not visible within ${timeout} ms`);
      return false;
    }
  };
  const click = async (locator: Locator, label: string) => {
    try {
      await locator.first().click({ timeout: 5_000 });
      facts.reached.push(label);
      return true;
    } catch {
      facts.observations.push(
        `${label}: target missing, disabled or not hittable`,
      );
      return false;
    }
  };
  try {
    await fn({
      page,
      shot,
      reach: (label) => facts.reached.push(label),
      note: (text) => facts.observations.push(text),
      wait,
      click,
    });
  } catch (error) {
    facts.observations.push(
      `step error: ${String((error as Error)?.message ?? error).slice(0, 400)}`,
    );
    await shot("error-state").catch(() => undefined);
  }
  facts.url = page.url();
  facts.toasts = await page
    .evaluate(
      () =>
        (window as unknown as { ome146PreToasts?: string[] }).ome146PreToasts ??
        [],
    )
    .catch(() => []);
  rec.steps.push(facts);
  rec.save();
  await page.close();
  return facts;
}
