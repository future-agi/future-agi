// pw_pass.mjs --cell <id> --tree <TREE> --out <pw.json>
// The timing pass of one walk (Playwright 1.48.2 Chromium, a NEW browser context = empty cache and
// storage), separate from the Lighthouse pass so its observers never run inside the audited page.
// Based on the earlier kit2 timing2.mjs / jsbytes3.mjs (both ran on a VM).
// Records: every request (method, url, type, start/end ms since navigation start = page timeOrigin,
// status, failure), FCP/LCP observers, a 25 ms text poll (trace rows "customer-support-agent run";
// voice rows "voice-call-row" or kit2's "Call Details ... Completed"), the Resource Timing entries of the
// project-detail GETs, the main-frame navigation count, the final URL, and a localStorage snapshot
// read after the window ends. The JS-bytes window ends at windowEndEpochMs:
//   trace cells: 3 s after the first list response finished (kit2 jsbytes3 window; list cap 25 s),
//                and at least 2.5 s after rows are visible with no list request in flight (cap 20 s);
//   auth cells:  3 s after the load event plus 1 s with no request in flight (cap 15 s).
// Exit 0 when the JSON was written (validity is judged by parse_walk.py); exit 1 on a harness error.
import { chromium } from "playwright";
import fs from "fs";

const argv = process.argv.slice(2);
const arg = (k) => { const i = argv.indexOf(`--${k}`); if (i < 0 || i + 1 >= argv.length) throw new Error(`missing --${k}`); return argv[i + 1]; };
const cellId = arg("cell"), tree = arg("tree"), out = arg("out");
const cfg = JSON.parse(fs.readFileSync(new URL("./cells.json", import.meta.url), "utf8"));
const cell = cfg.cells.find((c) => c.id === cellId);
if (!cell) throw new Error(`unknown cell ${cellId}`);
if (!cfg.trees[tree]) throw new Error(`unknown tree ${tree}`);
const origin = `http://127.0.0.1:${cfg.trees[tree].port}`;
const api = cfg.api_origin;
const isTrace = cell.kind === "trace";
const path = isTrace ? `/dashboard/observe/${cfg.fixtures[cell.project]}/llm-tracing` : cell.path;
const seed = {};
if (isTrace) {
  seed[cfg.token_key] = cfg.token;
  if (cell.hint) seed[cfg.hint_key] = JSON.stringify({ [cfg.fixtures[cell.hint.project]]: cell.hint.source });
}
// Viewports match the Lighthouse screen emulation of each form factor.
const ctxOpts = cell.ff === "mobile"
  ? { viewport: { width: 412, height: 823 }, deviceScaleFactor: 1.75, isMobile: true, hasTouch: true }
  : { viewport: { width: 1350, height: 940 }, deviceScaleFactor: 1 };

const initScript = ({ seed, isTrace }) => {
  try { performance.setResourceTimingBufferSize(5000); } catch {}
  try { if (location.origin !== "null") for (const [k, v] of Object.entries(seed)) localStorage.setItem(k, v); } catch {}
  window.__h = { lcp: [], fcp: null, text: [], writes: [] };
  // Log every localStorage.setItem the page makes after the seed (as the behavior-r3 control did).
  try {
    const write = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      try { if (this === window.localStorage) window.__h.writes.push({ t: performance.now(), key: String(key), value: String(value).slice(0, 2000) }); } catch {}
      return write.call(this, key, value);
    };
  } catch {}
  try {
    new PerformanceObserver((l) => { for (const e of l.getEntries()) window.__h.lcp.push({ t: e.startTime, size: e.size, el: e.element ? (e.element.tagName + "." + String(e.element.className || "").slice(0, 60) + " " + (e.element.textContent || "").slice(0, 40)) : null }); }).observe({ type: "largest-contentful-paint", buffered: true });
    new PerformanceObserver((l) => { for (const e of l.getEntries()) if (e.name === "first-contentful-paint") window.__h.fcp = e.startTime; }).observe({ type: "paint", buffered: true });
  } catch {}
  if (isTrace) {
    let last = "";
    setInterval(() => {
      const txt = (document.body && document.body.innerText) || "";
      const s = (txt.includes("customer-support-agent run") ? "T" : "-") + (txt.includes("voice-call-row") || /Call Details[\s\S]*Completed/.test(txt) ? "V" : "-");
      if (s !== last) { window.__h.text.push({ t: performance.now(), s }); last = s; }
    }, 25);
  }
};

const isList = (u) => /\/tracer\/trace\/list_traces_of_session\/|\/tracer\/trace\/list_voice_calls\/|\/tracer\/observation-span\/list_spans_observe\//.test(u);
const browser = await chromium.launch();
const result = { cell: cellId, tree, path, seed, ff: cell.ff, ok: false };
try {
  const ctx = await browser.newContext(ctxOpts);
  await ctx.addInitScript(initScript, { seed, isTrace });
  const page = await ctx.newPage();
  const recs = new Map();
  let mainNavs = 0;
  const pageErrors = [];
  page.on("framenavigated", (f) => { if (f === page.mainFrame()) mainNavs += 1; });
  page.on("pageerror", (e) => pageErrors.push(String(e).slice(0, 300)));
  page.on("request", (r) => { recs.set(r, { url: r.url(), method: r.method(), type: r.resourceType(), start: Date.now(), end: null, status: null, failed: null }); });
  page.on("response", (r) => { const x = recs.get(r.request()); if (x) x.status = r.status(); });
  page.on("requestfinished", (r) => { const x = recs.get(r); if (x) x.end = Date.now(); });
  page.on("requestfailed", (r) => { const x = recs.get(r); if (x) { x.end = Date.now(); x.failed = r.failure()?.errorText || "failed"; } });
  const navStart = Date.now();
  await page.goto(origin + path, { waitUntil: "load", timeout: 60000 });
  const loadAt = Date.now();
  const inflight = () => [...recs.values()].filter((x) => x.end == null);
  if (isTrace) {
    const capList = Date.now() + 25000;
    let firstListEnd = null;
    while (Date.now() < capList) {
      const done = [...recs.values()].filter((x) => isList(x.url) && x.end != null);
      if (done.length) { firstListEnd = Math.min(...done.map((x) => x.end)); break; }
      await page.waitForTimeout(50);
    }
    const capSettle = Date.now() + 20000;
    let settledAt = null;
    while (Date.now() < capSettle) {
      const pending = [...recs.values()].some((x) => isList(x.url) && x.end == null);
      const shown = await page.evaluate(() => (window.__h.text.at(-1)?.s || "--") !== "--").catch(() => false);
      if (!pending && shown) { settledAt = Date.now(); break; }
      await page.waitForTimeout(50);
    }
    const until = Math.max((firstListEnd ?? Date.now()) + 3000, (settledAt ?? Date.now()) + 2500);
    while (Date.now() < until) await page.waitForTimeout(50);
    result.firstListEndEpochMs = firstListEnd;
    result.settledEpochMs = settledAt;
  } else {
    const cap = Date.now() + 15000;
    let quietSince = null;
    while (Date.now() < cap) {
      if (inflight().length === 0) { quietSince ??= Date.now(); if (Date.now() - quietSince >= 1000) break; } else quietSince = null;
      await page.waitForTimeout(50);
    }
    const until = Date.now() + 3000;
    while (Date.now() < until) await page.waitForTimeout(50);
  }
  result.windowEndEpochMs = Date.now();
  const v = await page.evaluate((projectRe) => {
    const re = new RegExp(projectRe);
    return {
      href: location.href,
      timeOrigin: performance.timeOrigin,
      h: window.__h,
      detailRT: performance.getEntriesByType("resource").filter((e) => re.test(new URL(e.name).pathname)).map((e) => ({ name: e.name, startTime: e.startTime, responseEnd: e.responseEnd, initiatorType: e.initiatorType })),
      storage: Object.fromEntries(Object.keys(localStorage).sort().map((k) => [k, localStorage.getItem(k)])),
      inputs: document.querySelectorAll("input").length,
      passwordInputs: document.querySelectorAll("input[type=password]").length,
      forms: document.querySelectorAll("form").length,
      textHead: ((document.body && document.body.innerText) || "").slice(0, 1500),
    };
  }, "^/tracer/project/[0-9a-f-]{36}/$");
  const rel = (t) => (t == null ? null : t - v.timeOrigin);
  const all = [...recs.values()].map((x) => ({ method: x.method, url: x.url, type: x.type, status: x.status, failed: x.failed, start: rel(x.start), end: rel(x.end) })).sort((a, b) => a.start - b.start);
  const firstText = (c) => { const e = (v.h?.text || []).find((x) => x.s.includes(c)); return e ? e.t : null; };
  Object.assign(result, {
    ok: true, navStartEpochMs: navStart, loadEpochMs: loadAt, timeOrigin: v.timeOrigin, finalHref: v.href, mainNavs, pageErrors,
    fcp: v.h?.fcp ?? null, lcpEntries: v.h?.lcp || [], lcp: (v.h?.lcp || []).at(-1)?.t ?? null,
    text: v.h?.text || [], traceTextFirst: isTrace ? firstText("T") : null, voiceTextFirst: isTrace ? firstText("V") : null,
    storageWrites: v.h?.writes || [],
    detailRT: v.detailRT, storage: v.storage, inputs: v.inputs, passwordInputs: v.passwordInputs, forms: v.forms, textHead: v.textHead,
    requests: all, apiRequests: all.filter((r) => r.url.startsWith(api + "/")),
  });
  await ctx.close();
} catch (e) {
  result.error = String(e && e.stack ? e.stack : e).slice(0, 2000);
} finally {
  await browser.close().catch(() => {});
}
fs.writeFileSync(out, JSON.stringify(result, null, 1));
if (!result.ok) { console.error(`pw failed ${cellId} ${tree}: ${result.error}`); process.exit(1); }
console.log(`pw ok ${cellId} ${tree}`);
