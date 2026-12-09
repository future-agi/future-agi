// O28 L-06-13 harness: mount the real Observe Spans/Traces grid from a frontend
// checkout in headless Chromium at phone widths and measure where the
// Timestamp cells land after scrolling the centre viewport to the column.
//
// usage: node pager.mjs <frontend_dir> <out_dir>
// Starts an in-process Vite dev server (root = frontend_dir, the checkout's
// own vite.config.js minus eslint-checker/sentry), drives it with the global
// Playwright, writes <out_dir>/pager.json + PNGs, closes everything.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const HARNESS = path.dirname(fileURLToPath(import.meta.url));
const [frontendArg, outArg] = process.argv.slice(2);
if (!frontendArg || !outArg) {
  console.error("usage: node measure.mjs <frontend_dir> <out_dir>");
  process.exit(2);
}
const FRONTEND = fs.realpathSync(path.resolve(frontendArg));
const OUT = path.resolve(outArg);
fs.mkdirSync(OUT, { recursive: true });

const MODES = [
  { width: 390, height: 844 },
  { width: 1440, height: 900 },
];
const GRIDS = ["traces"];
const TOL = 1.5;
const API_PREFIX = "/__o28api";
const PROJECT_ID = "11111111-2222-4333-8444-555555555555";

// ---------------------------------------------------------------- mock data
const STARTS = Array.from({ length: 100 }, (_, i) =>
  new Date(Date.UTC(2026, 10, 28, 19, 41, 53 - i)).toISOString(),
);
const LONG =
  "walk4-child-llm-answer-generation-with-retrieval-and-review-mx057otr";
const cfg = (id, name, visible = true) => ({
  id,
  name,
  is_visible: visible,
  group_by: null,
});
const SPAN_CONFIG = [
  cfg("span_name", "Span Name"),
  cfg("status", "Status"),
  cfg("start_time", "Timestamp"),
  cfg("input", "Input"),
  cfg("output", "Output"),
  cfg("latency_ms", "Duration"),
  cfg("total_tokens", "Tokens"),
  cfg("cost", "Total Cost"),
  cfg("model", "Model"),
  cfg("span_id", "Span Id", false),
  cfg("trace_id", "Trace Id", false),
  cfg("prompt_tokens", "Prompt Tokens", false),
  cfg("completion_tokens", "Completion Tokens", false),
  cfg("provider", "Provider", false),
];
const TRACE_CONFIG = [
  cfg("trace_name", "Trace Name"),
  cfg("input", "Input"),
  cfg("output", "Output"),
  cfg("start_time", "Timestamp"),
  cfg("status", "Status"),
  cfg("latency", "Latency"),
  cfg("total_tokens", "Tokens"),
  cfg("cost", "Total Cost"),
  cfg("model", "Model"),
  cfg("tags", "Tags"),
  cfg("user_id", "User Id"),
  cfg("trace_id", "Trace Id", false),
  cfg("prompt_tokens", "Prompt Tokens", false),
  cfg("completion_tokens", "Completion Tokens", false),
  cfg("provider", "Provider", false),
  cfg("session_id", "Session Id", false),
];
const hex = (n, i) => (i + 1).toString(16).padStart(n, "0");
const spanRows = STARTS.map((start, i) => ({
  project_id: PROJECT_ID,
  trace_id: `9f1c2d3e4b5a69788796a5b4c3d2e1${hex(2, i)}`,
  span_id: `a1b2c3d4e5f60${hex(3, i)}`,
  span_name: i % 2 ? LONG : "walk4-root-agent-run-mx057otr",
  observation_type: "llm",
  status: i === 3 ? "ERROR" : "OK",
  start_time: start,
  input:
    "What is the refund policy for annual plans bought through a reseller?",
  output:
    "Annual plans bought through a reseller are refunded by the reseller.",
  latency_ms: 1234 + i * 17,
  total_tokens: 812 + i,
  prompt_tokens: 600,
  completion_tokens: 212 + i,
  cost: 0.00421,
  model: "gpt-4o-mini",
  provider: "openai",
}));
const traceRows = STARTS.map((start, i) => ({
  project_id: PROJECT_ID,
  trace_id: `9f1c2d3e4b5a69788796a5b4c3d2e1${hex(2, i)}`,
  trace_name: i % 2 ? LONG : "walk4-root-agent-run-mx057otr",
  input:
    "What is the refund policy for annual plans bought through a reseller?",
  output:
    "Annual plans bought through a reseller are refunded by the reseller.",
  start_time: start,
  status: i === 3 ? "ERROR" : "OK",
  latency: 1234 + i * 17,
  total_tokens: 812 + i,
  prompt_tokens: 600,
  completion_tokens: 212 + i,
  cost: 0.00421,
  model: "gpt-4o-mini",
  tags: [],
  user_id: "walk-user-1",
  session_id: null,
  provider: "openai",
}));
const listBody = (table, config) => ({
  status: true,
  result: {
    metadata: {
      total_rows: table.length,
      total_rows_exact: table.length,
      total_rows_is_lower_bound: false,
      has_more: true,
      next_cursor: "cursor-next",
      query_complete: true,
      query_status: "complete",
    },
    table,
    config,
  },
});

// ---------------------------------------------------------------- vite
const harnessHtml = `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>o28 harness</title>
    <script>window.__FUTURE_AGI_CONFIG__ = { VITE_HOST_API: location.origin + ${JSON.stringify(API_PREFIX)} };</script>
  </head>
  <body>
    <div id="root"></div>
    <script type="module" src="/@fs${path.join(HARNESS, "app/main.jsx")}"></script>
  </body>
</html>`;

function harnessPlugin() {
  const stub = path.join(HARNESS, "stubs/NullDrawer.jsx");
  const fromApp = path.join(FRONTEND, "src/main.jsx");
  return {
    name: "o28-harness",
    enforce: "pre",
    async resolveId(source, importer, options) {
      if (!importer) return null;
      const imp = importer.split("?")[0];
      // Bare packages imported by harness files resolve from the checkout.
      if (
        imp.startsWith(HARNESS) &&
        !/^[./\0]/.test(source) &&
        !source.startsWith("/@")
      ) {
        return this.resolve(source, fromApp, { ...options, skipSelf: true });
      }
      if (/LLMTracing(Span|Trace)DetailDrawer(\.jsx)?$/.test(source)) {
        const r = await this.resolve(source, importer, {
          ...options,
          skipSelf: true,
        });
        if (
          r &&
          /sections\/projects\/LLMTracing\/LLMTracing(Span|Trace)DetailDrawer\.jsx$/.test(
            r.id,
          )
        )
          return stub;
        return r;
      }
      return null;
    },
    configureServer(server) {
      server.middlewares.use(async (req, res, next) => {
        if (!req.url || !req.url.startsWith("/o28-harness.html")) return next();
        try {
          const html = await server.transformIndexHtml(req.url, harnessHtml);
          res.setHeader("Content-Type", "text/html");
          res.end(html);
        } catch (e) {
          next(e);
        }
      });
    },
  };
}

async function startVite() {
  process.chdir(FRONTEND); // the checkout's vite.config.js resolves src/ from cwd
  const require = createRequire(path.join(FRONTEND, "package.json"));
  const vitePkg = path.dirname(require.resolve("vite/package.json"));
  const vite = await import(
    pathToFileURL(path.join(vitePkg, "dist/node/index.js"))
  );
  const loaded = (
    await import(pathToFileURL(path.join(FRONTEND, "vite.config.js")))
  ).default;
  const base =
    typeof loaded === "function"
      ? await loaded({ command: "serve", mode: "development" })
      : loaded;
  const plugins = base.plugins
    .flat(Infinity)
    .filter(Boolean)
    .filter((p) => !/checker|sentry/i.test(p.name || ""));
  const key = crypto
    .createHash("sha1")
    .update(FRONTEND)
    .digest("hex")
    .slice(0, 10);
  const work = path.join(HARNESS, ".cache", key);
  const envDir = path.join(work, "env"); // no checkout .env files are loaded
  fs.mkdirSync(envDir, { recursive: true });
  const allow = [FRONTEND, HARNESS];
  const nm = path.join(FRONTEND, "node_modules");
  if (fs.existsSync(nm)) allow.push(fs.realpathSync(nm));
  const server = await vite.createServer({
    configFile: false,
    root: FRONTEND,
    envDir,
    mode: "development",
    cacheDir: path.join(work, "vite-deps"),
    logLevel: process.env.O28_VITE_LOG || "warn",
    clearScreen: false,
    define: base.define,
    resolve: base.resolve,
    plugins: [harnessPlugin(), ...plugins],
    optimizeDeps: {
      ...(base.optimizeDeps || {}),
      entries: [path.join(HARNESS, "app/main.jsx")],
    },
    server: {
      host: "127.0.0.1",
      port: 0,
      strictPort: false,
      hmr: false,
      watch: { ignored: ["**/*"] },
      fs: { strict: true, allow },
    },
  });
  await server.listen();
  const addr = server.httpServer.address();
  return { server, url: `http://127.0.0.1:${addr.port}`, vite: vite.version };
}

// ---------------------------------------------------------------- browser side
async function measureInPage(colId) {
  const raf = () =>
    new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rect = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {
      left: r.left,
      right: r.right,
      top: r.top,
      bottom: r.bottom,
      width: r.width,
      height: r.height,
    };
  };
  const g = document.querySelector(".ag-root-wrapper");
  const body = g.querySelector(".ag-center-cols-viewport");
  const bar = g.querySelector(".ag-body-horizontal-scroll-viewport");
  const controller = bar && bar.scrollWidth > bar.clientWidth ? bar : body;
  const scroll = async (x) => {
    controller.scrollLeft = x;
    await raf();
    await sleep(200);
    await raf();
    return {
      max: controller.scrollWidth - controller.clientWidth,
      requested: x,
    };
  };
  const hdrSel = `.ag-header-viewport .ag-header-cell[col-id="${colId}"]`;
  let state = await scroll(0);
  const unscrolledHeader = rect(g.querySelector(hdrSel));
  const w = body.getBoundingClientRect().width;
  for (
    let x = state.max;
    !g.querySelector(hdrSel) && x >= 0;
    x -= Math.max(50, w / 2)
  ) {
    state = await scroll(x);
    if (x === 0) break;
  }
  let target = g.querySelector(hdrSel);
  let delta = null;
  if (target) {
    // As in the walk: column's left offset = body scrollLeft + header delta.
    delta =
      target.getBoundingClientRect().left -
      target.closest(".ag-header-viewport").getBoundingClientRect().left;
    state = await scroll(Math.max(body.scrollLeft + delta, 0));
    target = g.querySelector(hdrSel);
  }
  const viewport = rect(body);
  const textRuns = (el) => {
    if (!el) return [];
    const range = document.createRange();
    range.selectNodeContents(el);
    return Array.from(range.getClientRects(), (r) => ({
      left: r.left,
      right: r.right,
      top: r.top,
      bottom: r.bottom,
      width: r.width,
      height: r.height,
    }));
  };
  const lineCount = (runs) =>
    new Set(runs.filter((r) => r.width > 0).map((r) => Math.round(r.top))).size;
  const headerLabel = target
    ? Array.from(target.querySelectorAll("*")).find(
        (n) =>
          n.childElementCount === 0 && /Timestamp/.test(n.textContent || ""),
      )
    : null;
  const cells = Array.from(
    g.querySelectorAll(`.ag-center-cols-container [col-id="${colId}"]`),
  )
    .filter((c) => {
      const r = c.getBoundingClientRect();
      return (
        r.bottom > viewport.top + 0.5 &&
        r.top < viewport.bottom - 0.5 &&
        r.width > 0
      );
    })
    .map((c) => {
      const time = c.querySelector("time");
      const cs = time ? getComputedStyle(time) : null;
      const runs = textRuns(time);
      const parts = time
        ? Array.from(time.children).map((s) => ({
            text: s.textContent,
            rect: rect(s),
            scrollWidth: s.scrollWidth,
            clientWidth: s.clientWidth,
            lines: lineCount(textRuns(s)),
          }))
        : [];
      const cr = rect(c);
      const tr = rect(time);
      return {
        rowId: c.closest(".ag-row")?.getAttribute("row-id"),
        rect: cr,
        text: (time || c).innerText.replace(/\s+/g, " ").trim(),
        textLines: (time || c).innerText
          .split("\n")
          .map((s) => s.trim())
          .filter(Boolean),
        time: time
          ? {
              rect: tr,
              datetime: time.getAttribute("datetime"),
              scrollWidth: time.scrollWidth,
              clientWidth: time.clientWidth,
              overflows: time.scrollWidth > time.clientWidth,
              whiteSpace: cs.whiteSpace,
              textOverflow: cs.textOverflow,
              display: cs.display,
              font: cs.font,
              lines: lineCount(runs),
              wraps: lineCount(runs) > 1,
              runs,
              parts,
              insideCell:
                tr.left >= cr.left - 0.5 && tr.right <= cr.right + 0.5,
              insideViewport:
                tr.left >= viewport.left - TOL_ &&
                tr.right <= viewport.right + TOL_,
            }
          : null,
      };
    });
  const api = window.__O28?.gridRef?.current?.api;
  const col = api?.getColumn?.(colId);
  const def = col?.getColDef?.() || {};
  return {
    scroll: {
      ...state,
      delta,
      scrollLeft: body.scrollLeft,
      scrollbarLeft: bar?.scrollLeft ?? null,
      headerScrollLeft:
        g.querySelector(".ag-header-viewport")?.scrollLeft ?? null,
      controller:
        controller === bar ? "horizontal-scrollbar" : "centre-viewport",
    },
    centreViewport: viewport,
    headerViewport: rect(g.querySelector(".ag-header-viewport")),
    pinnedLeft: rect(g.querySelector(".ag-pinned-left-cols-container")),
    pinnedLeftHeader: rect(g.querySelector(".ag-pinned-left-header")),
    gridRoot: rect(g),
    header: target
      ? {
          rect: rect(target),
          text: target.innerText.trim(),
          labelRect: rect(headerLabel),
          unscrolledRect: unscrolledHeader,
        }
      : null,
    column: col
      ? {
          actualWidth: col.getActualWidth(),
          minWidth: def.minWidth ?? null,
          maxWidth: def.maxWidth ?? null,
          initialWidth: def.initialWidth ?? null,
          flex: def.flex ?? null,
          resizable: def.resizable ?? null,
        }
      : null,
    columnOrder:
      api
        ?.getAllDisplayedColumns?.()
        .map(
          (c) =>
            `${c.getColId()}:${c.getActualWidth()}${c.getPinned() ? "(pinned)" : ""}`,
        ) ?? null,
    cells,
    rowCount: g.querySelectorAll(".ag-center-cols-container .ag-row[row-id]")
      .length,
    isPhoneMedia: matchMedia("(max-width:599.95px)").matches,
    docWidth: document.documentElement.scrollWidth,
    errors: window.__O28?.errors || [],
  };
}

// ---------------------------------------------------------------- run
async function runOne(browser, url, mode, apiLog) {
  const context = await browser.newContext({
    viewport: { width: mode.width, height: mode.height },
    deviceScaleFactor: 1,
    timezoneId: "UTC",
    colorScheme: "light",
    locale: "en-US",
  });
  const page = await context.newPage();
  const consoleErrors = [];
  page.on("console", (m) => {
    if (m.type() === "error") consoleErrors.push(m.text().slice(0, 500));
  });
  page.on("pageerror", (e) =>
    consoleErrors.push(`pageerror: ${String(e.stack || e).slice(0, 800)}`),
  );
  await page.route(`**${API_PREFIX}/**`, async (route) => {
    const req = route.request();
    const u = new URL(req.url());
    const p = u.pathname.slice(API_PREFIX.length);
    let status = 200;
    let body;
    if (p.startsWith("/tracer/trace/list_traces_of_session"))
      body = listBody(traceRows, TRACE_CONFIG);
    else {
      status = 404;
      body = { status: false, result: "not mocked by pager harness" };
    }
    apiLog.push(`traces@${mode.width} ${req.method()} ${p} -> ${status}`);
    await route.fulfill({
      status,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
  const result = { check: "pager", width: mode.width, height: mode.height };
  try {
    await page.goto(`${url}/o28-harness.html?grid=traces`, {
      waitUntil: "domcontentloaded",
      timeout: 180000,
    });
    const deadline = Date.now() + 240000;
    let ready = false;
    while (!ready && Date.now() < deadline) {
      try {
        ready = await page.evaluate(() =>
          window.__O28?.bootFailed
            ? "boot-failed"
            : document.querySelectorAll(
                ".ag-center-cols-container .ag-row[row-id]",
              ).length >= 6 &&
              !document.querySelector(".ag-overlay-loading-center"),
        );
      } catch {
        ready = false;
      }
      if (ready === "boot-failed") break;
      if (!ready) await page.waitForTimeout(500);
    }
    if (ready !== true) {
      result.error =
        ready === "boot-failed"
          ? "harness boot failed"
          : "grid rows never rendered";
      result.errors = await page
        .evaluate(() => window.__O28?.errors || [])
        .catch(() => []);
      return result;
    }
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(1000);
    await page.evaluate(() => {
      const candidates = [
        ...document.querySelectorAll(
          ".ag-body-viewport, .ag-center-cols-viewport, .ag-body-vertical-scroll-viewport",
        ),
      ];
      const target =
        candidates.find((el) => el.scrollHeight > el.clientHeight) ||
        candidates[0];
      if (target) {
        target.scrollTop = target.scrollHeight;
        target.dispatchEvent(new Event("scroll", { bubbles: true }));
      }
    });
    await page.waitForTimeout(800);
    result.measurement = await page.evaluate(() => {
      const rect = (selector) => {
        const el = document.querySelector(selector);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {
          left: r.left,
          right: r.right,
          top: r.top,
          bottom: r.bottom,
          width: r.width,
          height: r.height,
        };
      };
      const next = document.querySelector('[aria-label="Next page"]');
      const assistant = document.querySelector(
        '[aria-label="Ask the AI assistant"]',
      );
      const nr = next?.getBoundingClientRect() || null;
      const ar = assistant?.getBoundingClientRect() || null;
      const hit = nr
        ? document.elementFromPoint(
            nr.left + nr.width / 2,
            nr.top + nr.height / 2,
          )
        : null;
      return {
        viewport: { width: innerWidth, height: innerHeight },
        next: rect('[aria-label="Next page"]'),
        assistant: rect('[aria-label="Ask the AI assistant"]'),
        hint: rect('[data-hint="falcon-ask-ai"]'),
        hitAtNextCenter: hit
          ? {
              tag: hit.tagName,
              ariaLabel: hit.getAttribute("aria-label"),
              text: (hit.textContent || "").trim().slice(0, 80),
            }
          : null,
        insideWindow:
          !!nr &&
          nr.left >= -1.5 &&
          nr.top >= -1.5 &&
          nr.right <= innerWidth + 1.5 &&
          nr.bottom <= innerHeight + 1.5,
        hitNext: Boolean(next && hit && (hit === next || next.contains(hit))),
        centerScroll: (() => {
          const c =
            [
              ...document.querySelectorAll(
                ".ag-body-viewport, .ag-center-cols-viewport, .ag-body-vertical-scroll-viewport",
              ),
            ].find((el) => el.scrollHeight > el.clientHeight) ||
            document.querySelector(".ag-center-cols-viewport");
          return c
            ? {
                className: c.className,
                top: c.scrollTop,
                height: c.scrollHeight,
                clientHeight: c.clientHeight,
              }
            : null;
        })(),
        rows: document.querySelectorAll(
          ".ag-center-cols-container .ag-row[row-id]",
        ).length,
      };
    });
    result.pass = result.measurement.insideWindow && result.measurement.hitNext;
    result.verdict = result.pass ? "PASS" : "FAIL";
    result.consoleErrors = consoleErrors.slice(0, 30);
    await page.screenshot({
      path: path.join(OUT, `pager-${mode.width}x${mode.height}.png`),
    });
  } catch (e) {
    result.error = String(e.stack || e).slice(0, 2000);
    result.consoleErrors = consoleErrors.slice(0, 30);
  } finally {
    await context.close();
  }
  return result;
}

function gitInfo() {
  const repo = execFileSync(
    "git",
    ["-C", FRONTEND, "rev-parse", "--show-toplevel"],
    { encoding: "utf8" },
  ).trim();
  return {
    repo,
    head: execFileSync("git", ["-C", repo, "rev-parse", "HEAD"], {
      encoding: "utf8",
    }).trim(),
  };
}
async function main() {
  const report = {
    check: "TraceGrid pager assistant clearance",
    frontendDir: FRONTEND,
    git: gitInfo(),
    started: new Date().toISOString(),
    modes: MODES,
    results: [],
  };
  const apiLog = [];
  let vite, browser;
  try {
    vite = await startVite();
    report.viteVersion = vite.vite;
    const { chromium } = await import(
      "/usr/local/lib/node_modules/playwright/index.mjs"
    );
    browser = await chromium.launch({ headless: true });
    report.chromium = browser.version();
    for (const mode of MODES)
      report.results.push(await runOne(browser, vite.url, mode, apiLog));
  } catch (e) {
    report.error = String(e.stack || e);
  } finally {
    if (browser) await browser.close().catch(() => {});
    if (vite) await vite.server.close().catch(() => {});
  }
  report.apiRequests = apiLog;
  report.finished = new Date().toISOString();
  report.pass =
    report.results.length === MODES.length &&
    report.results.every((r) => r.pass === true);
  report.summary = report.results.map((r) => ({
    width: r.width,
    height: r.height,
    verdict: r.verdict || "ERROR",
    next: r.measurement?.next || null,
    assistant: r.measurement?.assistant || null,
    hint: r.measurement?.hint || null,
    insideWindow: r.measurement?.insideWindow ?? null,
    hitNext: r.measurement?.hitNext ?? null,
    hitAtNextCenter: r.measurement?.hitAtNextCenter || null,
    centerScroll: r.measurement?.centerScroll || null,
  }));
  fs.writeFileSync(
    path.join(OUT, "pager.json"),
    JSON.stringify(report, null, 2),
  );
  console.log(JSON.stringify(report.summary, null, 2));
  console.log(
    `pager: ${report.pass ? "PASS" : "FAIL"} -> ${path.join(OUT, "pager.json")}`,
  );
}
main().then(
  () => process.exit(0),
  (e) => {
    console.error(e);
    process.exit(0);
  },
);
