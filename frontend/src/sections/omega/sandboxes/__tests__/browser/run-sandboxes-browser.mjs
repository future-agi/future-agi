/* eslint-env node */
// The Sandboxes pages in a real browser (Chromium), under the app's real theme.
//
//   node run-sandboxes-browser.mjs [--shots DIR] [--scenes s7b,s8b]
//     [--widths 1440,390] [--out receipt.json] [--smoke | --walk | --gate 2A]
//
// Serves harness.html with Vite (the app's own config, minus its lint checker
// and Sentry upload), and stubs the Omega session, auth, selected organization,
// workspace and deployment edition. Then:
//  - GUIDE-AFTER-POPUP: clicks the admin's "Open setup guide" (it opens
//    the docs in a new tab), closes that tab, brings the page back, and holds
//    the guide's computed background, colour and opacity to its idle style.
//  - CHECK-AGAIN-TAP: taps Check again at 390 wide and holds it to its idle
//    style once the read is back (no leftover grey pill).
//  - CHECK-AGAIN-CLICK: clicks Check again with the mouse at 1440 wide (the
//    off state with a reason, s1b, and the nothing-runnable banner, s7d) and,
//    with the pointer still resting on it, holds it to its idle style once
//    the read is back (no leftover pressed fill).
//  - R8B-SPINNER-STABLE: light and dark, at 390 and 1440 wide, holds Check
//    again's read (harness `slow`) on the page (s2a), the banner (s7d) and
//    the drawer (s7c), and takes 5 frames 120 ms apart while it reads
//    "Checking…": each must show a stroke box of 10px or more in the 16px
//    slot. -COLOUR: the spinner's root, svg and stroke compute to the busy
//    button's text colour. -BOX: its root and svg render 16 x 16. -STILL:
//    the icon slot and the label do not move between idle and busy, and the
//    idle arrow is the label's colour.
//  - TITLE-NO-ORPHAN: at 390 wide, the off state's title (s2a, s1b, s1bm,
//    s9a, s1s) never leaves a single word on its last line.
//  - TITLE-NO-SPLIT-SET-UP: none of those titles ends a line with "set".
//  - OFF-ACTIONS-PHONE: the primary spans the row and secondaries match.
//  - S3-HANDOFF-WRAP (2A): the member handoff stays inside 16px gutters at
//    390 wide in light and dark, even with an unbroken workspace name.
//  - COPY-INLINE-ONE-SLOT: one confirmation immediately below Copy, no toast.
//  - SERVICE-CHECK-UPDATED: two 503 checks in different seconds have distinct times.
//  - SERVICE-ADMIN-HANDOFF: workspace-only admins and EE owners can copy
//    diagnostics but do not get the OSS organization Updates action.
//  - ACTIONS-EQUAL-WIDTH: at 390 wide, a refusal banner's actions (s7d, s7g,
//    s8d) stack at one width, the banner's text column.
//  - with --shots, a light and a dark screenshot of each scene at each of
//    --widths (default 1440 and 390), named <scene>-<mode>-<width>.png.
// Playwright comes from OMEGA_LOCAL_PLAYWRIGHT or the e2e workspace. Exit 1 on a
// failed check.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { DETAIL_LIST_NAME, SCENES } from "./scenes.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const frontend = path.resolve(here, "../../../../../..");
const argv = process.argv.slice(2);
const arg = (name, fallback) => {
  const index = argv.indexOf(`--${name}`);
  return index === -1 ? fallback : argv[index + 1];
};
const shotsDir = arg("shots", null);
const failureShotsDir = "/tmp/o36-browser-shots";
const outFile = arg("out", null);
const smokeOnly = argv.includes("--smoke");
const walkOnly = argv.includes("--walk");
const gate = arg("gate", null);
const FIXED_TIME = 1795789935000; // 2026-11-27 14:32:15 UTC
const sceneList = arg(
  "scenes",
  "s2a,s1b,s1bm,s1h,s3m,s9a,s9b,s9m,s9w,s9e,s1s,s6a,s6m,s7b,s7l,s7d,s7e,s7g,s7c,s8a,s8b,s8d,s8e,s8g,s8c,s8h,s8i",
).split(",");
const widths = arg("widths", "1440,390")
  .split(",")
  .map((width) => Number(width.trim()))
  .filter((width) => width > 0);

const STUBS = {
  "src/auth/hooks/use-auth-context": "auth.js",
  // Updates access reads the session through the hooks index.
  "src/auth/hooks": "auth.js",
  "src/contexts/WorkspaceContext": "workspace.js",
  "src/contexts/OrganizationContext": "organization.js",
  "src/hooks/useDeploymentMode": "deployment.js",
  "src/sections/omega/shared": "omega-shared.js",
  vitest: "vitest.js",
};

function harnessStubs() {
  const stubDir = path.join(here, "stubs");
  return {
    name: "sandboxes-harness-stubs",
    enforce: "pre",
    resolveId(source, importer) {
      // The app's `src/...` alias may already have made the path absolute.
      const key = source.startsWith(frontend)
        ? path
            .relative(frontend, source)
            .replace(/\\/g, "/")
            .replace(/(\/index)?\.(js|jsx)$/, "")
        : source;
      if (gate === "2A" && importer && !importer.startsWith(stubDir)) {
        const target = source.startsWith(".")
          ? path.resolve(path.dirname(importer), source)
          : key;
        if (target.replace(/\.js$/, "").endsWith("/sandboxes/lib/recovery")) {
          return path.join(stubDir, "recovery.js");
        }
      }
      const stub = STUBS[key];
      if (!stub || !importer || importer.startsWith(stubDir)) return null;
      return path.join(stubDir, stub);
    },
  };
}

async function startVite() {
  process.chdir(frontend);
  const { createServer } = await import(
    pathToFileURL(path.join(frontend, "node_modules/vite/dist/node/index.js"))
      .href
  );
  const { default: config } = await import(
    pathToFileURL(path.join(frontend, "vite.config.js")).href
  );
  const plugins = config.plugins
    .flat()
    .filter(
      (plugin) =>
        plugin && !/checker|sentry/i.test(plugin.name ?? "") && plugin.name,
    );
  const server = await createServer({
    ...config,
    configFile: false,
    envFile: false,
    root: frontend,
    // Do not let another Vite server invalidate modules during a browser walk.
    cacheDir: path.join(frontend, "node_modules/.vite-sandboxes-browser"),
    // Vite's default scan skips __tests__, leaving lazy shell imports to
    // re-optimize after navigation. Pin the actual entry for the scan.
    optimizeDeps: {
      ...config.optimizeDeps,
      entries: [HARNESS.slice(1)],
      // Keep Vite's scanner from treating the app's notistack gate as its
      // own dependency. Runtime still uses the real gate and package.
      exclude: [...(config.optimizeDeps?.exclude ?? []), "notistack"],
    },
    logLevel: "warn",
    plugins: [harnessStubs(), ...plugins],
    server: {
      ...config.server,
      port: 0,
      strictPort: false,
      host: "127.0.0.1",
      // Hot updates can re-execute the entry midway through a matrix cell.
      hmr: false,
      watch: null,
    },
  });
  await server.listen();
  const { port } = server.httpServer.address();
  return { server, origin: `http://127.0.0.1:${port}` };
}

function loadPlaywright() {
  const candidates = [
    process.env.OMEGA_LOCAL_PLAYWRIGHT,
    path.resolve(frontend, "../e2e/node_modules/playwright/index.js"),
  ].filter(Boolean);
  const found = candidates.find((file) => existsSync(file));
  if (!found)
    throw new Error(`Playwright not found (tried ${candidates.join(", ")})`);
  return import(pathToFileURL(found).href).then((m) => m.default ?? m);
}

const HARNESS = "/src/sections/omega/sandboxes/__tests__/browser/harness.html";

/** The URL query for a scene: its id, the colour scheme and its own role. */
const sceneQuery = (scene, mode, role = SCENES[scene]?.role ?? "admin") =>
  new URLSearchParams({
    scene,
    mode,
    role,
    edition: SCENES[scene]?.edition ?? "oss",
  }).toString();

const MOCK_GETS = {
  "/api/capabilities/": {
    display_mode: "oss",
    features: {
      omega_sandboxes: { allowed: true },
      falcon_ai: { allowed: true },
    },
  },
  "/omega-rollout/early-access/": { can_request: false, products: [] },
  "/accounts/workspace/list/": { results: [], next: null },
  "/agentcc/managed-credits/": { status: true, result: { enabled: false } },
  "/api/host-update-status/": {
    status: true,
    result: {
      api_schema_version: 1,
      availability: "unsupported",
      reason_code: "not_configured",
      snapshot: null,
      freshness: "unknown",
      discovery_freshness: "unknown",
      versions_freshness: "unknown",
      progress_freshness: "unknown",
      age_seconds: null,
    },
  },
};

async function mockNetwork(context, origin) {
  await context.addInitScript((apiOrigin) => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_HOST_API: apiOrigin,
      VITE_OMEGA_CONSOLE: "1",
    };
  }, origin);
  await context.route("**/*", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) {
      // Allow the real guide link to open a tab without contacting the docs.
      if (request.isNavigationRequest())
        return route.fulfill({
          contentType: "text/html",
          body: "<title>Harness guide</title>",
        });
      return route.abort();
    }
    if (["fetch", "xhr"].includes(request.resourceType())) {
      if (request.method() === "GET") {
        if (url.pathname === "/api/deployment-info/") {
          const edition = new URL(request.frame().url()).searchParams.get(
            "edition",
          );
          return route.fulfill({
            json: {
              status: true,
              result: {
                mode: ["ee", "cloud"].includes(edition) ? edition : "oss",
                total_spend_budgets_enforced: false,
                budget_notices_delivered: false,
              },
            },
          });
        }
        if (Object.hasOwn(MOCK_GETS, url.pathname))
          return route.fulfill({ json: MOCK_GETS[url.pathname] });
      }
      // No API call, including an unexpected one, reaches a real service.
      return route.fulfill({
        status: 404,
        json: { detail: "No harness fixture for this endpoint." },
      });
    }
    return route.continue();
  });
}

async function tabThroughLauncher(page, launcher) {
  const visited = await launcher.evaluate(async (node) => {
    await document.fonts.ready;
    document.activeElement.blur();
    return {
      position: getComputedStyle(node).position,
      named: 0,
      complete: false,
    };
  });
  // Start at the first tab stop and detect the return to it. Count only
  // controls reached by actual Tab, not all matching elements in the DOM.
  const attr = "data-sbx-first-tab";
  for (let step = 0; step < 150; step += 1) {
    await page.keyboard.press("Tab");
    const stop = await page.evaluate(
      ({ attr, first }) => {
        const node = document.activeElement;
        if (!node || node === document.body) return null;
        if (first) node.setAttribute(attr, "");
        return { returned: !first && node.hasAttribute(attr) };
      },
      { attr, first: step === 0 },
    );
    if (stop?.returned) {
      visited.complete = true;
      break;
    }
    if (await launcher.evaluate((node) => document.activeElement === node))
      visited.named += 1;
  }
  return visited;
}

async function runSmoke(browser, open, check) {
  const samples = {};
  const run = async (id, query, shot, width, measure) => {
    const context = await browser.newContext({
      viewport: { width, height: width < 600 ? 844 : 900 },
    });
    try {
      const { page, errors } = await open(context, query);
      samples[id] =
        (await page.evaluate(() => window.__sbxFirstClockSample)) ?? null;
      const { pass, ...detail } = await measure(page);
      if (shotsDir)
        await page.screenshot({ path: path.join(shotsDir, `${shot}.png`) });
      check(`BS-HARNESS-SMOKE ${id}`, pass && errors.length === 0, {
        ...detail,
        errors,
      });
    } catch (error) {
      check(`BS-HARNESS-SMOKE ${id}`, false, { error: error.message });
    } finally {
      await context.close();
    }
  };

  for (const mode of ["light", "dark"]) {
    for (const role of ["admin", "member"]) {
      const id = `s1h-shell-${mode}-1440-${role}`;
      await run(
        id,
        `${sceneQuery("s1h", mode, role)}&shell=dashboard`,
        id,
        1440,
        async (page) => {
          await expectRecovery(page, "HOST", page.locator("main#main-content"));
          const launcher = page.getByRole("button", {
            name: "Open Falcon AI",
            exact: true,
          });
          const launcherCount = await launcher.count();
          const tabs = await tabThroughLauncher(page, launcher.first());
          return {
            pass:
              launcherCount === 1 &&
              tabs.named === 1 &&
              tabs.complete &&
              tabs.position === "fixed",
            launcherCount,
            tabs,
          };
        },
      );

      const settings = `s1s-${mode}-390-${role}`;
      await run(
        settings,
        sceneQuery("s1s", mode, role),
        settings,
        390,
        async (page) => {
          if (role === "member") {
            await page.getByTestId("settings-no-access").waitFor();
            const settingsGETs = await page.evaluate(
              () => window.__sbxCounts.settings,
            );
            const saveButtons = await page
              .getByRole("button", {
                name: "Save",
                exact: true,
                includeHidden: true,
              })
              .count();
            return {
              pass: settingsGETs === 0 && saveButtons === 0,
              routeDenied: true,
              settingsGETs,
              saveButtons,
            };
          }
          const surface = page.getByTestId("sandboxes-unavailable");
          await surface.waitFor();
          const inset = await surface.evaluate((node) => {
            const leaf = node.parentElement;
            const outlet = leaf.parentElement;
            const frame = outlet.getBoundingClientRect();
            const leafBox = leaf.getBoundingClientRect();
            const style = getComputedStyle(outlet);
            return {
              outletLeftPx: parseFloat(style.paddingLeft),
              outletRightPx: parseFloat(style.paddingRight),
              leafLeftPx: parseFloat(getComputedStyle(leaf).paddingLeft),
              leafRightPx: parseFloat(getComputedStyle(leaf).paddingRight),
              measuredLeftPx: leafBox.left - frame.left,
              measuredRightPx: frame.right - leafBox.right,
              outletOverflow: style.overflowY,
            };
          });
          const settingsGETs = await page.evaluate(
            () => window.__sbxCounts.settings,
          );
          const pass =
            inset.outletLeftPx === 16 &&
            inset.outletRightPx === 16 &&
            inset.leafLeftPx === 0 &&
            inset.leafRightPx === 0 &&
            inset.measuredLeftPx === 16 &&
            inset.measuredRightPx === 16 &&
            inset.outletOverflow === "auto" &&
            settingsGETs === 1;
          return {
            pass,
            insetOwner: pass ? "SettingsLayout" : null,
            ...inset,
            settingsGETs,
          };
        },
      );
    }
  }

  for (const scene of ["s6a", "s6m"]) {
    const role = SCENES[scene].role ?? "admin";
    const id = `${scene}-light-1440-${role}`;
    await run(
      `${id} own record answer with no list substitution`,
      sceneQuery(scene, "light"),
      id,
      1440,
      async (page) => {
        const detail = page.getByTestId("omega-tab-sandbox-detail");
        const offState = detail.getByTestId("sandbox-error-state");
        const recordOffTitle = "Sandboxes are off on this deployment";
        await offState.getByText(recordOffTitle, { exact: true }).waitFor();
        const breadcrumb = await detail
          .getByRole("link", { name: "Sandboxes", exact: true })
          .getAttribute("href");
        const listRecordNameShown = await detail
          .getByText(DETAIL_LIST_NAME, { exact: true })
          .isVisible();
        const recordTabs = await detail.getByRole("tablist").count();
        const { counts, endpoints } = await page.evaluate(() => ({
          counts: window.__sbxCounts,
          endpoints: window.__sbxEndpointCounts,
        }));
        const recordId = SCENES[scene].recordId;
        const ownRecordGETs = endpoints[`get:${recordId}`] ?? 0;
        const otherRecordGETs = counts.get - ownRecordGETs;
        return {
          pass:
            breadcrumb === "/dashboard/sandboxes" &&
            ownRecordGETs === 1 &&
            otherRecordGETs === 0 &&
            counts.list <= 1 &&
            !listRecordNameShown &&
            recordTabs === 0,
          breadcrumb,
          recordId,
          ownRecordGETs,
          otherRecordGETs,
          listGETs: counts.list,
          recordOffTitle,
          listRecordNameShown,
          recordTabs,
        };
      },
    );
  }

  const id = "s7c-valid-open-light-1440-admin";
  await run(
    id,
    sceneQuery("s7c-valid-open", "light"),
    id,
    1440,
    async (page) => {
      const main = page.locator("main#main-content");
      const button = main.getByRole("button", {
        name: "New sandbox",
        exact: true,
      });
      await button.waitFor();
      const drawer = page.getByTestId("create-sandbox-drawer");
      const drawerClosed = !(await drawer.isVisible());
      const rows = (await main.getByRole("table").getByRole("row").count()) - 1;
      // Scroll the production shell, not the document, and keep the entry
      // inside its scrollport so the click does not reposition it.
      await main.evaluate((node) =>
        node.scrollTo({ top: 24, behavior: "instant" }),
      );
      if (shotsDir)
        await page.screenshot({
          path: path.join(shotsDir, `${id}-before-drawer.png`),
        });
      const scroll = await button.evaluate((node) => {
        const root = node.closest("main#main-content");
        const { overflowY, borderLeftWidth, borderRightWidth } =
          getComputedStyle(root);
        const borderPx =
          parseFloat(borderLeftWidth) + parseFloat(borderRightWidth);
        const top = root.getBoundingClientRect().top + root.clientTop;
        const rect = node.getBoundingClientRect();
        return {
          scrollContainer: `${root.localName}#${root.id}`,
          overflowY,
          scrollTop: root.scrollTop,
          scrollHeight: root.scrollHeight,
          clientHeight: root.clientHeight,
          offsetWidth: root.offsetWidth,
          clientWidth: root.clientWidth,
          borderPx,
          gutterPx: root.offsetWidth - root.clientWidth - borderPx,
          entryVisible:
            rect.top >= top && rect.bottom <= top + root.clientHeight,
        };
      });
      const hasClassicScroll =
        ["auto", "scroll"].includes(scroll.overflowY) &&
        scroll.scrollHeight > scroll.clientHeight &&
        scroll.scrollTop > 0 &&
        scroll.gutterPx > 0;
      if (!hasClassicScroll || !scroll.entryVisible || !drawerClosed) {
        return { pass: false, rows, drawerClosed, ...scroll };
      }
      await button.click();
      await drawer.waitFor();
      const hasNameField = await drawer
        .getByRole("textbox", { name: "Name" })
        .isVisible();
      const submit = drawer.getByRole("button", { name: "Create sandbox" });
      const canSubmit = await submit.isEnabled();
      // Trial checks actionability (including the drawer's slide settling)
      // without sending a mutation or taking a mid-transition screenshot.
      if (canSubmit) await submit.click({ trial: true });
      const counts = await page.evaluate(() => window.__sbxCounts);
      return {
        pass: rows > 0 && hasNameField && canSubmit && counts.create === 0,
        rows,
        drawerClosed,
        ...scroll,
        hasNameField,
        canSubmit,
        counts,
      };
    },
  );

  check(
    "BS-HARNESS-SMOKE clock-before-load",
    Object.keys(samples).length === 11 &&
      Object.values(samples).every((time) => time === FIXED_TIME),
    { expected: FIXED_TIME, utc: new Date(FIXED_TIME).toISOString(), samples },
  );
}

/** What the eye sees of a button: its fill, text, opacity and classes. */
const looks = (locator) =>
  locator.evaluate((node) => {
    const style = getComputedStyle(node);
    return {
      backgroundColor: style.backgroundColor,
      color: style.color,
      opacity: style.opacity,
      boxShadow: style.boxShadow,
      outlineStyle: style.outlineStyle,
      className: node.className,
    };
  });
const paint = ({ backgroundColor, color, opacity, boxShadow }) => ({
  backgroundColor,
  color,
  opacity,
  boxShadow,
});

// The walk: every step S1-S9, both roles, 1440/390 in light and dark, in the
// real shells. One screenshot per cell, named <step>-<scene>-<role>-<mode>-<width>.
const WALK = [
  ["S1", ["s1h", "s1b", "s1bm"]],
  ["S2", ["s2a"]],
  ["S3", ["s3m"]],
  ["S4", ["s1bm", "s9a"]],
  ["S5", ["s1s", "s9b"]],
  ["S6", ["s6a", "s6m"]],
  ["S7", ["s7b", "s7l", "s7d", "s7e", "s7g", "s7c", "s7c-valid-open"]],
  ["S8", ["s8a", "s8b", "s8c", "s8d", "s8e", "s8g", "s8h", "s8i"]],
  ["S9", ["s9a", "s9b", "s9w", "s9e", "s9m"]],
];
const WALK_CELLS = [
  ["light", 1440],
  ["light", 390],
  ["dark", 1440],
  ["dark", 390],
];

async function runWalk(browser, open, check) {
  const files = [];
  const only = arg("steps", null)?.split(",");
  const skipDone = argv.includes("--skip-existing");
  for (const [step, scenes] of WALK.filter(([s]) => !only || only.includes(s)))
    for (const scene of scenes)
      for (const role of ["admin", "member"])
        for (const [mode, width] of WALK_CELLS) {
          const id = `${step}-${scene}-${role}-${mode}-${width}`;
          if (
            skipDone &&
            shotsDir &&
            existsSync(path.join(shotsDir, `${id}.png`))
          ) {
            check(`WALK ${id}`, true, { reused: true });
            continue;
          }
          const context = await browser.newContext({
            viewport: { width, height: width < 600 ? 844 : 900 },
          });
          try {
            const { page, errors } = await open(
              context,
              `${sceneQuery(scene, mode, role)}&shell=dashboard`,
            );
            // Wait until the real shell has painted the step's surface.
            await page.waitForFunction(
              () =>
                [
                  ...document.querySelectorAll(
                    'main#main-content, [role="dialog"], [role="presentation"]',
                  ),
                ].some((node) => node.innerText.trim().length > 40) &&
                !document.querySelector('[role="progressbar"]'),
              null,
              { timeout: 90_000 },
            );
            await page.waitForTimeout(1500);
            if (shotsDir) {
              await page.screenshot({ path: path.join(shotsDir, `${id}.png`) });
              files.push(`${id}.png`);
            }
            check(`WALK ${id}`, errors.length === 0, { errors });
          } catch (error) {
            check(`WALK ${id}`, false, {
              error: String(error.message ?? error),
            });
          } finally {
            await context.close();
          }
        }
  return files;
}

async function main() {
  const { server, origin } = await startVite();
  const playwright = await loadPlaywright();
  const browser = await playwright.chromium.launch({
    // Popup checks need actual tab activation, which the headless shell lacks.
    ...(!smokeOnly && !walkOnly && { channel: "chromium" }),
    ...((smokeOnly || walkOnly) && {
      ignoreDefaultArgs: ["--hide-scrollbars"],
      // Headless Chromium needs its native, space-reserving scrollbar here.
      args: ["--disable-features=OverlayScrollbar"],
    }),
  });
  const checks = [];
  const check = (id, pass, detail) => {
    checks.push({ id, pass: Boolean(pass), detail });
    process.stderr.write(`${pass ? "ok  " : "FAIL"} ${id}\n`);
    if (smokeOnly && !pass) process.stderr.write(`${JSON.stringify(detail)}\n`);
    if (!smokeOnly && !walkOnly && !pass && detail?.error) {
      const lines = detail.error.split("\n");
      const locator = lines.find((line) => line.includes("waiting for"));
      process.stderr.write(
        `     ${lines[0]}${locator ? ` ${locator.trim()}` : ""}\n`,
      );
    }
  };
  const mockedContexts = new WeakSet();
  const open = async (context, query) => {
    if (!mockedContexts.has(context)) {
      await mockNetwork(context, origin);
      mockedContexts.add(context);
    }
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (message) => {
      if (message.type() === "error") {
        const { url } = message.location();
        errors.push(`${message.text()}${url ? ` (${url})` : ""}`);
      }
    });
    if (gate === "2A") await page.clock.install({ time: FIXED_TIME });
    await page.clock.setFixedTime(new Date(FIXED_TIME));
    // On a cold Vite start, module loading can outlast the navigation's
    // default load timeout. The harness signals when React is ready below.
    await page.goto(`${origin}${HARNESS}?${query}`, { waitUntil: "commit" });
    await page
      .waitForFunction(() => window.sandboxesHarnessReady === true, null, {
        timeout: 120_000,
      })
      .catch((error) => {
        throw new Error(`${error.message}\n${errors.join("\n")}`);
      });
    return { page, errors };
  };
  // A wait that leaves a screenshot and the page's errors behind when it fails.
  const waitFor = async (page, locator, name) => {
    try {
      await locator.waitFor({ timeout: 60_000 });
    } catch (error) {
      const directory = shotsDir ?? failureShotsDir;
      mkdirSync(directory, { recursive: true });
      const file = path.join(directory, `FAILED-${name}.png`);
      await page.screenshot({ path: file, fullPage: true });
      const text = await page.evaluate(() =>
        JSON.stringify(document.body.innerHTML),
      );
      throw new Error(
        `${error.message}\nscreenshot: ${file}\npage text: ${text}`,
      );
    }
  };
  // A failure in a shared prerequisite must not abort the remaining matrix,
  // or silently drop checks that depended on that prerequisite.
  const runCell = async (width, ids, run, options) => {
    const context = await browser.newContext({
      viewport: { width, height: width < 600 ? 844 : 900 },
      ...options,
    });
    const start = checks.length;
    try {
      await run(context);
    } catch (error) {
      const recorded = new Set(checks.slice(start).map(({ id }) => id));
      const missing = ids.filter((id) => !recorded.has(id));
      if (!missing.length) throw error;
      for (const id of missing) check(id, false, { error: error.message });
    } finally {
      await context.close();
    }
  };
  const runExistingChecks = async () => {
    // GUIDE-AFTER-POPUP, light and dark. The docs open in a new tab on top
    // of the page, so the pointer never leaves the button: when the reader
    // comes back it still rests there. The button must look as it did idle.
    for (const mode of ["light", "dark"]) {
      const id = `GUIDE-AFTER-POPUP (${mode})`;
      await runCell(1440, [id], async (context) => {
        const { page } = await open(context, sceneQuery("s2a", mode));
        await expectRecovery(page, "HOST");
        const button = action(page, "open-setup-guide", GUIDE);
        await waitFor(page, button, `popup-${mode}`);
        await page.mouse.move(5, 5);
        const idle = await looks(button);
        await openGuide(page, context, () => button.click());
        await shown(
          text(recoveryPanel(page).getByTestId("recovery-timing"), GUIDE_CUE),
        );
        await page.waitForTimeout(800);
        const after = await looks(button);
        const focused = await button.evaluate(
          (node) => node === document.activeElement,
        );
        if (shotsDir)
          await page.screenshot({
            path: path.join(shotsDir, `s2a-after-popup-${mode}-1440.png`),
          });
        // The pointer leaves: still the idle look.
        await page.mouse.move(5, 5);
        await page.waitForTimeout(400);
        const left = await looks(button);
        check(
          id,
          focused &&
            JSON.stringify(paint(after)) === JSON.stringify(paint(idle)) &&
            JSON.stringify(paint(left)) === JSON.stringify(paint(idle)),
          { idle, after, left, focused },
        );
      });
    }
    // CHECK-AGAIN-TAP at 390 (touch), light and dark.
    for (const mode of ["light", "dark"]) {
      const touchId = `CHECK-AGAIN-TOUCH-VIEWPORT (${mode})`;
      const tapId = `CHECK-AGAIN-TAP (${mode})`;
      await runCell(
        390,
        [touchId, tapId],
        async (context) => {
          const { page } = await open(context, sceneQuery("s2a", mode));
          await expectRecovery(page, "HOST");
          const button = action(page, "check-again", CHECK_LABEL);
          await waitFor(page, button, `check-${mode}`);
          const cssWidth = await page.evaluate(() => window.innerWidth);
          check(touchId, cssWidth === 390, {
            cssWidth,
          });
          const idle = await looks(button);
          await button.tap();
          await expectResult(page, [`Still off — checked ${STAMP}`, HOST_NEXT]);
          await page.waitForTimeout(800);
          const after = await looks(button);
          if (shotsDir)
            await page.screenshot({
              path: path.join(shotsDir, `s2a-after-check-${mode}-390.png`),
            });
          check(
            tapId,
            JSON.stringify(paint(after)) === JSON.stringify(paint(idle)),
            { idle, after },
          );
        },
        { hasTouch: true, isMobile: true },
      );
    }
    // CHECK-AGAIN-CLICK at 1440 (mouse), light and dark: the pointer stays
    // on the button after the click, so a hover or pressed fill would stay.
    for (const scene of ["s2a", "s1b", "s7d"]) {
      for (const mode of ["light", "dark"]) {
        const id = `CHECK-AGAIN-CLICK ${scene} (${mode})`;
        await runCell(1440, [id], async (context) => {
          const { page } = await open(context, sceneQuery(scene, mode));
          const cause = SCENE_CAUSE[scene];
          if (cause) await expectRecovery(page, cause);
          const button = cause
            ? action(page, "check-again", CHECK_LABEL)
            : page.getByRole("button", { name: /check again/i });
          await waitFor(page, button, `click-${scene}-${mode}`);
          await page.mouse.move(5, 5);
          const idle = await looks(button);
          await button.click();
          if (scene === "s7d") {
            await page
              .getByText(/checked just now|checked .* on .*\d{2}:\d{2}:\d{2}/i)
              .waitFor({ timeout: 10_000 });
          } else {
            await expectResult(
              page,
              scene === "s1b"
                ? [
                    `Still unavailable — checked ${STAMP}`,
                    "Try again after the upgrade finishes.",
                  ]
                : [`Still off — checked ${STAMP}`, HOST_NEXT],
            );
          }
          await page.waitForTimeout(800);
          const after = await looks(button);
          if (shotsDir)
            await page.screenshot({
              path: path.join(
                shotsDir,
                `${scene}-after-click-${mode}-1440.png`,
              ),
            });
          check(
            id,
            JSON.stringify(paint(after)) === JSON.stringify(paint(idle)),
            { idle, after },
          );
        });
      }
    }
    // R8B-SPINNER-STABLE, light and dark, at 390 and 1440: Check again on
    // the page (s2a), the banner (s7d) and the drawer (s7c), with its read
    // held. Five frames 120 ms apart while it reads "Checking…", each with a
    // visible stroke box of 10px or more in the 16px slot: a spinner whose
    // dash shrinks to a dot, or that is too thin or too dim to see, fails.
    // Then, from the browser's own computed styles:
    //  - COLOUR: the spinner (its root, its svg and its circle's stroke) is
    //    the busy button's text colour;
    //  - BOX: the spinner's root and svg render exactly 16 x 16 (0.5px);
    //  - STILL: idle and busy, the icon slot and the label sit in the same
    //    place, and the idle arrow is the label's colour too.
    for (const mode of ["light", "dark"]) {
      for (const width of [390, 1440]) {
        for (const scene of ["s2a", "s7d", "s7c"]) {
          const at = `${scene} (${mode}, ${width})`;
          const ids = ["", "-COLOUR", "-BOX", "-STILL"].map(
            (suffix) => `R8B-SPINNER-STABLE${suffix} ${at}`,
          );
          await runCell(width, ids, async (context) => {
            const { page } = await open(
              context,
              `${sceneQuery(scene, mode)}&slow=6000`,
            );
            const cause = SCENE_CAUSE[scene];
            if (cause) await expectRecovery(page, cause);
            const button = cause
              ? action(page, "check-again", CHECK_LABEL)
              : page.getByRole("button", { name: /check again/i });
            await waitFor(page, button, `spinner-${scene}-${mode}-${width}`);
            await page.waitForTimeout(600);
            // Where the slot and the label sit, and the colours, idle or busy.
            const layout = (locator, labelText) =>
              locator.evaluate((node, expected) => {
                const rect = (element) => {
                  const box = element.getBoundingClientRect();
                  return { x: box.x, y: box.y, w: box.width, h: box.height };
                };
                const slot = node.querySelector(".MuiButton-startIcon > span");
                const label = Array.from(node.querySelectorAll("span")).find(
                  (span) =>
                    !span.children.length &&
                    !span.closest("[aria-hidden=true]") &&
                    !span.closest(".MuiButton-startIcon") &&
                    span.textContent.trim(),
                );
                // The redesign can reserve a grid cell for both labels. The
                // cell can stay put while the centered text inside it shifts.
                let renderedLabel = label;
                let labelColor = label ? getComputedStyle(label).color : null;
                if (expected) {
                  const labelNode = Array.from((label ?? node).childNodes).find(
                    (child) =>
                      child.nodeType === Node.TEXT_NODE &&
                      child.data.trim() === expected,
                  );
                  if (!labelNode)
                    throw new Error(`No rendered text for ${expected}`);
                  renderedLabel = document.createRange();
                  renderedLabel.selectNodeContents(labelNode);
                  labelColor = getComputedStyle(labelNode.parentElement).color;
                }
                const icon = slot.querySelector("svg");
                const spinner = slot.querySelector(".MuiCircularProgress-root");
                const circle = spinner?.querySelector("circle");
                return {
                  color: getComputedStyle(node).color,
                  slot: rect(slot),
                  label: renderedLabel ? rect(renderedLabel) : null,
                  labelColor,
                  iconColor: icon ? getComputedStyle(icon).color : null,
                  spinner: spinner
                    ? {
                        color: getComputedStyle(spinner).color,
                        svgColor: getComputedStyle(spinner.querySelector("svg"))
                          .color,
                        stroke: circle ? getComputedStyle(circle).stroke : null,
                        root: rect(spinner),
                        svg: rect(spinner.querySelector("svg")),
                      }
                    : null,
                };
              }, labelText);
            await page.mouse.move(5, 5);
            const idle = await layout(button, cause ? CHECK_LABEL : null);
            await button.click();
            const busy = cause
              ? action(page, "check-again", BUSY_LABEL)
              : page.getByRole("button", { name: /checking/i });
            await busy.waitFor({ timeout: 5_000 });
            // The pointer leaves, as in the idle reading.
            await page.mouse.move(5, 5);
            const slot = busy.locator(".MuiButton-startIcon > span");
            const box = await slot.boundingBox();
            const frames = [];
            for (let frame = 0; frame < 5; frame += 1) {
              const shot = await page.screenshot({
                clip: {
                  x: box.x - 2,
                  y: box.y - 2,
                  width: box.width + 4,
                  height: box.height + 4,
                },
              });
              const still = await busy.isVisible();
              // The box of every pixel that stands out from the button's fill
              // (the clip's corner).
              const stroke = await page.evaluate(async (png) => {
                const image = new Image();
                image.src = `data:image/png;base64,${png}`;
                await image.decode();
                const canvas = document.createElement("canvas");
                canvas.width = image.width;
                canvas.height = image.height;
                const context2d = canvas.getContext("2d");
                context2d.drawImage(image, 0, 0);
                const { data } = context2d.getImageData(
                  0,
                  0,
                  image.width,
                  image.height,
                );
                const at = (x, y) =>
                  data.slice(
                    (y * image.width + x) * 4,
                    (y * image.width + x) * 4 + 3,
                  );
                const fill = at(0, 0);
                let minX = Infinity;
                let minY = Infinity;
                let maxX = -1;
                let maxY = -1;
                for (let y = 0; y < image.height; y += 1)
                  for (let x = 0; x < image.width; x += 1) {
                    const pixel = at(x, y);
                    const distance = Math.max(
                      ...pixel.map((value, i) => Math.abs(value - fill[i])),
                    );
                    if (distance > 48) {
                      minX = Math.min(minX, x);
                      minY = Math.min(minY, y);
                      maxX = Math.max(maxX, x);
                      maxY = Math.max(maxY, y);
                    }
                  }
                return maxX < 0
                  ? { width: 0, height: 0 }
                  : { width: maxX - minX + 1, height: maxY - minY + 1 };
              }, shot.toString("base64"));
              frames.push({ ...stroke, checking: still });
              if (shotsDir && frame === 0) {
                mkdirSync(shotsDir, { recursive: true });
                await page.screenshot({
                  path: path.join(
                    shotsDir,
                    `${scene}-checking-${mode}-${width}.png`,
                  ),
                });
              }
              await page.waitForTimeout(120);
            }
            const now = await layout(busy, cause ? BUSY_LABEL : null);
            check(
              ids[0],
              frames.every(
                (frame) =>
                  frame.checking && frame.width >= 10 && frame.height >= 10,
              ),
              { slot: box, frames },
            );
            const spin = now.spinner;
            check(
              ids[1],
              spin &&
                spin.color === now.color &&
                spin.svgColor === now.color &&
                spin.stroke === now.color,
              { button: now.color, spinner: spin },
            );
            const sixteen = (rect) =>
              rect &&
              Math.abs(rect.w - 16) <= 0.5 &&
              Math.abs(rect.h - 16) <= 0.5;
            check(ids[2], spin && sixteen(spin.root) && sixteen(spin.svg), {
              root: spin?.root,
              svg: spin?.svg,
            });
            const same = (a, b) =>
              a &&
              b &&
              Math.abs(a.x - b.x) <= 0.5 &&
              Math.abs(a.y - b.y) <= 0.5 &&
              Math.abs(a.w - b.w) <= 0.5 &&
              Math.abs(a.h - b.h) <= 0.5;
            check(
              ids[3],
              same(idle.slot, now.slot) &&
                idle.label &&
                now.label &&
                Math.abs(idle.label.x - now.label.x) <= 0.5 &&
                Math.abs(idle.label.y - now.label.y) <= 0.5 &&
                idle.iconColor === idle.labelColor &&
                idle.color === now.color,
              { idle, busy: now },
            );
          });
        }
      }
    }
    // TITLE-NO-ORPHAN at 390: the off state's title never leaves one word
    // alone on its last line.
    for (const scene of ["s2a", "s1b", "s1bm", "s9a", "s1s"]) {
      for (const mode of ["light", "dark"]) {
        const orphanId = `TITLE-NO-ORPHAN ${scene} (${mode})`;
        const splitId = `TITLE-NO-SPLIT-SET-UP ${scene} (${mode})`;
        await runCell(390, [orphanId, splitId], async (context) => {
          const { page } = await open(context, sceneQuery(scene, mode));
          const cause = SCENE_CAUSE[scene];
          if (cause) await expectRecovery(page, cause);
          const title = cause
            ? heading(
                page,
                {
                  HOST: OFF_TITLE,
                  REASON: REASON_TITLE,
                  SERVICE: SERVICE_TITLE,
                }[cause],
              )
            : legacyPanel(page).locator("h2");
          await waitFor(page, title, `orphan-${scene}-${mode}`);
          await page.waitForTimeout(400);
          const lines = await title.evaluate((node) => {
            // Every word's top, from a range over its own characters.
            const walker = document.createTreeWalker(
              node,
              NodeFilter.SHOW_TEXT,
            );
            const byLine = new Map();
            for (let text = walker.nextNode(); text; text = walker.nextNode()) {
              for (const match of text.data.matchAll(/\S+/g)) {
                const range = document.createRange();
                range.setStart(text, match.index);
                range.setEnd(text, match.index + match[0].length);
                const top = Math.round(range.getBoundingClientRect().top);
                if (!byLine.has(top)) byLine.set(top, []);
                byLine.get(top).push(match[0]);
              }
            }
            return [...byLine.entries()]
              .sort((a, b) => a[0] - b[0])
              .map(([, words]) => words);
          });
          const last = lines.at(-1)?.length ?? 0;
          check(orphanId, lines.length === 1 || last > 1, { lines });
          check(
            splitId,
            lines.length > 0 &&
              lines.every((words) => !/^set$/i.test(words.at(-1))),
            { lines },
          );
        });
      }
    }
    for (const mode of ["light", "dark"]) {
      for (const scene of ["s1b", "s1s", "s1bm"]) {
        const actionLayoutId = `OFF-ACTIONS-PHONE ${scene} (${mode})`;
        const inlineCopyId = `COPY-INLINE-ONE-SLOT (${mode}, 390)`;
        const ids = [
          actionLayoutId,
          ...(scene === "s1bm" ? [inlineCopyId] : []),
        ];
        await runCell(
          390,
          ids,
          async (context) => {
            const { page } = await open(context, sceneQuery(scene, mode));
            if (scene === "s1s") {
              // Settings still uses the legacy primary/secondary row wrappers.
              const legacyActions = page.getByTestId("sandbox-off-actions");
              await waitFor(
                page,
                legacyActions,
                `off-actions-${scene}-${mode}`,
              );
              const boxes = await legacyActions.evaluate((node) => {
                const box = (element) => {
                  const { left, top, width } = element.getBoundingClientRect();
                  return { left, top, width };
                };
                return {
                  row: box(node),
                  first: box(node.firstElementChild),
                  rest: [...node.lastElementChild.children].map(box),
                };
              });
              check(
                actionLayoutId,
                boxes.first.width === boxes.row.width &&
                  boxes.rest.length > 0 &&
                  boxes.rest.every(
                    (button) =>
                      button.width === boxes.rest[0].width &&
                      button.top > boxes.first.top,
                  ) &&
                  (boxes.rest.length > 1 ||
                    boxes.rest[0].width === boxes.first.width),
                boxes,
              );
            } else {
              await expectRecovery(page, SCENE_CAUSE[scene]);
              try {
                await assertPhoneActions(page, [
                  namedCopy(SCENES[scene].role ?? "admin"),
                  CHECK_LABEL,
                ]);
                check(actionLayoutId, true);
              } catch (error) {
                check(actionLayoutId, false, { error: error.message });
              }
            }
            if (scene === "s1bm") {
              await copyAction(page, "member").click();
              const copied = copiedAction(page);
              const message = text(copyStatus(page), success("member"));
              await shown(copied);
              await shown(message);
              const cell = copied.locator("..");
              const live = cell.locator('[aria-live="polite"]');
              const copyBox = await rect(copied);
              const messageBox = await rect(message);
              await noToasts(page);
              check(
                inlineCopyId,
                (await live.count()) === 1 &&
                  (await live.and(message).count()) === 1 &&
                  (await copyStatus(page).count()) === 1 &&
                  (await text(page, success("member")).count()) === 1 &&
                  messageBox.y >= copyBox.y + copyBox.height,
                { copyBox, messageBox },
              );
              if (shotsDir)
                await page.screenshot({
                  path: path.join(shotsDir, `s1bm-copied-${mode}-390.png`),
                });
            }
          },
          { permissions: ["clipboard-read", "clipboard-write"] },
        );
      }
    }
    for (const width of widths) {
      for (const mode of ["light", "dark"]) {
        const id = `SERVICE-CHECK-UPDATED (${mode}, ${width})`;
        await runCell(width, [id], async (context) => {
          const { page } = await open(context, sceneQuery("s9a", mode));
          await expectRecovery(page, "SERVICE");
          await expectNoPublishedResult(page);
          await shown(visibleStatus(page));
          const details = previewBox(page);
          const toggle = disclosure(page);
          await gone(details);
          await toggle.click();
          await shown(text(details, `For: ${DEPLOYMENT}`));
          await shown(details.locator("dl"));
          assert.doesNotMatch(await details.innerText(), /\bStatus\b|\b503\b/);
          assert.equal(await anyServiceStatus(page).count(), 1);
          if (shotsDir)
            await page.screenshot({
              path: path.join(shotsDir, `s9a-details-${mode}-${width}.png`),
              fullPage: true,
            });
          await toggle.click();
          await gone(details);
          const button = action(page, "check-again", CHECK_LABEL);
          const completed = slot(page);
          await page.clock.setFixedTime(new Date("2026-11-27T14:32:15.100Z"));
          await button.click();
          const firstResult = text(
            completed,
            `Still unavailable — checked ${STAMP}`,
          );
          await firstResult.waitFor({ timeout: 10_000 });
          const first = await firstResult.textContent();
          if (shotsDir)
            await page.screenshot({
              path: path.join(shotsDir, `s9a-after-check-${mode}-${width}.png`),
              fullPage: true,
            });
          await page.clock.setFixedTime(new Date("2026-11-27T14:32:16.700Z"));
          await button.click();
          const secondResult = text(
            completed,
            "Still unavailable — checked 27 Nov 2026, 14:32:16 UTC",
          );
          await secondResult.waitFor({ timeout: 10_000 });
          const second = await secondResult.textContent();
          assert.equal(await completed.getAttribute("data-outcome"), "same");
          check(id, first !== second, {
            first,
            second,
          });
          if (shotsDir)
            await page.screenshot({
              path: path.join(
                shotsDir,
                `s9a-repeat-check-${mode}-${width}.png`,
              ),
              fullPage: true,
            });
        });
      }
    }
    for (const scene of ["s9w", "s9e"]) {
      const id = `SERVICE-ADMIN-HANDOFF (${scene})`;
      await runCell(390, [id], async (context) => {
        const { page } = await open(context, sceneQuery(scene, "dark"));
        await expectRecovery(page, "SERVICE");
        const copy = copyAction(page, "admin", true);
        await waitFor(page, copy, `handoff-${scene}`);
        await expectNoAction(page, "open-updates", UPDATES);
        const details = previewBox(page);
        const collapsedByDefault = !(await details.isVisible());
        await disclosure(page).click();
        await shown(text(details, `For: ${DEPLOYMENT}`));
        await shown(details.locator("dl"));
        const primary = (await looks(copy)).className.includes(
          "MuiButton-contained",
        );
        check(id, primary && collapsedByDefault, {
          primary,
          collapsedByDefault,
        });
      });
    }
    // ACTIONS-EQUAL-WIDTH at 390: a banner's actions stack, each as wide as
    // the others (and as the banner's text column).
    for (const scene of ["s7d", "s7g", "s8d"]) {
      const id = `ACTIONS-EQUAL-WIDTH ${scene} (dark, 390)`;
      await runCell(390, [id], async (context) => {
        const { page } = await open(context, sceneQuery(scene, "dark"));
        const banner = page.getByTestId("sandboxes-create-refusal");
        await waitFor(page, banner, `equal-${scene}`);
        await page.waitForTimeout(800);
        const boxes = await banner.evaluate((node) => {
          const row = Array.from(
            node.querySelectorAll(".MuiAlert-message > div"),
          ).find((child) => child.querySelector("button, a"));
          const message = node.querySelector(".MuiAlert-message");
          return {
            message: Math.round(message.getBoundingClientRect().width),
            actions: row
              ? Array.from(row.children).map((child) => {
                  const box = child.getBoundingClientRect();
                  return { width: Math.round(box.width), left: box.left };
                })
              : [],
          };
        });
        const widths = boxes.actions.map((box) => box.width);
        check(
          id,
          widths.length > 0 &&
            widths.every((width) => width === widths[0]) &&
            widths[0] >= boxes.message - 1,
          boxes,
        );
      });
    }
    if (shotsDir) {
      for (const scene of sceneList) {
        for (const width of widths) {
          for (const mode of ["light", "dark"]) {
            const context = await browser.newContext({
              viewport: { width, height: width < 600 ? 844 : 900 },
            });
            const { page, errors } = await open(
              context,
              sceneQuery(scene, mode),
            );
            await page.waitForTimeout(1500);
            const file = path.join(shotsDir, `${scene}-${mode}-${width}.png`);
            await page.screenshot({ path: file, fullPage: true });
            check(`SHOT ${scene} ${mode} ${width}`, errors.length === 0, {
              file,
              errors,
            });
            await context.close();
          }
        }
      }
    }
  };
  try {
    if (gate && (gate !== "2A" || smokeOnly))
      throw new Error("Use either --gate 2A or --smoke");
    if (shotsDir) mkdirSync(shotsDir, { recursive: true });
    if (walkOnly) await runWalk(browser, open, check);
    else if (smokeOnly) await runSmoke(browser, open, check);
    else if (gate === "2A") await runGate2A(browser, open, check);
    else await runExistingChecks();
  } finally {
    await browser.close();
    await server.close();
  }
  if (outFile) {
    mkdirSync(path.dirname(outFile), { recursive: true });
    writeFileSync(outFile, `${JSON.stringify({ checks }, null, 2)}\n`);
  }
  process.stdout.write(`${JSON.stringify(checks, null, 2)}\n`);
  process.exit(checks.every((c) => c.pass) ? 0 : 1);
}

// Phase 2A walks. Keep expected bytes independent of the resolver and legacy
// builders: this is a transport/DOM/clipboard contract, not an adapter test.
const STAMP = "27 Nov 2026, 14:32:15 UTC";
const WORKSPACE = "Acme Labs";
const HOST = "No sandbox host is connected.";
const UPGRADE = "Sandboxes are paused during an upgrade.";
const MAINTENANCE = "Sandboxes are paused for maintenance.";
const SERVICE = "We don't know what's preventing Sandboxes from opening.";
const NEUTRAL = "No reason was confirmed.";
const STATUS = "Status: 503 — unavailable";
const HOST_CHANGE = "connect a sandbox host to this deployment";
const UPGRADE_CHANGE = "confirm when the upgrade is complete";
const MAINTENANCE_CHANGE = "confirm when maintenance is complete";
const SERVICE_CHANGE = "check Sandboxes and restore access";
const HOST_NEXT = "Check again after your deployment admin connects a host.";
const MEMBER_NEXT = "Ask your workspace admin to pass the request on.";
const ADMIN_LINE =
  "If you run this deployment, open the setup guide to connect a host. If someone else runs it, copy the request for them.";
const GUIDE_CUE =
  "The setup guide opened in a new tab. Come back and select Check again after a host is connected.";
const MEMBER_HELP =
  "Not sure who your workspace admin is? Ask the person who invited you, or ask in your team channel: 'Who is an Owner or Admin of Acme Labs?' Then send them the copied request. If neither is available, send the request to your organization's IT or help desk.";
const UPDATES_CUE =
  "See whether a newer version is available. An update isn't a confirmed fix.";
const COPY_ERROR = "Couldn't copy the request. Try again.";
const FALLBACK = "Couldn't show sandbox recovery.";
const OFF_TITLE = "Sandboxes are off on this deployment";
const REASON_TITLE = "Sandboxes are unavailable on this deployment";
const SERVICE_TITLE = "Sandboxes are unavailable";
const UNAVAILABLE = "Can't create sandboxes: Sandboxes are unavailable.";
const UNCONFIRMED =
  "Can't create sandboxes: availability could not be confirmed.";
const GUIDE = "Open setup guide";
const GUIDE_URL = "https://docs.futureagi.com/docs/self-hosting";
const UPDATES = "Open Updates";
const CHECK_LABEL = "Check again";
const BUSY_LABEL = "Checking…";
const DISCLOSURE = "Show what will be copied";
const CHECK_SLOT = "Sandboxes availability check";
const SENTINEL = "unchanged harness clipboard";
const ALL_VIEWS = [
  [1440, "light"],
  [390, "light"],
  [1440, "dark"],
  [390, "dark"],
];
const OPPOSITE_VIEWS = [
  [1440, "light"],
  [390, "dark"],
];
const LIGHT_VIEWS = [
  [1440, "light"],
  [390, "light"],
];
const COPY_VIEWS = [...LIGHT_VIEWS, [390, "dark"]];
const PHONE_VIEWS = [
  [390, "light"],
  [390, "dark"],
];
const ROLES = ["admin", "member"];
const DEPLOYMENT = "your deployment admin";
const MEMBER = "your workspace admin";
const recipient = (role) => (role === "member" ? MEMBER : DEPLOYMENT);
const namedCopy = (role, details = false) =>
  `Copy ${details ? "details" : "request"} for ${recipient(role)}`;
const success = (role) => `Request copied. Paste it to ${recipient(role)}.`;
const actorLine = (role, change) =>
  role === "member"
    ? `Send the copied request to your workspace admin (an Owner or Admin of Acme Labs) so they can ask the person who runs Future AGI for your organization to ${change}.`
    : `Ask your deployment admin (the person who runs Future AGI for your organization) to ${change}.`;
const requestBytes = (role, cause, change, stamp = STAMP) =>
  [
    `Workspace: ${WORKSPACE}`,
    cause,
    ...(cause === SERVICE ? ["Status: 503"] : []),
    `${role === "member" ? "Please pass this to the deployment admin and ask them to" : "Please"} ${change}.`,
    `Checked at: ${stamp}`,
  ].join("\n");
const diagnosticBytes = (nonboilerplate = false) =>
  [
    `Workspace: ${WORKSPACE}`,
    "What was checked: Sandboxes availability",
    `Finding: ${SERVICE}`,
    STATUS,
    "Version: Not reported by the server",
    "Possible explanation: This deployment may be running an older version. This check did not confirm that.",
    ...(nonboilerplate ? ["Server message: Not available to share"] : []),
    `Checked at: ${STAMP}`,
    "Requested change: Please check Sandboxes and restore access.",
  ].join("\n");

const rect = (node) => node.boundingBox();
const near = (actual, expected, tolerance = 0.5) =>
  assert.ok(
    Math.abs(actual - expected) <= tolerance,
    `${actual} is not within ${tolerance}px of ${expected}`,
  );
const shown = (locator) => locator.waitFor({ state: "visible" });
const gone = (locator) => locator.waitFor({ state: "hidden" });
const text = (page, copy) => page.getByText(copy, { exact: true });
// Absence checks must also reject the old unlabelled technical value.
const anyServiceStatus = (page) =>
  text(page, STATUS).or(text(page, "503 — unavailable"));
const control = (page, name) =>
  page
    .getByRole("button", { name, exact: true })
    .or(page.getByRole("link", { name, exact: true }));
const listFrame = (page) => page.getByTestId("omega-tab-sandboxes");
const legacyPanel = (page) => page.getByTestId("sandboxes-unavailable");
const recoveryPanel = (page) => page.getByTestId("sandboxes-recovery");
const actions = (page) => recoveryPanel(page).getByTestId("recovery-actions");
const actionId = (page, id) => page.getByTestId(`recovery-action-${id}`);
const action = (page, id, name) =>
  actionId(recoveryPanel(page), id).and(
    recoveryPanel(page).getByRole("button", { name, exact: true }),
  );
const expectNoAction = async (page, id, name) => {
  assert.equal(await actionId(page, id).count(), 0, `${id} must not render`);
  for (const role of ["link", "button"]) {
    assert.equal(
      await page
        .getByRole(role, { name, exact: true, includeHidden: true })
        .count(),
      0,
      `${name} must not render a ${role}`,
    );
  }
};
const previewBox = (page) =>
  recoveryPanel(page).getByTestId("recovery-preview");
const visibleStatus = (page) =>
  recoveryPanel(page)
    .getByTestId("recovery-visible-status")
    .and(text(page, STATUS));
const legacySlot = (page) => page.getByLabel(CHECK_SLOT, { exact: true });
const slot = (page) =>
  recoveryPanel(page)
    .getByTestId("recovery-check-result")
    .and(page.getByRole("status", { name: CHECK_SLOT, exact: true }));
const field = (page) =>
  recoveryPanel(page).getByTestId("recovery-request-text");
const copyStatus = (page) =>
  recoveryPanel(page).getByTestId("recovery-copy-status");
const copyAction = (page, role, diagnostic = false) =>
  action(
    page,
    diagnostic ? "copy-details" : "copy-request",
    namedCopy(role, diagnostic),
  );
const copiedAction = (page) =>
  action(page, "copy-request", "Copied").or(
    action(page, "copy-details", "Copied"),
  );

const SCENE_CAUSE = {
  s1h: "HOST",
  s2a: "HOST",
  s3m: "HOST",
  s1b: "REASON",
  s1bm: "REASON",
  "s1-neutral": "NEUTRAL",
  s9a: "SERVICE",
  s9e: "SERVICE",
  s9m: "SERVICE",
  s9w: "SERVICE",
};

async function expectRecovery(page, cause, root = page) {
  const panel = recoveryPanel(root).and(
    root.locator(`[data-cause="${cause}"]`),
  );
  await shown(panel);
  assert.equal(await recoveryPanel(page).count(), 1);
  assert.equal(await legacyPanel(page).count(), 0);
  return panel;
}

async function expectNoPublishedResult(page) {
  await shown(slot(page));
  assert.equal(await slot(page).getAttribute("data-outcome"), "");
  assert.doesNotMatch(await slot(page).innerText(), / — (checked|tried) /);
}
const countReads = (page) => page.evaluate(() => ({ ...window.__sbxCounts }));
const countsEqual = async (page, { list = 1, settings = 0 } = {}) =>
  assert.deepEqual(await countReads(page), {
    list,
    settings,
    get: 0,
    saveSettings: 0,
    create: 0,
  });
const waitCount = (page, [key, expected]) =>
  page.waitForFunction(
    ([endpoint, n]) => window.__sbxCounts[endpoint] === n,
    [key, expected],
    { timeout: 1800 },
  );
const stage = (page, opts = {}) =>
  page.evaluate((value) => window.__sbxStage2A(value), opts);
const release = (page, key = "manual") =>
  page.evaluate((value) => window.__sbxRelease(value), key);
const readClipboard = (page) =>
  page.evaluate(() => navigator.clipboard.readText());
const downgrade = (page, overrides = {}) =>
  page.evaluate(
    (extra) => window.__sbxSetViewer({ role: "member", ...extra }),
    overrides,
  );
const noToasts = async (page) =>
  assert.equal(
    await page
      .locator(".notistack-MuiContent:visible, .MuiSnackbar-root:visible")
      .count(),
    0,
  );
const checkIdle = (page) => action(page, "check-again", CHECK_LABEL);
const checkBusy = (page) => action(page, "check-again", BUSY_LABEL);
const disclosure = (page) =>
  recoveryPanel(page)
    .getByTestId("recovery-preview-toggle")
    .and(page.getByRole("button", { name: DISCLOSURE, exact: true }));
const heading = (page, title) =>
  recoveryPanel(page)
    .locator("h2[data-recovery-heading]")
    .and(page.getByRole("heading", { name: title, level: 2, exact: true }));

async function viewportTarget(locator) {
  await shown(locator);
  const box = await rect(locator);
  assert.ok(
    box.x >= 0 &&
      box.y >= 0 &&
      box.x + box.width <= 390.5 &&
      box.y + box.height <= 844.5,
    `Outside initial phone viewport: ${JSON.stringify(box)}`,
  );
  return box;
}

async function assertBlocked(page, reason) {
  const entry = listFrame(page).getByRole("button", {
    name: "New sandbox",
    exact: true,
  });
  await shown(entry);
  assert.equal(await entry.count(), 1);
  assert.ok(await entry.isDisabled(), "New sandbox is enabled");
  const reasonId = await entry.getAttribute("aria-describedby");
  assert.ok(reasonId, "New sandbox doesn't describe its block reason");
  const described = listFrame(page).locator("[id]").filter({ hasText: reason });
  const why = described.and(page.locator(`[id=${JSON.stringify(reasonId)}]`));
  await shown(why);
  assert.equal(await why.innerText(), reason);
  return { entry, why };
}

async function assertNoAdmission(page, entry) {
  // Pointer input must reach the actual disabled control (not force-click an
  // ancestor); the Tab traversal must likewise never focus it.
  const { x, y, width, height } = await rect(entry);
  await page.mouse.click(x + width / 2, y + height / 2);
  for (let i = 0; i < 28; i += 1) {
    await page.keyboard.press("Tab");
    assert.ok(
      !(await entry.evaluate((node) => node === document.activeElement)),
    );
  }
  assert.equal(await page.getByRole("dialog").count(), 0);
  assert.equal((await countReads(page)).create, 0);
}

async function assertActionOrder(page, names) {
  await shown(actions(page));
  const actual = await actions(page)
    .getByRole("button")
    .or(actions(page).getByRole("link"))
    .all();
  assert.deepEqual(
    await Promise.all(actual.map((item) => item.innerText())),
    names,
  );
  const filled = await actions(page)
    .locator(".MuiButton-contained:visible")
    .all();
  assert.deepEqual(await Promise.all(filled.map((item) => item.innerText())), [
    names[0],
  ]);
  assert.match(
    await checkIdle(page).getAttribute("class"),
    /MuiButton-outlined/,
  );
}

async function preview(
  page,
  expected,
  role,
  diagnostic = false,
  keyboard = false,
) {
  const toggle = async (trigger) => {
    if (keyboard) {
      await tabTo(page, trigger);
      await page.keyboard.press("Enter");
    } else await trigger.click();
  };
  const trigger = disclosure(page);
  const panel = previewBox(page);
  await gone(panel);
  assert.equal(await trigger.getAttribute("aria-expanded"), "false");
  await toggle(trigger);
  await shown(panel);
  assert.equal(await trigger.getAttribute("aria-expanded"), "true");
  await shown(text(panel, `For: ${recipient(role)}`));
  if (diagnostic) {
    // The redesign has one description list under the disclosure and a
    // separate status above the actions. Verify both and their byte order.
    const rows = await panel.locator("dl").evaluate((list) =>
      Array.from(list.querySelectorAll("dt")).map((term) => {
        const value = term.nextElementSibling;
        if (value?.localName !== "dd")
          throw new Error("Missing diagnostic value");
        return `${term.textContent.trim()}: ${value.textContent.trim()}`;
      }),
    );
    const status = visibleStatus(page);
    await shown(status);
    assert.equal(await anyServiceStatus(page).count(), 1);
    assert.doesNotMatch(await panel.innerText(), /\bStatus\b|\b503\b/);
    assert.deepEqual(
      rows,
      expected.split("\n").filter((line) => line !== STATUS),
    );
    rows.splice(3, 0, await status.innerText());
    assert.equal(rows.join("\n"), expected);
  } else {
    const draft = panel.locator("pre");
    await shown(draft);
    assert.equal(await draft.textContent(), expected);
  }
  await toggle(trigger);
  await gone(panel);
  assert.equal(await trigger.getAttribute("aria-expanded"), "false");
}

async function expectResult(page, lines, outcome = "same") {
  // The normal list still owns the ready announcement after leaving recovery.
  const result = outcome === "ready" ? legacySlot(page) : slot(page);
  await shown(result);
  for (const line of lines) await shown(text(result, line));
  assert.equal(
    (await result.innerText()).replace(/\s+/g, " ").trim(),
    lines.join(" "),
  );
  assert.equal(await result.count(), 1);
  if (outcome === "ready") {
    await gone(recoveryPanel(page));
  } else {
    assert.equal(await result.getAttribute("data-outcome"), outcome);
    assert.equal(await legacyPanel(page).count(), 0);
  }
}

async function assertTimestamp(
  locator,
  stamp = STAMP,
  { unclipped = true } = {},
) {
  await locator.scrollIntoViewIfNeeded();
  const measured = await locator.evaluate((node, value) => {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    const boxes = [];
    for (let item = walker.nextNode(); item; item = walker.nextNode()) {
      const start = item.data.indexOf(value);
      if (start < 0) continue;
      for (let i = start; i < start + value.length; i += 1) {
        const range = new Range();
        range.setStart(item, i);
        range.setEnd(item, i + 1);
        boxes.push(range.getBoundingClientRect().toJSON());
      }
      let left = 0;
      let right = innerWidth;
      let top = 0;
      let bottom = innerHeight;
      let ellipsis = false;
      for (let el = item.parentElement; el; el = el.parentElement) {
        const style = getComputedStyle(el);
        ellipsis ||= style.textOverflow === "ellipsis";
        const box = el.getBoundingClientRect();
        if (["clip", "hidden", "auto", "scroll"].includes(style.overflowX)) {
          left = Math.max(left, box.left + el.clientLeft);
          right = Math.min(right, box.left + el.clientLeft + el.clientWidth);
        }
        if (["clip", "hidden", "auto", "scroll"].includes(style.overflowY)) {
          top = Math.max(top, box.top + el.clientTop);
          bottom = Math.min(bottom, box.top + el.clientTop + el.clientHeight);
        }
      }
      return { boxes, left, right, top, bottom, ellipsis };
    }
    return { boxes };
  }, stamp);
  assert.equal(measured.boxes.length, stamp.length);
  assert.equal(
    new Set(measured.boxes.map((box) => box.y)).size,
    1,
    "Timestamp wraps",
  );
  if (unclipped) {
    assert.equal(measured.ellipsis, false);
    assert.ok(
      measured.boxes.every(
        (box) =>
          box.left >= measured.left - 0.5 &&
          box.right <= measured.right + 0.5 &&
          box.top >= measured.top - 0.5 &&
          box.bottom <= measured.bottom + 0.5,
      ),
      "Timestamp glyph is clipped",
    );
  }
  assert.doesNotMatch(await locator.innerText(), /2026-11-27T/);
}

async function assertContrast(locator, minimum = 4.5) {
  const ratio = await locator.evaluate((element) => {
    const rgba = (color) => {
      const ctx = document.createElement("canvas").getContext("2d");
      ctx.canvas.width = 1;
      ctx.canvas.height = 1;
      ctx.fillStyle = color;
      ctx.fillRect(0, 0, 1, 1);
      return [...ctx.getImageData(0, 0, 1, 1).data];
    };
    const over = ([r, g, b, a], back) =>
      [r, g, b].map((value, i) => (a * value + (255 - a) * back[i]) / 255);
    const ancestors = [];
    for (let el = element; el; el = el.parentElement) ancestors.unshift(el);
    const bg = ancestors.reduce(
      (back, el) => over(rgba(getComputedStyle(el).backgroundColor), back),
      [255, 255, 255],
    );
    const fg = over(rgba(getComputedStyle(element).color), bg);
    const luminosity = (rgb) =>
      rgb
        .map((v) => v / 255)
        .map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
        .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
    const l = [luminosity(bg), luminosity(fg)];
    return (Math.max(...l) + 0.05) / (Math.min(...l) + 0.05);
  });
  assert.ok(
    ratio >= minimum,
    `Contrast ${ratio.toFixed(2)}:1 is below ${minimum}:1`,
  );
}

async function tabTo(page, target, key = "Tab") {
  await shown(target);
  for (let i = 0; i < 45; i += 1) {
    if (await target.evaluate((node) => node === document.activeElement))
      return;
    await page.keyboard.press(key);
  }
  assert.fail(`Keyboard did not reach ${await target.innerText()}`);
}
const focusIs = (locator) =>
  locator.and(locator.page().locator(":focus")).waitFor({ state: "visible" });

async function setupClipboard(page) {
  await page.evaluate(async (sentinel) => {
    const nativeWrite = (window.__sbxNativeWrite ??=
      navigator.clipboard.writeText.bind(navigator.clipboard));
    await nativeWrite(sentinel);
    window.__sbxWrites = [];
    window.__sbxClipboardMode = "accept";
    const pending = [];
    navigator.clipboard.writeText = (value) => {
      const index = window.__sbxWrites.push(value) - 1;
      const mode = window.__sbxClipboardMode;
      const write = (result) => {
        if (result === "reject")
          throw new DOMException("Fixture declined write", "NotAllowedError");
        return nativeWrite(value);
      };
      if (mode !== "hold") return Promise.resolve(mode).then(write);
      let settle;
      const completion = new Promise((resolve) => {
        settle = resolve;
      }).then(write);
      pending[index] = async (result) => {
        settle(result);
        await completion.catch(() => {});
      };
      return completion;
    };
    // Let the native write (or simulated rejection) actually finish before
    // the test takes its post-settlement UI sample.
    window.__sbxSettleWrite = (i, result) => pending[i](result);
  }, SENTINEL);
}
const clipboardMode = (page, mode) =>
  page.evaluate((value) => {
    window.__sbxClipboardMode = value;
  }, mode);
const settleWrite = (page, i, result) =>
  page.evaluate(
    ([index, outcome]) => window.__sbxSettleWrite(index, outcome),
    [i, result],
  );
const writes = (page) => page.evaluate(() => window.__sbxWrites);
const afterPaint = (page) =>
  page.evaluate(
    () =>
      new Promise((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(resolve)),
      ),
  );

async function copyAndCheck(
  page,
  role,
  expected,
  { diagnostic = false, keyboard = false } = {},
) {
  const copy = copyAction(page, role, diagnostic);
  if (keyboard) {
    await tabTo(page, copy);
    await page.keyboard.press("Enter");
  } else await copy.click();
  await shown(copiedAction(page));
  await shown(text(copyStatus(page), success(role)));
  assert.equal(await readClipboard(page), expected);
  await noToasts(page);
}

async function assertCopiedGeometry(page, restingWidth) {
  const copied = copiedAction(page);
  const label = text(copied, "Copied").and(copied.locator(":visible"));
  const icon = copied.locator("svg:visible");
  assert.match(await copied.getAttribute("class"), /MuiButton-outlined/);
  near((await rect(copied)).width, restingWidth);
  // A reserved label grid can start next to the icon while the actual
  // glyphs are centered much farther away. Measure the text, not its cell.
  const [labelBox, iconBox] = await Promise.all([
    label.evaluate((node) => {
      const content = Array.from(node.childNodes).find(
        (child) =>
          child.nodeType === Node.TEXT_NODE && child.nodeValue === "Copied",
      );
      if (!content) throw new Error("Missing visible Copied text node");
      const range = document.createRange();
      range.selectNodeContents(content);
      return range.getBoundingClientRect().toJSON();
    }),
    rect(icon),
  ]);
  assert.ok(iconBox, "Missing visible Copied check icon");
  near(labelBox.x - (iconBox.x + iconBox.width), 4);
}

async function assertFallbackField(page, expected) {
  await shown(text(copyStatus(page), COPY_ERROR));
  assert.equal(await text(page, COPY_ERROR).count(), 1);
  await focusIs(field(page));
  assert.equal(
    await field(page)
      .and(page.getByRole("textbox", { name: "Request text", exact: true }))
      .count(),
    1,
    `Fallback must be named Request text: ${await field(page).ariaSnapshot()}`,
  );
  assert.deepEqual(
    await field(page).evaluate((node) => ({
      value: node.value,
      readOnly: node.readOnly,
      start: node.selectionStart,
      end: node.selectionEnd,
    })),
    { value: expected, readOnly: true, start: 0, end: expected.length },
  );
  await noToasts(page);
}

async function assertNoCopyFeedback(page) {
  await gone(copiedAction(page));
  await gone(control(page, "Copied"));
  await gone(field(page));
  await gone(page.getByRole("textbox", { name: "Request text", exact: true }));
  await gone(text(page, COPY_ERROR));
  await gone(text(page, success("admin")));
  await gone(text(page, success("member")));
  await noToasts(page);
}

async function iconProbe(button, label, phase) {
  return button.evaluate(
    (node, { labelText, at }) => {
      const label =
        [...node.querySelectorAll("span")].find(
          (el) =>
            !el.children.length &&
            !el.closest("[aria-hidden=true]") &&
            el.textContent.trim() === labelText,
        ) ?? node;
      const walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
      let target = walker.nextNode();
      while (
        target &&
        (target.parentElement.closest("[aria-hidden=true]") ||
          !target.data.includes(labelText))
      )
        target = walker.nextNode();
      if (!target) throw new Error(`No rendered text for ${labelText}`);
      const range = new Range();
      range.selectNodeContents(target);
      const icon = node.querySelector(
        ".MuiButton-startIcon, .MuiButton-endIcon",
      );
      const svg = icon?.querySelector("svg");
      const ring = svg?.querySelector("circle");
      const root =
        ring?.closest(".MuiCircularProgress-root") ?? svg?.parentElement;
      const animations = icon?.getAnimations({ subtree: true }) ?? [];
      if (at !== null)
        for (const animation of animations) {
          animation.pause();
          animation.currentTime = at;
        }
      const box = (el) => el?.getBoundingClientRect().toJSON() ?? null;
      return {
        label: range.getBoundingClientRect().toJSON(),
        weight: getComputedStyle(target.parentElement).fontWeight,
        color: getComputedStyle(target.parentElement).color,
        slot: box(icon?.firstElementChild),
        svg: box(svg),
        root: box(root),
        rootColor: root && getComputedStyle(root).color,
        svgColor: svg && getComputedStyle(svg).color,
        stroke: ring && getComputedStyle(ring).stroke,
        ring: Boolean(ring),
        animated: animations.length,
        duration: animations.map(
          (animation) => animation.effect.getTiming().duration,
        ),
      };
    },
    { labelText: label, at: phase ?? null },
  );
}

async function paintedRing(page, button, box) {
  // Screenshot the ring itself, not its SVG layout box. Bounding a path's
  // geometry alone wouldn't catch a dash that has shrunk to a dot.
  await button.scrollIntoViewIfNeeded();
  const { x, y } = await rect(button);
  const clip = {
    x: Math.floor(box.x) - 2,
    y: Math.floor(box.y) - 2,
    width: 20,
    height: 20,
  };
  if (clip.x < x || clip.y < y)
    throw new Error("Spinner clip lies outside the button fill");
  const png = await page.screenshot({ clip });
  return page.evaluate(async (data) => {
    const image = new Image();
    image.src = `data:image/png;base64,${data}`;
    await image.decode();
    const canvas = document.createElement("canvas");
    canvas.width = image.width;
    canvas.height = image.height;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(image, 0, 0);
    const { data: rgba } = ctx.getImageData(0, 0, image.width, image.height);
    const rx = [];
    const ry = [];
    for (let i = 0; i < rgba.length; i += 4) {
      if (
        ![0, 1, 2].some(
          (component) => Math.abs(rgba[i + component] - rgba[component]) > 24,
        )
      )
        continue;
      rx.push((i / 4) % image.width);
      ry.push(Math.floor(i / 4 / image.width));
    }
    return [rx, ry].map((coords) =>
      coords.length ? Math.max(...coords) - Math.min(...coords) + 1 : 0,
    );
  }, png.toString("base64"));
}

async function spinnerStates(page, take, phases = [0, 350, 700, 1050]) {
  const button = checkIdle(page);
  await shown(button);
  await button.scrollIntoViewIfNeeded();
  const idle = await iconProbe(button, CHECK_LABEL);
  assert.equal(idle.ring, false);
  assert.equal(idle.animated, 0);
  assert.equal(idle.svgColor, idle.color);
  near(idle.slot.width, 16);
  near(idle.slot.height, 16);
  await take("idle");
  await stage(page);
  await button.click();
  const busy = checkBusy(page);
  await shown(busy);
  await waitCount(page, ["list", 2]);
  await take("busy");
  const samples = [];
  for (const phase of phases) {
    const probe = await iconProbe(busy, BUSY_LABEL, phase);
    assert.equal(probe.ring, true);
    assert.ok(
      probe.duration.includes(1400),
      `Missing 1400ms rotation: ${probe.duration}`,
    );
    assert.equal(probe.label.x, idle.label.x);
    assert.equal(probe.weight, idle.weight);
    for (const name of ["slot", "root", "svg"]) {
      near(probe[name].width, 16);
      near(probe[name].height, 16);
    }
    near(probe.root.x, idle.slot.x);
    near(probe.root.y, idle.slot.y);
    near(probe.svg.x, idle.svg.x);
    near(probe.svg.y, idle.svg.y);
    assert.deepEqual(
      [probe.rootColor, probe.svgColor, probe.stroke],
      [probe.color, probe.color, probe.color],
    );
    samples.push(await paintedRing(page, busy, probe.root));
  }
  assert.ok(
    samples.every(([w, h]) => w >= 10 && h >= 10),
    `Painted ring dimensions: ${JSON.stringify(samples)}`,
  );
  return idle;
}

async function openGuide(page, context, activate, whileAway) {
  const session = await context.newCDPSession(page);
  // Playwright pins document focus by default, even while another tab is on
  // top. Without native blur/focus a retained button can pass by accident,
  // and a removed button can never exercise the return listener.
  await session.send("Emulation.setFocusEmulationEnabled", { enabled: false });
  await page.bringToFront();
  await page.evaluate(() => {
    const nativeOpen = window.open;
    window.__sbxGuideOpens = [];
    window.__sbxRestoreOpen = () => {
      window.open = nativeOpen;
    };
    window.open = (...args) => {
      window.__sbxGuideOpens.push(args);
      return nativeOpen.apply(window, args);
    };
  });
  try {
    const [popup] = await Promise.all([
      context.waitForEvent("page", { timeout: 5000 }),
      activate(),
    ]);
    await popup.waitForURL(GUIDE_URL);
    assert.deepEqual(await page.evaluate(() => window.__sbxGuideOpens), [
      [GUIDE_URL, "_blank", "noopener,noreferrer"],
    ]);
    await popup.bringToFront();
    await page.waitForFunction(() => !document.hasFocus());
    await whileAway?.();
    await popup.close();
    await page.bringToFront();
    await page.waitForFunction(() => document.hasFocus());
  } finally {
    await page.evaluate(() => window.__sbxRestoreOpen());
    await session.send("Emulation.setFocusEmulationEnabled", { enabled: true });
    await session.detach();
  }
}

async function launchGuide(
  page,
  context,
  { keyboard = false, whileAway = null } = {},
) {
  const guide = action(page, "open-setup-guide", GUIDE);
  await shown(guide);
  const opened = [];
  const recordPopup = (newPage) => opened.push(newPage);
  context.on("page", recordPopup);
  const before = await countReads(page);
  const reads = [];
  const recordRequest = (request) => {
    if (["fetch", "xhr"].includes(request.resourceType()))
      reads.push(request.method());
  };
  page.on("request", recordRequest);
  try {
    if (keyboard) await tabTo(page, guide);
    await openGuide(
      page,
      context,
      () => (keyboard ? page.keyboard.press("Enter") : guide.click()),
      whileAway &&
        (async () => {
          // Explicit staged passive read is fixture input, not a guide side effect.
          assert.deepEqual(await countReads(page), before);
          await whileAway();
        }),
    );
    if (!whileAway)
      await shown(
        text(recoveryPanel(page).getByTestId("recovery-timing"), GUIDE_CUE),
      );
    await afterPaint(page);
    assert.equal(opened.length, 1);
    assert.deepEqual(reads, []);
    if (!whileAway) assert.deepEqual(await countReads(page), before);
  } finally {
    page.off("request", recordRequest);
    context.off("page", recordPopup);
  }
}

async function assertResultGeometry(page, lines) {
  await expectResult(page, lines);
  const actionBox = await rect(actions(page));
  const slotBox = await rect(slot(page));
  assert.ok(slotBox.y >= actionBox.y + actionBox.height - 0.5);
  assert.ok(
    (await rect(text(page, GUIDE_CUE))).y < actionBox.y,
    "Guide cue follows actions",
  );
  for (const line of lines) await assertContrast(text(page, line));
  await assertTimestamp(slot(page));
}

async function assertPhoneActions(
  page,
  names,
  { reserveCopyWidth = null, disclosureVisible = true } = {},
) {
  await shown(actions(page));
  const frame = await rect(listFrame(page));
  const group = await rect(actions(page));
  near(group.x, frame.x + 16);
  near(group.x + group.width, frame.x + frame.width - 16);
  const boxes = [];
  const cells = [];
  for (const name of names) {
    const button = actions(page).getByRole("button", { name, exact: true });
    await shown(button);
    const box = await rect(button);
    assert.ok(box && box.height >= 44, `${name} is shorter than 44px`);
    near(box.x, group.x);
    near(box.width, group.width);
    boxes.push(box);
    // L028 measures gaps between action cells (SPEC.md:1206–1207).
    // Inline confirmation and member help are inside the Copy cell (:576–578).
    const cell = await button.evaluate((node) => {
      const row = node.closest('[data-testid="recovery-actions"]');
      const parent = Array.from(row.children).find((child) =>
        child.contains(node),
      );
      return parent.getBoundingClientRect().toJSON();
    });
    near(cell.x, group.x);
    near(cell.width, group.width);
    near(box.y, cell.y);
    cells.push(cell);
  }
  for (let i = 1; i < cells.length; i += 1) {
    near(cells[i].top - cells[i - 1].bottom, 8);
  }
  if (reserveCopyWidth !== null) near(boxes[0].width, reserveCopyWidth);
  if (disclosureVisible) {
    await shown(disclosure(page));
    assert.ok((await rect(disclosure(page))).height >= 44);
  }
}

const bodyPair = async (page, title, cause, role, change) => {
  await shown(heading(page, title));
  await shown(text(page, cause));
  await shown(text(page, actorLine(role, change)));
};

async function driveManual(
  page,
  take,
  { next = false, keyboard = false, repeat = false, settings = false } = {},
) {
  const button = checkIdle(page);
  await stage(page, { next, settings });
  if (keyboard) {
    await tabTo(page, button);
    await page.keyboard.press("Enter");
  } else await button.click();
  const busy = checkBusy(page);
  await shown(busy);
  if (repeat) {
    // Native input on the busy button is not locator.click() (Playwright
    // would intentionally refuse a control with aria-disabled=true).
    if (keyboard) {
      await focusIs(busy);
      await page.keyboard.press("Space");
    } else {
      const { x, y, width, height } = await rect(busy);
      await page.mouse.click(x + width / 2, y + height / 2);
    }
  }
  await waitCount(page, ["list", 2]);
  await take("busy");
}

async function runGate2A(browser, open, check) {
  const tests = [];
  const add = (id, scene, role, matrix, run, opts = {}, variant = "") => {
    for (const [width, mode] of matrix) {
      tests.push({
        id: [id, scene, role, width, mode, variant].filter(Boolean).join(" "),
        scene,
        role,
        width,
        mode,
        run,
        opts,
      });
    }
  };
  const doneShots = new Set();

  for (const role of ROLES) {
    for (const [scene, why] of [
      [
        role === "admin" ? "s1h" : "s3m",
        "Can't create sandboxes: no sandbox host is connected.",
      ],
      [
        role === "admin" ? "s1b" : "s1bm",
        "Can't create sandboxes: an upgrade is in progress.",
      ],
      ["s1-neutral", UNAVAILABLE],
    ]) {
      for (const nonempty of [false, true]) {
        add(
          "S1-OFF-ENTRY",
          scene,
          role,
          [[390, "dark"]],
          async ({ page, take }) => {
            if (scene === "s1-neutral") {
              await page.waitForFunction(
                () => window.__sbxListStatus("ws-a") === "error",
                null,
                { timeout: 1800 },
              );
              assert.equal(
                await page.evaluate(() => window.__sbxListCache2A().rowCount),
                nonempty ? 1 : 0,
              );
            }
            const { entry } = await assertBlocked(page, why);
            assert.equal(
              await page.evaluate(
                () => document.querySelector("main#main-content").scrollTop,
              ),
              0,
            );
            assert.ok(
              (await viewportTarget(control(page, namedCopy(role)))).height >=
                44,
            );
            await gone(text(page, `For: ${recipient(role)}`));
            await take("idle");
            await assertNoAdmission(page, entry);
            await countsEqual(page);
          },
          { nonempty },
          nonempty ? "nonempty" : "empty",
        );
      }
    }
  }

  add(
    "S2-GUIDE-READ",
    "s2a",
    "admin",
    ALL_VIEWS,
    async ({ page, context, take }) => {
      await launchGuide(page, context);
      await take("after-popup");
      const guide = await iconProbe(
        action(page, "open-setup-guide", GUIDE),
        GUIDE,
      );
      const idle = await iconProbe(checkIdle(page), CHECK_LABEL);
      near(guide.svg.x - guide.label.right, 6);
      near(idle.label.x - idle.svg.right, 6);
      await stage(page);
      await checkIdle(page).click();
      const busy = checkBusy(page);
      await shown(busy);
      const tap = await rect(busy);
      await page.mouse.click(tap.x + tap.width / 2, tap.y + tap.height / 2);
      await countsEqual(page, { list: 2 });
      await take("busy");
      for (const phase of [0, 700]) {
        const sample = await iconProbe(busy, BUSY_LABEL, phase);
        assert.equal(sample.ring, true);
        for (const box of [sample.root, sample.svg]) {
          near(box.width, 16);
          near(box.height, 16);
          near(box.x, idle.svg.x);
          near(box.y, idle.svg.y);
        }
        assert.deepEqual(
          [sample.rootColor, sample.svgColor, sample.stroke],
          [sample.color, sample.color, sample.color],
        );
        assert.ok(
          (await paintedRing(page, busy, sample.root)).every((n) => n >= 10),
        );
      }
      await release(page);
      await assertResultGeometry(page, [
        `Still off — checked ${STAMP}`,
        HOST_NEXT,
      ]);
      const settled = await iconProbe(checkIdle(page), CHECK_LABEL);
      assert.equal(idle.ring || settled.ring, false);
      assert.equal(settled.svgColor, settled.color);
      await take("result");
      await countsEqual(page, { list: 2 });
    },
  );
  add(
    "S2-GUIDE-READ",
    "s2a",
    "admin",
    ALL_VIEWS,
    async ({ page, take }) => {
      await driveManual(page, take, { next: true, repeat: true });
      await release(page);
      await expectResult(
        page,
        [`The sandbox list is available — checked ${STAMP}`],
        "ready",
      );
      await gone(text(page, "You can create a sandbox."));
      assert.equal(
        await listFrame(page)
          .getByRole("button", { name: "New sandbox" })
          .filter({ visible: true })
          .and(page.locator(":enabled"))
          .count(),
        0,
      );
      await countsEqual(page, { list: 2 });
    },
    { next: "ready" },
    "list-only",
  );

  add(
    "S3-MEMBER-JOURNEY",
    "s3m",
    "member",
    PHONE_VIEWS,
    async ({ page, take }) => {
      await bodyPair(page, OFF_TITLE, HOST, "member", HOST_CHANGE);
      for (const sentence of [HOST, MEMBER_HELP]) {
        await viewportTarget(text(page, sentence));
        await assertContrast(text(page, sentence));
      }
      await gone(text(page, `For: ${MEMBER}`));
      await assertMemberCell(page);
      const expected = requestBytes("member", HOST, HOST_CHANGE);
      await take("idle");
      await copyAndCheck(page, "member", expected);
      await take("copied");
      await preview(page, expected, "member");
      assert.equal(await recoveryPanel(page).getByRole("link").count(), 0);
      assert.deepEqual(
        await actions(page).getByRole("button").allInnerTexts(),
        ["Copied", CHECK_LABEL],
      );
      await expectNoAction(page, "open-setup-guide", GUIDE);
      await expectNoAction(page, "open-updates", UPDATES);
      await expectNoAction(page, "open-settings", "Open Sandbox settings");
      await expectNoAction(page, "learn-more", "Learn more");
      await countsEqual(page);
    },
  );

  for (const [scene, role] of [
    ["s2a", "admin"],
    ["s1h", "admin"],
    ["s3m", "member"],
  ]) {
    add(
      "R2-C1-ADMIN-LINE",
      scene,
      role,
      OPPOSITE_VIEWS,
      async ({ page, context, take, width }) => {
        await bodyPair(page, OFF_TITLE, HOST, role, HOST_CHANGE);
        const order = [
          namedCopy(role),
          ...(role === "admin" ? [GUIDE] : []),
          CHECK_LABEL,
        ];
        await gone(text(page, `For: ${recipient(role)}`));
        if (width === 390)
          assert.ok(
            (await viewportTarget(control(page, namedCopy(role)))).height >= 44,
          );
        await assertActionOrder(page, order);
        if (role === "member") {
          await gone(text(page, ADMIN_LINE));
          await expectNoAction(page, "open-setup-guide", GUIDE);
        } else {
          const line = text(page, ADMIN_LINE);
          await shown(line);
          assert.ok((await rect(line)).y < (await rect(actions(page))).y);
          await launchGuide(page, context);
          await shown(line);
          await driveManual(page, take, { next: true });
          await release(page);
          await shown(text(page, UPGRADE));
          await gone(line);
          await expectNoAction(page, "open-setup-guide", GUIDE);
        }
      },
      { next: "upgrade" },
    );
  }

  for (const [variant, next] of [
    ["same-and-copy", null],
    ["guide-return", null],
    ["guide-disappears", "upgrade"],
    ["list-only", "ready"],
  ]) {
    add(
      "R2-FOCUS-KBD",
      "s2a",
      "admin",
      LIGHT_VIEWS,
      async ({ page, context, take }) => {
        if (variant === "same-and-copy") {
          const copy = copyAction(page, "admin");
          await tabTo(page, copy);
          const origin = await copy.elementHandle();
          await clipboardMode(page, "hold");
          await page.keyboard.press("Enter");
          assert.ok(
            await origin.evaluate((node) => document.activeElement === node),
          );
          assert.deepEqual(await writes(page), [
            requestBytes("admin", HOST, HOST_CHANGE),
          ]);
          await settleWrite(page, 0, "accept");
          await focusIs(copiedAction(page));
          assert.ok(
            await origin.evaluate((node) => document.activeElement === node),
          );
        } else if (variant.includes("guide")) {
          await launchGuide(page, context, {
            keyboard: true,
            ...(next && {
              whileAway: async () => {
                await stage(page, { next: true, hold: null });
                await page.evaluate(() => window.__sbxPassiveList());
                await expectRecovery(page, "REASON");
                await shown(text(page, UPGRADE));
                await expectNoAction(page, "open-setup-guide", GUIDE);
              },
            }),
          });
          const target = next
            ? checkIdle(page)
            : action(page, "open-setup-guide", GUIDE);
          await focusIs(target).catch(async (error) => {
            const active = await page.evaluate(() => {
              const element = document.activeElement;
              return {
                documentFocused: document.hasFocus(),
                tag: element?.tagName,
                action: element?.getAttribute("data-recovery-action"),
                recoveryHeading: element?.hasAttribute("data-recovery-heading"),
              };
            });
            throw new Error(
              `Guide return focused ${JSON.stringify(active)}; ${error.message}`,
            );
          });
          await countsEqual(page, { list: next ? 2 : 1 });
          return;
        }
        const button = checkIdle(page);
        await tabTo(page, button);
        const origin = await button.elementHandle();
        await driveManual(page, take, {
          keyboard: true,
          repeat: true,
          next: Boolean(next),
        });
        await focusIs(checkBusy(page));
        assert.ok(
          await origin.evaluate((node) => document.activeElement === node),
        );
        await countsEqual(page, { list: 2 });
        await release(page);
        if (next === "ready") {
          await expectResult(
            page,
            [`The sandbox list is available — checked ${STAMP}`],
            "ready",
          );
          await focusIs(
            listFrame(page).getByRole("heading", {
              name: "Sandboxes",
              exact: true,
            }),
          );
        } else {
          if (next) await expectNoAction(page, "open-setup-guide", GUIDE);
          await focusIs(checkIdle(page));
          if (!next)
            assert.ok(
              await origin.evaluate((node) => document.activeElement === node),
            );
        }
        await countsEqual(page, { list: 2 });
      },
      next ? { next } : {},
      variant,
    );
  }

  for (const revoke of [false, true]) {
    add(
      "R2-FOCUS-KBD",
      "s9a",
      "admin",
      LIGHT_VIEWS,
      async ({ page }) => {
        const update = action(page, "open-updates", UPDATES);
        await tabTo(page, update);
        await page.keyboard.press("Enter");
        await shown(page.getByTestId("host-updates-page"));
        await gone(recoveryPanel(page));
        await gone(legacyPanel(page));
        if (revoke)
          await page.evaluate(() =>
            window.__sbxSetViewer({ canOpenUpdates: false }),
          );
        await page.evaluate(() => window.__sbxBack());
        await focusIs(revoke ? checkIdle(page) : update);
        await expectRecovery(page, "SERVICE");
        if (revoke) await expectNoAction(page, "open-updates", UPDATES);
        assert.equal((await countReads(page)).create, 0);
      },
      {},
      revoke ? "updates-revoked" : "updates-return",
    );
  }

  const copyScenes = [
    ["s1bm", "member", requestBytes("member", UPGRADE, UPGRADE_CHANGE), false],
    ["s9a", "admin", diagnosticBytes(), true],
  ];
  for (const [scene, role, expected, diagnostic] of copyScenes) {
    add(
      "R2-CLIPBOARD-FALLBACK",
      scene,
      role,
      COPY_VIEWS,
      async ({ page, take }) => {
        const copy = copyAction(page, role, diagnostic);
        await preview(page, expected, role, diagnostic);
        await clipboardMode(page, "reject");
        await tabTo(page, copy);
        await page.keyboard.press("Enter");
        await assertFallbackField(page, expected);
        assert.deepEqual(await writes(page), [expected]);
        assert.equal(await readClipboard(page), SENTINEL);
        await take("fallback");
        await page.keyboard.press("Control+c");
        await page.evaluate(() => {
          const sink = document.createElement("textarea");
          sink.setAttribute("aria-label", "Harness native paste target");
          document.body.append(sink);
          // Keep the target directly after the selected field in Tab order.
          document.activeElement.insertAdjacentElement("afterend", sink);
        });
        await page.keyboard.press("Tab");
        const paste = page.getByRole("textbox", {
          name: "Harness native paste target",
        });
        await focusIs(paste);
        await page.keyboard.press("Control+v");
        assert.equal(await paste.inputValue(), expected);
        await page.keyboard.press("Shift+Tab");
        await focusIs(field(page));
        await page.keyboard.press("Shift+Tab");
        await focusIs(copy);
        await clipboardMode(page, "accept");
        await page.keyboard.press("Enter");
        await shown(copiedAction(page));
        await gone(field(page));
        assert.deepEqual(await writes(page), [expected, expected]);
        assert.equal(await readClipboard(page), expected);
        await countsEqual(page);
      },
    );

    add(
      "S4-COPY-OUTCOMES",
      scene,
      role,
      PHONE_VIEWS,
      async ({ page, take }) => {
        await gone(text(page, `For: ${recipient(role)}`));
        const resting = await rect(control(page, namedCopy(role, diagnostic)));
        await copyAndCheck(page, role, expected, { diagnostic });
        await take("copied");
        await assertCopiedGeometry(page, resting.width);
        await clipboardMode(page, "reject");
        await copiedAction(page).click();
        await assertFallbackField(page, expected);
        await shown(control(page, namedCopy(role, diagnostic)));
        await gone(text(page, success(role)));
        await page.clock.fastForward(4100);
        await assertFallbackField(page, expected);
        assert.deepEqual(await writes(page), [expected, expected]);
        await countsEqual(page);
      },
      {},
      "second-write-rejected",
    );

    for (const scope of [
      "workspace",
      ...(diagnostic ? ["permission"] : []),
      "same-snapshot",
    ]) {
      for (const resolution of ["accept", "reject"]) {
        add(
          "S4-COPY-OUTCOMES",
          scene,
          role,
          PHONE_VIEWS,
          async ({ page }) => {
            const copy = copyAction(page, role, diagnostic);
            await preview(page, expected, role, diagnostic);
            await clipboardMode(page, "hold");
            await copy.click();
            assert.deepEqual(await writes(page), [expected]);
            if (scope === "workspace") {
              await page.evaluate(() =>
                window.__sbxSetWorkspace({
                  currentWorkspaceId: "ws-b",
                  currentWorkspaceDisplayName: "Harness Team",
                }),
              );
              await waitCount(page, ["list", 2]);
              await shown(text(page, diagnostic ? SERVICE : UPGRADE));
              await shown(copy);
              await preview(
                page,
                expected.replace(
                  `Workspace: ${WORKSPACE}`,
                  "Workspace: Harness Team",
                ),
                role,
                diagnostic,
              );
            } else if (scope === "permission") {
              await downgrade(page);
              await shown(control(page, namedCopy("member")));
            } else {
              await clipboardMode(page, "accept");
              await copy.click();
              await shown(copiedAction(page));
              await shown(text(copyStatus(page), success(role)));
              assert.deepEqual(await writes(page), [expected, expected]);
              await page.clock.fastForward(2000);
            }
            const active = await page.evaluateHandle(
              () => document.activeElement,
            );
            if (scope !== "same-snapshot") await assertNoCopyFeedback(page);
            await settleWrite(page, 0, resolution);
            await afterPaint(page);
            const focus = await active.evaluate(
              (el) => el === document.activeElement,
            );
            assert.ok(focus, "Late copy completion moved focus");
            if (scope === "same-snapshot") {
              await shown(copiedAction(page));
              await shown(text(copyStatus(page), success(role)));
              await gone(field(page));
              await gone(text(page, COPY_ERROR));
              // The old completion must not restart the second write's timer.
              await page.clock.fastForward(2100);
              await assertNoCopyFeedback(page);
            } else await assertNoCopyFeedback(page);
            await countsEqual(page, { list: scope === "workspace" ? 2 : 1 });
          },
          {},
          `${scope}-${resolution}`,
        );
      }
    }
  }
  add(
    "S4-COPY-OUTCOMES",
    "s9a",
    "admin",
    PHONE_VIEWS,
    async ({ page, take }) => {
      await driveManual(page, take);
      await release(page);
      await expectResult(page, [
        `Still unavailable — checked ${STAMP}`,
        "Share the details with your deployment admin.",
      ]);
      await assertTimestamp(slot(page));
      await disclosure(page).click();
      const row = previewBox(page)
        .locator("dt")
        .filter({ hasText: /^Checked at$/ })
        .locator("+ dd");
      await shown(row);
      await assertTimestamp(row);
    },
    {},
    "diagnostic-timestamp",
  );

  for (const [scene, role] of [
    ["s2a", "admin"],
    ["s3m", "member"],
    ["s9a", "admin"],
  ]) {
    for (const changed of [false, true]) {
      add(
        "COV-PARTIAL-LAST-CHECKED",
        scene,
        role,
        ALL_VIEWS,
        async ({ page, take }) => {
          await waitCount(page, ["list", 1]);
          await gone(text(page, `Last checked ${STAMP}`));
          await page.clock.setFixedTime(new Date(FIXED_TIME));
          await release(page, "initial");
          await expectRecovery(page, SCENE_CAUSE[scene]);
          await expectNoPublishedResult(page);
          const initial = text(slot(page), `Last checked ${STAMP}`);
          await shown(initial);
          assert.equal(await initial.count(), 1);
          await assertTimestamp(initial);
          await take("idle");
          await page.clock.setFixedTime(new Date(FIXED_TIME + 3000));
          await stage(page, { hold: null, next: changed });
          await page.evaluate(() => window.__sbxPassiveList());
          const retained = `Last checked ${changed ? "27 Nov 2026, 14:32:18 UTC" : STAMP}`;
          await expectRecovery(page, changed ? "REASON" : SCENE_CAUSE[scene]);
          await shown(text(slot(page), retained));
          if (changed) await gone(initial);
          await page.clock.setFixedTime(new Date(FIXED_TIME + 6000));
          await stage(page, { next: changed });
          await checkIdle(page).click();
          await shown(checkBusy(page));
          await gone(text(page, retained));
          await expectNoPublishedResult(page);
          await take("busy");
          await release(page);
          const cause = changed
            ? "upgrade"
            : scene === "s9a"
              ? "service"
              : "host";
          const prefix = cause === "host" ? "Still off" : "Still unavailable";
          const stamp = "27 Nov 2026, 14:32:21 UTC";
          const end =
            cause === "host"
              ? HOST_NEXT
              : cause === "service"
                ? "Share the details with your deployment admin."
                : "Try again after the upgrade finishes.";
          await expectResult(page, [`${prefix} — checked ${stamp}`, end]);
          await assertTimestamp(slot(page), stamp);
          await take("result");
          await countsEqual(page, { list: 3 });
          if (changed) {
            // A fresh scope with an unanswered then denied read never gets
            // either timestamp from the previously rendered scope.
            await page.evaluate(() => {
              window.__sbxHold("denied");
              window.__sbxSetReplies("list", [
                { hold: "denied", wire: { status: 403, code: "forbidden" } },
              ]);
              window.__sbxSetWorkspace({
                currentWorkspaceId: "ws-b",
                currentWorkspaceDisplayName: "Harness Team",
              });
            });
            await waitCount(page, ["list", 4]);
            await gone(page.getByText(/Last checked| — checked /));
            await release(page, "denied");
            await page.waitForFunction(
              () => window.__sbxListStatus("ws-b") === "error",
              null,
              { timeout: 1800 },
            );
            await gone(page.getByText(/Last checked| — checked /));
            await countsEqual(page, { list: 4 });
          }
        },
        { holdInitial: true, next: "upgrade", initialEarlier: true },
        changed ? "changed-passive" : "same-passive",
      );
    }
    add(
      "COV-PARTIAL-SPINNER",
      scene,
      role,
      ALL_VIEWS,
      async ({ page, take }) => {
        const idle = await spinnerStates(page, take);
        await release(page);
        await shown(checkIdle(page));
        const settled = await iconProbe(checkIdle(page), CHECK_LABEL);
        assert.equal(settled.ring, false);
        assert.equal(settled.animated, 0);
        assert.equal(settled.label.x, idle.label.x);
        assert.equal(settled.weight, idle.weight);
        await countsEqual(page, { list: 2 });
      },
    );
  }

  for (const [scene, role] of [
    ["s9a", "admin"],
    ["s9e", "admin"],
    ["s9m", "member"],
  ]) {
    add(
      "COV-PARTIAL-STATUS-503",
      scene,
      role,
      ALL_VIEWS,
      async ({ page, width, take }) => {
        await bodyPair(page, SERVICE_TITLE, SERVICE, role, SERVICE_CHANGE);
        await gone(text(page, `For: ${recipient(role)}`));
        const status = visibleStatus(page);
        const expected =
          role === "admin"
            ? diagnosticBytes()
            : requestBytes(role, SERVICE, SERVICE_CHANGE);
        if (role === "member") {
          await gone(anyServiceStatus(page));
          await gone(
            recoveryPanel(page).getByTestId("recovery-visible-status"),
          );
          await gone(previewBox(page));
        } else {
          await shown(status);
          assert.equal(await status.count(), 1);
          assert.ok(
            (await rect(text(page, SERVICE))).y < (await rect(status)).y,
          );
          assert.ok((await rect(status)).y < (await rect(actions(page))).y);
          if (width === 390) await viewportTarget(status);
          await gone(text(page, "Version"));
          await gone(previewBox(page));
        }
        await take("idle");
        const resting = await rect(
          control(page, namedCopy(role, role === "admin")),
        );
        await copyAndCheck(page, role, expected, {
          diagnostic: role === "admin",
        });
        await assertCopiedGeometry(page, resting.width);
        await take("copied");
        await preview(page, expected, role, role === "admin");
        await countsEqual(page);
      },
    );
  }

  for (const [scene, role, entitled] of [
    ["s9a", "admin", true],
    ["s9e", "admin", false],
    ["s9w", "workspace-admin", false],
    ["s9m", "member", false],
  ]) {
    add(
      "COV-PARTIAL-UPDATES",
      scene,
      role,
      ALL_VIEWS,
      async ({ page, width }) => {
        const name = namedCopy(role, role !== "member");
        if (!entitled) {
          await shown(control(page, name));
          await expectNoAction(page, "open-updates", UPDATES);
          await gone(text(page, UPDATES_CUE));
        } else {
          await assertActionOrder(page, [name, UPDATES, CHECK_LABEL]);
          await shown(text(page, UPDATES_CUE));
          await gone(text(page, `For: ${DEPLOYMENT}`));
          assert.equal(
            await page.evaluate(
              () => document.querySelector("main#main-content").scrollTop,
            ),
            0,
          );
          if (width === 390)
            for (const label of [name, UPDATES]) {
              assert.ok(
                (await viewportTarget(control(page, label))).height >= 44,
              );
            }
        }
        await countsEqual(page);
      },
    );
  }

  for (const [scene, cause, change] of [
    ["s3m", HOST, HOST_CHANGE],
    ["s1bm", UPGRADE, UPGRADE_CHANGE],
  ]) {
    for (const staleCache of [false, true]) {
      add(
        "COV-PARTIAL-ADMIN-NAME",
        scene,
        "member",
        ALL_VIEWS,
        async ({ page, rosterRequests }) => {
          const help = text(page, MEMBER_HELP);
          await shown(help);
          assert.equal(await help.count(), 1);
          await assertMemberCell(page);
          const expected = requestBytes("member", cause, change);
          await gone(text(page, `For: ${MEMBER}`));
          await copyAndCheck(page, "member", expected);
          await preview(page, expected, "member");
          assert.doesNotMatch(
            await page.locator("body").innerText(),
            /Riley Admin/,
          );
          assert.doesNotMatch(await readClipboard(page), /Riley Admin/);
          assert.equal(
            await recoveryPanel(page)
              .locator('a[href*="members"],a[href*="manage-team"]')
              .count(),
            0,
          );
          assert.deepEqual(rosterRequests, []);
          await countsEqual(page);
        },
        { staleCache },
        staleCache ? "stale-roster" : "no-roster",
      );
    }
  }

  for (const scene of ["s9a", "s9e"]) {
    for (const variant of ["completed", "manual-held", "copy-held"]) {
      add(
        "S9-ADMIN-TO-MEMBER",
        scene,
        "admin",
        COPY_VIEWS,
        async ({ page, width, take }) => {
          const fitEntry = async () => {
            const { entry, why } = await assertBlocked(page, UNAVAILABLE);
            if (width === 390) {
              await viewportTarget(entry);
              await viewportTarget(why);
            }
          };
          await fitEntry();
          await preview(page, diagnosticBytes(), "admin", true);
          if (variant === "copy-held") {
            await clipboardMode(page, "hold");
            await control(page, namedCopy("admin", true)).click();
            assert.deepEqual(await writes(page), [diagnosticBytes()]);
          } else {
            await driveManual(page, take);
            if (variant === "completed") {
              await release(page);
              await expectResult(page, [
                `Still unavailable — checked ${STAMP}`,
                "Share the details with your deployment admin.",
              ]);
            }
          }
          await page.evaluate(() => {
            const frame = document.querySelector(
              '[data-testid="omega-tab-sandboxes"]',
            );
            let memberSeen = false;
            window.__sbxLeaks = [];
            const sample = () => {
              const visible = frame.innerText;
              memberSeen ||= visible.includes(
                "Copy request for your workspace admin",
              );
              if (!memberSeen) return;
              const privileged = [
                "503 — unavailable",
                "Copy details for your deployment admin",
                "Open Updates",
                "Open Sandbox settings",
                "For: your deployment admin",
                "Request copied. Paste it to your deployment admin.",
                "See whether a newer version is available.",
              ];
              window.__sbxLeaks.push(
                ...privileged.filter((value) => visible.includes(value)),
              );
              if (
                frame.querySelector(
                  [
                    '[data-testid="sandbox-settings-link"]',
                    '[data-testid="recovery-action-open-settings"]',
                    '[data-testid="recovery-action-open-updates"]',
                    '[data-testid="recovery-action-copy-details"]',
                    '[data-testid="recovery-visible-status"]',
                    '[data-testid="recovery-request-text"]',
                    '[data-testid="recovery-preview"] dl',
                    '[aria-label="Request text"]',
                    "table",
                    '[role="table"]',
                  ].join(","),
                )
              )
                window.__sbxLeaks.push("Privileged entry, field or table");
            };
            new MutationObserver(sample).observe(frame, {
              subtree: true,
              childList: true,
              characterData: true,
              attributes: true,
            });
          });
          await downgrade(page);
          await shown(control(page, namedCopy("member")));
          await page.evaluate(() =>
            document.querySelector("main#main-content").scrollTo(0, 0),
          );
          await fitEntry();
          if (variant === "manual-held") {
            assert.equal(
              await page.evaluate(() => window.__sbxListCache2A().canEdit),
              true,
              "Downgrade must leave the cached positive edit bit in place",
            );
            await release(page);
          }
          if (variant === "copy-held") await settleWrite(page, 0, "accept");
          await afterPaint(page);
          await assertNoCopyFeedback(page);
          await bodyPair(
            page,
            SERVICE_TITLE,
            SERVICE,
            "member",
            SERVICE_CHANGE,
          );
          await assertActionOrder(page, [namedCopy("member"), CHECK_LABEL]);
          if (variant !== "copy-held")
            await expectResult(page, [
              `Still unavailable — checked ${STAMP}`,
              MEMBER_NEXT,
            ]);
          const expected = requestBytes("member", SERVICE, SERVICE_CHANGE);
          await preview(page, expected, "member");
          assert.deepEqual(await page.evaluate(() => window.__sbxLeaks), []);
          await clipboardMode(page, "accept");
          await copyAndCheck(page, "member", expected);
          await countsEqual(page, { list: variant === "copy-held" ? 1 : 2 });
        },
        { heldAuthority: variant === "manual-held" },
        variant,
      );
    }
  }

  for (const role of ROLES) {
    for (const fault of ["throw", "malformed", "stale"]) {
      add(
        "BS-RESOLVER-FROZEN",
        "s1h",
        role,
        OPPOSITE_VIEWS,
        async ({ page }) => {
          await shown(text(legacyPanel(page), FALLBACK));
          assert.equal(await recoveryPanel(page).count(), 0);
          const { entry } = await assertBlocked(page, UNCONFIRMED);
          await shown(control(legacyPanel(page), CHECK_LABEL));
          for (const label of [
            namedCopy("admin"),
            namedCopy("member"),
            GUIDE,
            UPDATES,
            "Open Sandbox settings",
            DISCLOSURE,
          ]) {
            await gone(control(page, label));
          }
          await gone(listFrame(page).getByTestId("sandbox-settings-link"));
          await gone(legacyPanel(page).getByRole("table"));
          await gone(text(page, HOST));
          await gone(legacySlot(page));
          await assertNoCopyFeedback(page);
          await assertNoAdmission(page, entry);
          assert.equal(await readClipboard(page), SENTINEL);
          assert.deepEqual(await writes(page), []);
          await countsEqual(page);
        },
        { fault },
        fault,
      );
    }
  }

  const wireVariants = [
    [
      "R3-GAP-S1-WIRE-CONFLICT",
      LIGHT_VIEWS,
      409,
      { reason: UPGRADE, message: MAINTENANCE },
      "neutral",
      "canonical-conflict",
    ],
    [
      "R3-GAP-S1-WIRE-CONFLICT",
      LIGHT_VIEWS,
      409,
      {
        reason: "Sandboxes are not enabled on this deployment.",
        message: "Sandboxes are paused for this region.",
      },
      "neutral",
      "stock-conflict",
    ],
    [
      "R3-GAP-S1-WIRE-CONFLICT",
      LIGHT_VIEWS,
      409,
      {
        reason: UPGRADE,
        message: "Sandboxes are not enabled on this deployment.",
      },
      "upgrade",
      "canonical-control",
    ],
  ];
  for (const status of [409, 503]) {
    const fallback = status === 409 ? "neutral" : "service";
    wireVariants.push(
      [
        "R3-B4-CONFLICT",
        OPPOSITE_VIEWS,
        status,
        {
          reason: MAINTENANCE,
          message:
            "Sandboxes are turned off on this deployment during an upgrade.",
        },
        fallback,
        "conflict",
      ],
      [
        "R3-B4-STOCK-SUBSTANTIVE",
        OPPOSITE_VIEWS,
        status,
        {
          reason: "Sandboxes aren't set up.",
          message: "Sandboxes are paused for this region.",
        },
        fallback,
        "stock-substantive",
      ],
      [
        "R3-B4-MESSAGE-FALLBACK",
        OPPOSITE_VIEWS,
        status,
        {
          message:
            "  SANDBOXES ARE TURNED OFF ON THIS DEPLOYMENT DURING AN UPGRADE.  ",
        },
        "upgrade",
        "message-only",
      ],
      [
        "R3-B4-MESSAGE-FALLBACK",
        OPPOSITE_VIEWS,
        status,
        {
          reason: "Sandboxes aren't set up.",
          message:
            "  SANDBOXES ARE TURNED OFF ON THIS DEPLOYMENT DURING AN UPGRADE.  ",
        },
        "upgrade",
        "stock-reason",
      ],
      [
        "R3-B4-MESSAGE-FALLBACK",
        OPPOSITE_VIEWS,
        status,
        { reason: UPGRADE, message: "Sandboxes are paused for this region." },
        "upgrade",
        "canonical-reason",
      ],
    );
  }
  for (const [id, matrix, status, raw, outcome, variant] of wireVariants) {
    for (const role of ROLES) {
      add(
        id,
        role === "admin" ? "s1b" : "s1bm",
        role,
        matrix,
        async ({ page }) => {
          const [title, cause, change, why] = {
            neutral: [OFF_TITLE, NEUTRAL, SERVICE_CHANGE, UNAVAILABLE],
            service: [SERVICE_TITLE, SERVICE, SERVICE_CHANGE, UNAVAILABLE],
            upgrade: [
              REASON_TITLE,
              UPGRADE,
              UPGRADE_CHANGE,
              "Can't create sandboxes: an upgrade is in progress.",
            ],
          }[outcome];
          await bodyPair(page, title, cause, role, change);
          const { entry } = await assertBlocked(page, why);
          const details = outcome === "service" && role === "admin";
          // Only the non-allowlisted regional message gets a redacted row.
          // The competing canonical values are both allowlisted (SPEC.md:936).
          const expected = details
            ? diagnosticBytes(variant === "stock-substantive")
            : requestBytes(role, cause, change);
          await expectNoAction(page, "open-setup-guide", GUIDE);
          if (outcome !== "service") {
            await expectNoAction(page, "open-updates", UPDATES);
            await gone(anyServiceStatus(page));
          }
          await preview(page, expected, role, details);
          await copyAndCheck(page, role, expected, { diagnostic: details });
          assert.deepEqual(await writes(page), [expected]);
          const box = await rect(entry);
          await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
          assert.equal(await page.getByRole("dialog").count(), 0);
          await countsEqual(page);
        },
        {
          wire: JSON.stringify({ status, ...raw }),
          cause: outcome === "upgrade" ? "REASON" : outcome.toUpperCase(),
        },
        `${status}-${variant}`,
      );
    }
  }

  for (const role of ROLES) {
    for (const variant of [
      "accept-stale",
      "reject-stale",
      "replace-fallback",
    ]) {
      add(
        "R3-GAP-S4-COPY-PAYLOAD-REPLACEMENT",
        role === "admin" ? "s1b" : "s1bm",
        role,
        COPY_VIEWS,
        async ({ page, take }) => {
          const old = requestBytes(role, UPGRADE, UPGRADE_CHANGE);
          const next = requestBytes(role, MAINTENANCE, MAINTENANCE_CHANGE);
          await preview(page, old, role, false, true);
          const copy = control(page, namedCopy(role));
          await clipboardMode(
            page,
            variant === "replace-fallback" ? "reject" : "hold",
          );
          await tabTo(page, copy);
          await page.keyboard.press("Enter");
          assert.deepEqual(await writes(page), [old]);
          if (variant === "replace-fallback")
            await assertFallbackField(page, old);
          await driveManual(page, take, { next: true, keyboard: true });
          await release(page);
          await bodyPair(
            page,
            REASON_TITLE,
            MAINTENANCE,
            role,
            MAINTENANCE_CHANGE,
          );
          await assertNoCopyFeedback(page);
          await preview(page, next, role, false, true);
          const active = await page.evaluateHandle(
            () => document.activeElement,
          );
          if (variant !== "replace-fallback")
            await settleWrite(
              page,
              0,
              variant.startsWith("accept") ? "accept" : "reject",
            );
          await afterPaint(page);
          await assertNoCopyFeedback(page);
          assert.ok(
            await active.evaluate((node) => node === document.activeElement),
          );
          await clipboardMode(page, "accept");
          await copyAndCheck(page, role, next, { keyboard: true });
          assert.deepEqual(await writes(page), [old, next]);
          await countsEqual(page, { list: 2 });
        },
        { next: "maintenance" },
        variant,
      );
    }
  }

  add(
    "L027",
    "s2a",
    "admin",
    LIGHT_VIEWS,
    async ({ page, take }) => {
      const expected = requestBytes("admin", HOST, HOST_CHANGE);
      await driveManual(page, take, { next: true, settings: true });
      await release(page); // list settles, required Settings leg is still open
      await waitCount(page, ["settings", 1]);
      await shown(checkBusy(page));
      await shown(text(page, HOST));
      await copyAndCheck(page, "admin", expected);
      assert.deepEqual(await writes(page), [expected]);
      await shown(checkBusy(page));
      await countsEqual(page, { list: 2, settings: 1 });
      assert.equal(
        await page.evaluate(
          () =>
            window.__sbxRecoveryModels.filter(
              ({ model }) => model.cause === "SIZE_NONE",
            ).length,
        ),
        0,
      );
      await release(page, "settings");
      await gone(control(page, BUSY_LABEL));
      await page.waitForFunction(
        () => window.__sbxRecoveryModels.at(-1)?.model.cause === "SIZE_NONE",
        null,
        { timeout: 1800 },
      );
      const c4 = await page.evaluate(() =>
        window.__sbxRecoveryModels.filter(
          ({ model }) => model.cause === "SIZE_NONE",
        ),
      );
      assert.equal(c4.length, 1);
      assert.equal(c4[0].checking, false);
      assert.equal(c4[0].model.destination, "sizes");
      assert.equal(c4[0].model.check.outcome, "changed");
      assert.match(c4[0].model.check.lines[0], /27 Nov 2026, 14:32:15 UTC/);
      await shown(
        page
          .getByLabel("Sandbox creation check", { exact: true })
          .getByText(`Availability changed — checked ${STAMP}`, {
            exact: true,
          }),
      );
      // The model and the owning result are checked here; the rendered
      // destination, preview and new clipboard are gated in 2D.
      await countsEqual(page, { list: 2, settings: 1 });
      await take("result");
    },
    { next: "c4" },
    "C1-to-C4-join",
  );

  for (const [scene, role] of [
    ["s1b", "admin"],
    ["s1bm", "member"],
  ]) {
    add("L002", scene, role, PHONE_VIEWS, async ({ page }) => {
      const lines = await heading(page, REASON_TITLE).evaluate((node) => {
        const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
        const byY = {};
        for (let child = walker.nextNode(); child; child = walker.nextNode()) {
          for (const entry of child.data.matchAll(/\S+/g)) {
            const range = new Range();
            range.setStart(child, entry.index);
            range.setEnd(child, entry.index + entry[0].length);
            const y = Math.round(range.getBoundingClientRect().y);
            (byY[y] ??= []).push(entry[0]);
          }
        }
        return Object.values(byY);
      });
      assert.ok(
        lines.length === 1 || lines.at(-1).length > 1,
        `Orphan heading word: ${JSON.stringify(lines)}`,
      );
    });
  }
  add("L003", "s1b", "admin", [[1440, "light"]], async ({ page, take }) => {
    await shown(checkIdle(page));
    assert.equal((await iconProbe(checkIdle(page), CHECK_LABEL)).animated, 0);
    await driveManual(page, take);
    const busy = await iconProbe(checkBusy(page), BUSY_LABEL, 0);
    assert.ok(busy.ring && busy.animated > 0);
    await release(page);
    await shown(checkIdle(page));
    assert.equal((await iconProbe(checkIdle(page), CHECK_LABEL)).ring, false);
  });
  add("L005", "s1b", "admin", [[1440, "light"]], async ({ page }) => {
    const expected = requestBytes("admin", UPGRADE, UPGRADE_CHANGE);
    await preview(page, expected, "admin");
    await copyAndCheck(page, "admin", expected);
  });
  add("L006", "s1b", "admin", [[390, "light"]], async ({ page }) => {
    await assertActionOrder(page, [namedCopy("admin"), CHECK_LABEL]);
    await assertPhoneActions(page, [namedCopy("admin"), CHECK_LABEL]);
  });
  for (const [scene, title, icon] of [
    ["s1h", OFF_TITLE, "solar:box-linear"],
    ["s1b", REASON_TITLE, "solar:info-circle-linear"],
  ]) {
    add("L007", scene, "admin", [[1440, "dark"]], async ({ page }) => {
      await shown(heading(page, title));
      const glyphs = JSON.parse(
        readFileSync(
          path.join(frontend, "src/components/iconify/offline-icons.json"),
          "utf8",
        ),
      );
      const glyph = recoveryPanel(page)
        .locator("svg.component-iconify")
        .first();
      const paths = (html) =>
        [...html.matchAll(/\bd="([^"]+)"/g)].map(([, shape]) => shape);
      assert.ok(paths(glyphs[icon].body).length > 0);
      assert.deepEqual(
        paths(await glyph.innerHTML()),
        paths(glyphs[icon].body),
      );
    });
  }
  for (const [scene, role, title] of [
    ["s1h", "admin", OFF_TITLE],
    ["s1b", "admin", REASON_TITLE],
    ["s3m", "member", OFF_TITLE],
    ["s1bm", "member", REASON_TITLE],
  ]) {
    add("L008", scene, role, [[1440, "light"]], ({ page }) =>
      shown(heading(page, title)),
    );
  }
  add("L009", "s1bm", "member", [[390, "light"]], ({ page }) =>
    shown(text(page, actorLine("member", UPGRADE_CHANGE))),
  );
  for (const [scene, role, title] of [
    ["s1h", "admin", OFF_TITLE],
    ["s1b", "admin", REASON_TITLE],
    ["s1bm", "member", REASON_TITLE],
  ]) {
    add("L010", scene, role, [[390, "light"]], async ({ page }) => {
      await shown(heading(page, title));
      assert.doesNotMatch(
        await heading(page, title).innerText(),
        /\bset\s+up\b/i,
      );
    });
  }
  add("L011", "s1h", "admin", [[1440, "light"]], async ({ page }) => {
    await shown(text(page, HOST));
    await shown(control(page, namedCopy("admin")));
    await gone(text(page, `For: ${DEPLOYMENT}`));
  });
  add("L012", "s1bm", "member", [[390, "light"]], async ({ page }) => {
    await bodyPair(page, REASON_TITLE, UPGRADE, "member", UPGRADE_CHANGE);
    assert.ok(
      (await rect(heading(page, REASON_TITLE))).y <
        (await rect(text(page, UPGRADE))).y,
    );
    assert.ok(
      (await rect(text(page, UPGRADE))).y <=
        (await rect(text(page, actorLine("member", UPGRADE_CHANGE)))).y,
    );
  });
  add("L014", "s1bm", "member", [[390, "light"]], ({ page }) =>
    copyAndCheck(
      page,
      "member",
      requestBytes("member", UPGRADE, UPGRADE_CHANGE),
    ),
  );
  for (const [scene, headline, next] of [
    ["s1b", "Still unavailable", "Try again after the upgrade finishes."],
    ["s2a", "Still off", HOST_NEXT],
    [
      "s9a",
      "Still unavailable",
      "Share the details with your deployment admin.",
    ],
  ]) {
    add("L015", scene, "admin", [[1440, "light"]], async ({ page, take }) => {
      await driveManual(page, take);
      await release(page);
      await expectResult(page, [`${headline} — checked ${STAMP}`, next]);
      await take("result");
    });
    if (scene !== "s1b")
      add("L024", scene, "admin", [[1440, "light"]], async ({ page, take }) => {
        await driveManual(page, take);
        await release(page);
        await expectResult(page, [`${headline} — checked ${STAMP}`, next]);
        await assertTimestamp(slot(page));
      });
  }
  add("L013", "s1b", "admin", [[1440, "dark"]], async ({ page, take }) => {
    await driveManual(page, take);
    await release(page);
    await expectResult(page, [
      `Still unavailable — checked ${STAMP}`,
      "Try again after the upgrade finishes.",
    ]);
    await take("result");
  });
  for (const scene of ["s1h", "s2a"]) {
    add("L017", scene, "admin", [[390, "light"]], async ({ page, take }) => {
      const order = [namedCopy("admin"), GUIDE, CHECK_LABEL];
      await assertActionOrder(page, order);
      await gone(text(page, `For: ${DEPLOYMENT}`));
      await driveManual(page, take);
      await release(page);
      await expectResult(page, [`Still off — checked ${STAMP}`, HOST_NEXT]);
      await assertActionOrder(page, order);
      await gone(text(page, `For: ${DEPLOYMENT}`));
    });
  }
  add("L016", "s1b", "admin", [[1440, "light"]], async ({ page, take }) => {
    await driveManual(page, take);
    await release(page);
    await expectResult(page, [
      `Still unavailable — checked ${STAMP}`,
      "Try again after the upgrade finishes.",
    ]);
    await assertTimestamp(slot(page));
  });
  add(
    "L018",
    "s2a",
    "admin",
    [[1440, "dark"]],
    async ({ page, context, take }) => {
      await launchGuide(page, context);
      await driveManual(page, take);
      await release(page);
      await assertResultGeometry(page, [
        `Still off — checked ${STAMP}`,
        HOST_NEXT,
      ]);
    },
  );
  add("L019", "s2a", "admin", [[1440, "light"]], async ({ page }) => {
    const guideButton = action(page, "open-setup-guide", GUIDE);
    await shown(guideButton);
    const guide = await iconProbe(guideButton, GUIDE);
    const check = await iconProbe(checkIdle(page), CHECK_LABEL);
    near(guide.svg.x - guide.label.right, 6);
    near(check.label.x - check.svg.right, 6);
  });
  for (const [id, views] of [
    ["L020", [[390, "dark"]]],
    ["L021", [[1440, "dark"]]],
    ["L022", LIGHT_VIEWS],
  ]) {
    add(id, "s2a", "admin", views, async ({ page, take }) => {
      await spinnerStates(page, take);
      await release(page);
    });
  }
  add("L023", "s2a", "admin", [[1440, "dark"]], async ({ page }) => {
    await shown(checkIdle(page));
    const check = await iconProbe(checkIdle(page), CHECK_LABEL);
    assert.equal(check.svgColor, check.color);
  });
  add(
    "L025",
    "s2a",
    "admin",
    [[1440, "light"]],
    async ({ page, context, take }) => {
      await launchGuide(page, context);
      await take("after-popup");
    },
  );
  for (const [scene, role] of [
    ["s2a", "admin"],
    ["s3m", "member"],
  ]) {
    add("L028", scene, role, [[390, "light"]], async ({ page, take }) => {
      const label = namedCopy(role);
      const choices = role === "admin" ? [GUIDE] : [];
      await shown(control(page, label));
      const rest = (await rect(control(page, label))).width;
      await assertPhoneActions(page, [label, ...choices, CHECK_LABEL]);
      await driveManual(page, take);
      await assertPhoneActions(page, [label, ...choices, BUSY_LABEL]);
      await copyAndCheck(page, role, requestBytes(role, HOST, HOST_CHANGE));
      await assertPhoneActions(page, ["Copied", ...choices, BUSY_LABEL], {
        reserveCopyWidth: rest,
      });
      await take("copied");
      await release(page);
      await expectResult(page, [`Still off — checked ${STAMP}`, HOST_NEXT]);
      await take("result");
    });
  }
  add("L029", "s2a", "admin", [[390, "light"]], async ({ page, take }) => {
    await driveManual(page, take);
    await release(page);
    await expectResult(page, [`Still off — checked ${STAMP}`, HOST_NEXT]);
    await assertTimestamp(slot(page));
  });
  add("L030", "s2a", "admin", [[1440, "dark"]], async ({ page, context }) => {
    await launchGuide(page, context);
    const font = (item) =>
      item.evaluate((node) => {
        const style = getComputedStyle(node);
        return [style.fontSize, style.lineHeight];
      });
    const cue = text(
      recoveryPanel(page).getByTestId("recovery-timing"),
      GUIDE_CUE,
    );
    assert.ok((await rect(cue)).y < (await rect(actions(page))).y);
    assert.deepEqual(await font(cue), await font(text(page, HOST)));
  });
  add("L031", "s2a", "admin", [[390, "dark"]], async ({ page, take }) => {
    await driveManual(page, take);
    await release(page);
    await expectResult(page, [`Still off — checked ${STAMP}`, HOST_NEXT]);
  });
  add("L032", "s3m", "member", [[1440, "light"]], async ({ page }) => {
    await shown(text(page, actorLine("member", HOST_CHANGE)));
    await assertActionOrder(page, [namedCopy("member"), CHECK_LABEL]);
  });
  add("L033", "s3m", "member", [[1440, "light"]], async ({ page }) => {
    await bodyPair(page, OFF_TITLE, HOST, "member", HOST_CHANGE);
    assert.ok(
      (await rect(heading(page, OFF_TITLE))).y <
        (await rect(text(page, HOST))).y,
    );
  });
  add("L034", "s3m", "member", [[1440, "dark"]], async ({ page }) => {
    await bodyPair(page, OFF_TITLE, HOST, "member", HOST_CHANGE);
    await shown(text(page, MEMBER_HELP));
    await assertMemberCell(page);
    await gone(text(page, `For: ${MEMBER}`));
  });
  add("L035", "s3m", "member", [[1440, "light"]], async ({ page }) => {
    await shown(text(page, HOST));
    await gone(text(page, `For: ${MEMBER}`));
    const expected = requestBytes("member", HOST, HOST_CHANGE);
    await preview(page, expected, "member");
    await copyAndCheck(page, "member", expected);
  });
  add("L036", "s3m", "member", [[390, "dark"]], async ({ page }) => {
    await assertActionOrder(page, [namedCopy("member"), CHECK_LABEL]);
    await expectNoAction(page, "open-setup-guide", GUIDE);
    await expectNoAction(page, "learn-more", "Learn more");
  });
  add("S3-HANDOFF-WRAP", "s3m", "member", PHONE_VIEWS, async ({ page }) => {
    const workspace =
      "NorthAmericaWorkspaceRevenueObservabilityPlatformEngineeringTeam";
    await page.evaluate((currentWorkspaceDisplayName) => {
      window.__sbxSetWorkspace({ currentWorkspaceDisplayName });
    }, workspace);
    const handoff = text(
      recoveryPanel(page),
      actorLine("member", HOST_CHANGE).replace(WORKSPACE, workspace),
    );
    await shown(handoff);
    const { left, right, width } = await handoff.evaluate(async (node) => {
      await document.fonts.ready;
      // Measure the rendered text, not just the element it can overflow.
      const range = document.createRange();
      range.selectNodeContents(node);
      const bounds = range.getBoundingClientRect();
      return { left: bounds.left, right: bounds.right, width: innerWidth };
    });
    assert.ok(
      left >= 16 && right <= width - 16,
      `Handoff text x=${left}..${right} must fit within the 16 px gutters`,
    );
  });
  add(
    "L144",
    "s2a",
    "admin",
    [[1440, "dark"]],
    async ({ page, take }) => {
      await driveManual(page, take, { next: true });
      await release(page);
      await expectRecovery(page, "SERVICE");
      await shown(heading(page, SERVICE_TITLE));
      await gone(text(page, HOST));
      const status = visibleStatus(page);
      await shown(status);
      assert.equal(await anyServiceStatus(page).count(), 1);
      assert.ok((await rect(status)).y < (await rect(actions(page))).y);
      assert.equal(await slot(page).getAttribute("data-outcome"), "changed");
      await shown(
        slot(page).getByText(`Availability changed — checked ${STAMP}`, {
          exact: true,
        }),
      );
      await preview(page, diagnosticBytes(), "admin", true);
      await copyAndCheck(page, "admin", diagnosticBytes(), {
        diagnostic: true,
      });
      await countsEqual(page, { list: 2 });
    },
    { next: "service" },
  );

  // One Chromium page retains the loaded app modules. Each matrix cell gets a
  // fresh root/provider/query cache/route, and starts with the clipboard sentinel.
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    permissions: ["clipboard-read", "clipboard-write"],
  });
  try {
    const { page, errors } = await open(
      context,
      `${sceneQuery("s2a", "light")}&gate=2A`,
    );
    await page
      .getByRole("main")
      .getByTestId("omega-tab-sandboxes")
      // The first render loads the real DashboardLayout's lazy modules.
      .waitFor({ timeout: 90_000 })
      .catch(async (error) => {
        const body = await page.locator("body").innerText();
        throw new Error(`${error.message}\n${errors.join("\n")}\n${body}`);
      });
    page.setDefaultTimeout(1500);
    const rosterRequests = [];
    context.on("request", (request) => {
      const pathname = new URL(request.url()).pathname;
      if (
        request.method() === "GET" &&
        ["fetch", "xhr"].includes(request.resourceType()) &&
        /\/(members|membership)(\/|$)/i.test(pathname)
      )
        rosterRequests.push(pathname);
    });
    for (const scenario of tests) {
      const { id, scene, role, width, mode, opts, run } = scenario;
      try {
        const query = new URLSearchParams(sceneQuery(scene, mode, role));
        query.set("gate", "2A");
        Object.entries(opts).forEach(([key, value]) => {
          if (value) query.set(key, value);
        });
        await page.waitForFunction(
          () => typeof window.__sbxMount2A === "function",
          null,
          { timeout: 30_000 },
        );
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await page.clock.setFixedTime(
          new Date(FIXED_TIME - (opts.initialEarlier ? 3000 : 0)),
        );
        rosterRequests.length = 0;
        await page.evaluate(
          ({ search, fault, staleCache }) =>
            window.__sbxMount2A(search, fault, staleCache),
          {
            search: query.toString(),
            fault: opts.fault,
            staleCache: opts.staleCache,
          },
        );
        if (!opts.holdInitial) {
          await page
            .getByRole("main")
            .getByTestId("omega-tab-sandboxes")
            .waitFor({ timeout: 4000 });
        }
        await setupClipboard(page);
        if (!opts.holdInitial && !opts.fault) {
          await expectRecovery(page, opts.cause ?? SCENE_CAUSE[scene]);
          await expectNoPublishedResult(page);
        }
        const take = async (state) => {
          if (!shotsDir) return;
          const name = `${scene}-${state}-${mode}-${width}-${role}.png`;
          if (doneShots.has(name)) return;
          await page.screenshot({ path: path.join(shotsDir, name) });
          doneShots.add(name);
        };
        await run({ ...scenario, page, context, take, rosterRequests });
        check(id, true, { counts: await countReads(page) });
      } catch (error) {
        check(id, false, { error: error.message });
      } finally {
        for (const popup of context.pages())
          if (popup !== page) await popup.close();
        await page.bringToFront();
      }
    }
  } finally {
    await context.close();
  }
}

async function assertMemberCell(page) {
  const help = text(
    recoveryPanel(page).getByTestId("recovery-member-help"),
    MEMBER_HELP,
  );
  const containsOnlyCopy = await help.evaluate((node, copyLabel) => {
    for (let el = node.parentElement; el; el = el.parentElement) {
      const labels = Array.from(el.querySelectorAll("button, a")).map(
        (control) => control.innerText,
      );
      if (labels.includes(copyLabel)) return labels.length === 1;
    }
    return false;
  }, namedCopy("member"));
  assert.ok(containsOnlyCopy, "Member help isn't in the Copy action cell");
}

main().catch((error) => {
  process.stderr.write(`${error.stack ?? error}\n`);
  process.exit(1);
});
