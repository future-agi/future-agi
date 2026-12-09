// O28 L-06-13 harness: mount the real Observe Spans/Traces grid from a frontend
// checkout in headless Chromium at phone widths and measure where the
// Timestamp cells land after scrolling the centre viewport to the column.
//
// usage: node measure.mjs <frontend_dir> <out_dir>
// Starts an in-process Vite dev server (root = frontend_dir, the checkout's
// own vite.config.js minus eslint-checker/sentry), drives it with the global
// Playwright, writes <out_dir>/measure.json + PNGs, closes everything.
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
  { width: 360, height: 800 },
];
const GRIDS = (process.env.O28_GRIDS || "spans,traces").split(",");
const TOL = 1.5;
const API_PREFIX = "/__o28api";
const PROJECT_ID = "11111111-2222-4333-8444-555555555555";

// ---------------------------------------------------------------- mock data
const STARTS = [
  "2026-11-28T19:41:53Z",
  "2026-11-28T19:38:07Z",
  "2026-11-28T18:04:14Z",
  "2026-11-28T17:22:40Z",
  "2026-11-28T09:18:02Z",
  "2026-11-27T23:59:59Z",
];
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
      has_more: false,
      next_cursor: null,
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
async function runOne(browser, url, grid, mode, apiLog) {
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
    if (p.startsWith("/tracer/observation-span/list_spans_observe"))
      body = listBody(spanRows, SPAN_CONFIG);
    else if (p.startsWith("/tracer/trace/list_traces_of_session"))
      body = listBody(traceRows, TRACE_CONFIG);
    else {
      status = 404;
      body = { status: false, result: "not mocked by o28 harness" };
    }
    apiLog.push(`${grid}@${mode.width} ${req.method()} ${p} -> ${status}`);
    await route.fulfill({
      status,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
  const result = { grid, width: mode.width, height: mode.height };
  try {
    await page.goto(`${url}/o28-harness.html?grid=${grid}`, {
      waitUntil: "domcontentloaded",
      timeout: 180000,
    });
    // The dep optimizer may reload the page once; poll across navigations.
    const deadline = Date.now() + 240000;
    let ready = false;
    while (!ready && Date.now() < deadline) {
      try {
        ready = await page.evaluate(() => {
          if (window.__O28?.bootFailed) return "boot-failed";
          const rows = document.querySelectorAll(
            ".ag-center-cols-container .ag-row[row-id]",
          );
          // Timestamp may be column-virtualised until scrolled; rows suffice.
          return rows.length >= 6 &&
            !document.querySelector(".ag-overlay-loading-center")
            ? true
            : false;
        });
      } catch {
        ready = false;
      }
      if (ready === "boot-failed") break;
      if (!ready) await page.waitForTimeout(500);
    }
    if (ready !== true) {
      result.error =
        ready === "boot-failed"
          ? "harness boot failed (see errors)"
          : "grid rows never rendered";
      result.errors = await page
        .evaluate(() => window.__O28?.errors || [])
        .catch(() => []);
      await page
        .screenshot({
          path: path.join(OUT, `${grid}-${mode.width}-error.png`),
          fullPage: true,
        })
        .catch(() => {});
      return result;
    }
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(800);
    await page.screenshot({
      path: path.join(OUT, `${grid}-${mode.width}-unscrolled.png`),
    });
    const data = await page.evaluate(
      ({ src, colId, tol }) => {
        // eslint-disable-next-line no-new-func
        const fn = new Function("TOL_", `return (${src});`)(tol);
        return fn(colId);
      },
      { src: measureInPage.toString(), colId: "start_time", tol: TOL },
    );
    Object.assign(result, data);
    const vp = data.centreViewport;
    const lo = vp.left - TOL;
    const hi = vp.right + TOL;
    result.cellLeftMin = data.cells.length
      ? Math.min(...data.cells.map((c) => c.rect.left))
      : null;
    result.cellRightMax = data.cells.length
      ? Math.max(...data.cells.map((c) => c.rect.right))
      : null;
    result.timeLeftMin = data.cells.some((c) => c.time)
      ? Math.min(
          ...data.cells.filter((c) => c.time).map((c) => c.time.rect.left),
        )
      : null;
    result.timeRightMax = data.cells.some((c) => c.time)
      ? Math.max(
          ...data.cells.filter((c) => c.time).map((c) => c.time.rect.right),
        )
      : null;
    result.pass =
      data.cells.length > 0 &&
      data.cells.every((c) => c.rect.left >= lo && c.rect.right <= hi);
    result.verdict = result.pass ? "PASS" : "FAIL";
    result.rule = `every [col-id=start_time] cell in .ag-center-cols-container within centre viewport [${lo}, ${hi}]`;
    result.consoleErrors = consoleErrors.slice(0, 30);
    await page.screenshot({
      path: path.join(OUT, `${grid}-${mode.width}.png`),
    });
    const gridBox = await page.locator(".ag-root-wrapper").boundingBox();
    if (gridBox)
      await page.screenshot({
        path: path.join(OUT, `${grid}-${mode.width}-grid.png`),
        clip: {
          x: 0,
          y: Math.max(0, gridBox.y - 8),
          width: mode.width,
          height: Math.min(mode.height - Math.max(0, gridBox.y - 8), 420),
        },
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
  const repo = (() => {
    try {
      return execFileSync(
        "git",
        ["-C", FRONTEND, "rev-parse", "--show-toplevel"],
        { encoding: "utf8" },
      ).trim();
    } catch {
      return null;
    }
  })();
  if (!repo) return null;
  const head = execFileSync("git", ["-C", repo, "rev-parse", "HEAD"], {
    encoding: "utf8",
  }).trim();
  const dirty = execFileSync(
    "git",
    [
      "-C",
      repo,
      "status",
      "--porcelain",
      "--",
      "frontend/src/sections/projects/LLMTracing",
      "frontend/src/utils/format-time.js",
    ],
    { encoding: "utf8" },
  )
    .split("\n")
    .filter(Boolean);
  return { repo, head, dirtyUnderTest: dirty };
}

async function main() {
  const started = new Date().toISOString();
  const defaults = fs.readFileSync(
    path.join(FRONTEND, "src/sections/projects/LLMTracing/defaultColumns.js"),
    "utf8",
  );
  const tsCell = fs.readFileSync(
    path.join(
      FRONTEND,
      "src/sections/projects/LLMTracing/Renderers/TimestampCell.jsx",
    ),
    "utf8",
  );
  const report = {
    check: "L-06-13",
    frontendDir: FRONTEND,
    git: gitInfo(),
    started,
    sourceSignals: {
      fitObserveTimestampColumn: /export const fitObserveTimestampColumn/.test(
        defaults,
      ),
      timestampCellCompact: /compact/.test(tsCell),
    },
    tolerancePx: TOL,
    results: [],
  };
  const apiLog = [];
  let vite;
  let browser;
  try {
    vite = await startVite();
    report.viteVersion = vite.vite;
    const { chromium } = await import(
      "/usr/local/lib/node_modules/playwright/index.mjs"
    );
    browser = await chromium.launch({ headless: true });
    report.chromium = browser.version();
    for (const grid of GRIDS)
      for (const mode of MODES) {
        const r = await runOne(browser, vite.url, grid, mode, apiLog);
        report.results.push(r);
        console.log(
          `${grid}@${mode.width}: ${r.verdict || "ERROR"}` +
            (r.centreViewport
              ? ` vp=[${r.centreViewport.left},${r.centreViewport.right}] cells=[${r.cellLeftMin},${r.cellRightMax}] time=[${r.timeLeftMin},${r.timeRightMax}] header=[${r.header?.rect.left},${r.header?.rect.right}] scrollLeft=${r.scroll?.scrollLeft}`
              : ` ${r.error}`),
        );
      }
  } catch (e) {
    report.error = String(e.stack || e);
    console.error(report.error);
  } finally {
    if (browser) await browser.close().catch(() => {});
    if (vite) await vite.server.close().catch(() => {});
  }
  report.apiRequests = apiLog;
  report.finished = new Date().toISOString();
  const spans = report.results.filter((r) => r.grid === "spans");
  report.summary = report.results.map((r) => ({
    grid: r.grid,
    width: r.width,
    verdict: r.verdict || "ERROR",
    centreLeft: r.centreViewport?.left ?? null,
    centreRight: r.centreViewport?.right ?? null,
    pinnedLeft: r.pinnedLeft ? [r.pinnedLeft.left, r.pinnedLeft.right] : null,
    cellLeftMin: r.cellLeftMin ?? null,
    cellRightMax: r.cellRightMax ?? null,
    timeLeftMin: r.timeLeftMin ?? null,
    timeRightMax: r.timeRightMax ?? null,
    header: r.header?.rect
      ? [
          r.header.rect.left,
          r.header.rect.right,
          r.header.rect.top,
          r.header.rect.bottom,
        ]
      : null,
    columnWidth: r.column?.actualWidth ?? null,
    text: r.cells?.[0]?.textLines ?? null,
    timeWraps: r.cells ? r.cells.some((c) => c.time?.wraps) : null,
    timeOverflows: r.cells
      ? r.cells.some(
          (c) =>
            c.time?.overflows ||
            c.time?.parts?.some((p) => p.scrollWidth > p.clientWidth),
        )
      : null,
  }));
  report.pass = spans.length > 0 && spans.every((r) => r.pass === true);
  report.passAllGrids =
    report.results.length > 0 && report.results.every((r) => r.pass === true);
  fs.writeFileSync(
    path.join(OUT, "measure.json"),
    JSON.stringify(report, null, 2),
  );
  console.log(
    `L-06-13 spans: ${report.pass ? "PASS" : "FAIL"}; all grids: ${report.passAllGrids ? "PASS" : "FAIL"} -> ${path.join(OUT, "measure.json")}`,
  );
}

main().then(
  () => process.exit(0),
  (e) => {
    console.error(e);
    process.exit(0);
  },
);
