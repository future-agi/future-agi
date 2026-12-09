import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { performance } from "node:perf_hooks";
import { setTimeout as delay } from "node:timers/promises";
import { createServer } from "/w/frontend/node_modules/vite/dist/node/index.js";
import viteConfig from "/w/frontend/vite.config.js";
import { chromium } from "/pw/node_modules/playwright/index.mjs";

const app = "http://127.0.0.1:3031";
const api = "http://localhost:8100";
const endpoint = "/agentcc/webhooks/";
const pagePath = "/dashboard/gateway/webhooks";
const name = "s2-late-alerts";
const target = "https://hooks.example.com/gateway/s2-late-alerts";
const stamp = "2025-10-20T03:12:00Z";
const viewports = [
  { width: 1440, height: 900 },
  { width: 390, height: 844 },
];
const uid = "00000000-0000-4000-8000-000000000001";
const org = {
  id: "00000000-0000-4000-8000-000000000002",
  name: "mock-org",
  display_name: "Mock Organization",
};
const workspace = {
  id: "00000000-0000-4000-8000-000000000003",
  name: "mock-workspace",
  display_name: "Mock Workspace",
  role: "workspace_admin",
};
const viewer = {
  id: uid,
  email: "mock-user@example.invalid",
  name: "Mock User",
  created_at: stamp,
  status: "active",
  role: "owner",
  organization_role: "owner",
  organization: org,
  default_workspace_id: workspace.id,
  default_workspace_name: workspace.name,
  default_workspace_display_name: workspace.display_name,
  default_workspace_role: workspace.role,
  org_level: 100,
  ws_level: 100,
  effective_level: 100,
  ws_enabled: false,
  remember_me: true,
  onboarding_completed: true,
  get_started_completed: true,
  requires_org_setup: false,
  restrict_simulate_to_environments: false,
};
const fakeJWT = [
  Buffer.from(JSON.stringify({ alg: "none", typ: "JWT" })).toString(
    "base64url",
  ),
  Buffer.from(
    JSON.stringify({ user_id: uid, exp: Math.floor(Date.now() / 1000) + 3600 }),
  ).toString("base64url"),
  "fixture",
].join(".");
const envelope = (result) => ({ status: true, result });

function defer() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const staticTypes = new Set([
  "document",
  "stylesheet",
  "script",
  "font",
  "image",
  "media",
  "manifest",
]);
const cors = (request) => ({
  "access-control-allow-origin": app,
  "access-control-allow-credentials": "true",
  "access-control-allow-headers":
    request.headers()["access-control-request-headers"] ??
    "authorization, content-type",
  "access-control-allow-methods": "GET, POST, OPTIONS",
});

async function mock(page, record, elapsed) {
  const postGate = defer();
  const readGate = defer();
  const posts = [];
  const reads = [];
  let row = null;
  let firstOpenRead;
  const sideCalls = new Map([
    ["/accounts/user-info/", viewer],
    [
      "/accounts/workspace/list/",
      {
        ...envelope([workspace]),
        count: 1,
        results: [workspace],
        next: null,
        previous: null,
      },
    ],
    ["/api/deployment-info/", envelope({ mode: "oss" })],
    ["/api/capabilities/", { features: {} }],
    [
      "/agentcc/gateways/",
      envelope([
        {
          id: "00000000-0000-4000-8000-000000000004",
          name: "Mock Gateway",
          base_url: "https://gateway.example.invalid",
        },
      ]),
    ],
    ["/agentcc/gateways/default/mcp-status/", envelope({ enabled: false })],
    ["/agentcc/managed-models/", envelope({ available: false })],
    ["/agentcc/webhook-events/", envelope([])],
  ]);
  await page.route("**/*", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const method = req.method();
    if (url.origin === app && url.pathname === "/config.js") {
      return route.fulfill({
        contentType: "application/javascript",
        body: `window.__FUTURE_AGI_CONFIG__ = { VITE_HOST_API: ${JSON.stringify(api)} };`,
      });
    }
    if (url.origin === app && staticTypes.has(req.resourceType()))
      return route.continue();

    const entry = { method, url: url.href, t: elapsed(), status: null };
    record.requests.push(entry);
    async function reply(status, json) {
      await route.fulfill({
        status,
        headers: cors(req),
        ...(json === undefined ? {} : { json }),
      });
      entry.status = status;
      entry.replied_t = elapsed();
    }
    if (url.origin === app && url.pathname === "/omega/api/healthz") {
      return reply(200, { live: false });
    }
    if (url.origin !== api) {
      entry.blocked = true;
      return route.abort("blockedbyclient");
    }
    if (method === "OPTIONS") return reply(204);
    if (url.pathname === endpoint && method === "GET") {
      const snapshot = row ? [row] : [];
      entry.names = snapshot.map((item) => item.name);
      entry.while_first_post_held = Boolean(posts.length && !row);
      reads.push(entry);
      if (entry.while_first_post_held && !firstOpenRead) {
        // Model a slow readback so the checking state can be captured; this
        // snapshot never gains the row, even if the POST lands concurrently.
        firstOpenRead = entry;
        await readGate.promise;
      } else if (entry.while_first_post_held) {
        await delay(250);
      }
      return reply(200, envelope(snapshot));
    }
    if (url.pathname === endpoint && method === "POST") {
      posts.push(entry);
      if (posts.length > 1)
        return reply(409, { detail: "Unexpected second Create" });
      const body = req.postDataJSON();
      entry.fixture = { name: body.name, url: body.url, events: body.events };
      await postGate.promise;
      row = {
        id: "00000000-0000-4000-8000-000000000005",
        name: body.name,
        url: body.url,
        events: body.events,
        is_active: body.is_active,
        description: body.description,
        created_at: stamp,
        updated_at: stamp,
        has_secret: false,
      };
      return reply(201, envelope(row));
    }
    if (method === "GET" && sideCalls.has(url.pathname))
      return reply(200, sideCalls.get(url.pathname));
    if (method === "POST" && url.pathname === "/accounts/handoff/ws-ticket/") {
      return reply(405, {
        detail: "Live notifications are not part of this fixture",
      });
    }
    entry.unexpected = true;
    return reply(501, { detail: "Unmocked backend endpoint" });
  });
  return {
    posts,
    reads,
    releasePost: postGate.resolve,
    releaseRead: readGate.resolve,
  };
}

// Watch actual rendered transitions, not just screenshots. The observer records
// distinct toast elements (rather than repeatedly counting one visible toast).
async function watch(page) {
  await page.evaluate(() => {
    const state = {
      dialog_openings: [],
      dialog_closures: [],
      labels: [],
      created_toasts: [],
    };
    window.__noReplyEvidence = state;
    let lastDialog = false;
    let lastLabel = "";
    const toasts = new WeakSet();
    const visible = (node) =>
      !!node &&
      node.getClientRects().length > 0 &&
      getComputedStyle(node).visibility === "visible";
    const collect = () => {
      const t = performance.now();
      const dialog = [...document.querySelectorAll('[role="dialog"]')].find(
        (node) =>
          visible(node) &&
          node.querySelector("h2")?.textContent?.trim() === "Create webhook",
      );
      if (Boolean(dialog) !== lastDialog) {
        (dialog ? state.dialog_openings : state.dialog_closures).push(t);
        lastDialog = Boolean(dialog);
      }
      const label =
        dialog &&
        [...dialog.querySelectorAll("button")]
          .find(
            (button) =>
              visible(button) &&
              /^(Create|Saving…|Checking…|Check again|Try again)$/.test(
                button.textContent.trim(),
              ),
          )
          ?.textContent.trim();
      if (label && label !== lastLabel) state.labels.push({ label, t });
      lastLabel = label;
      for (const toast of document.querySelectorAll(".notistack-MuiContent")) {
        const message =
          toast.querySelector("#notistack-snackbar")?.textContent?.trim() ??
          toast.textContent.trim();
        if (
          !toasts.has(toast) &&
          visible(toast) &&
          /^Webhook(?: \S+)? created$/.test(message)
        ) {
          toasts.add(toast);
          state.created_toasts.push({ message, t });
        }
      }
    };
    new MutationObserver(collect).observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      characterData: true,
    });
    collect();
  });
}

const dialog = (page) => page.getByRole("dialog", { name: "Create webhook" });
const button = (page, label) =>
  dialog(page).getByRole("button", { name: label, exact: true });
const exists = (locator, timeout) =>
  locator.waitFor({ state: "visible", timeout }).then(
    () => true,
    () => false,
  );

async function runSize(browser, viewport) {
  const { width, height } = viewport;
  const viewportLabel = `${width}x${height}`;
  const start = performance.now();
  const elapsed = () => Math.round(performance.now() - start);
  const record = {
    viewport: viewportLabel,
    requests: [],
    screenshots: [],
    failed_checks: [],
    page_errors: [],
    saw_checking: false,
    saw_check_again: false,
    saw_try_again_while_open: false,
    created_toast_count: 0,
    closed_once_as_created: false,
    final_state: "not reached",
  };
  const context = await browser.newContext({
    viewport,
    isMobile: width < 600,
    hasTouch: width < 600,
    deviceScaleFactor: 1,
    colorScheme: "light",
    timezoneId: "UTC",
    serviceWorkers: "block",
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on("pageerror", (error) =>
    record.page_errors.push(error.message.split("\n")[0]),
  );
  const route = await mock(page, record, elapsed);
  const check = (condition, error) => {
    if (!condition) record.failed_checks.push(error);
  };
  const press = (locator) => (width < 600 ? locator.tap() : locator.click());
  async function shot(phase) {
    const filename = `s2-noreply-${phase}-${width}.png`;
    await page.screenshot({ path: `/out/${filename}`, animations: "disabled" });
    record.screenshots.push(filename);
  }

  try {
    await context.addInitScript(
      ({ token, appOrigin }) => {
        if (location.origin !== appOrigin) return;
        localStorage.setItem("accessToken", token);
        localStorage.setItem("refreshToken", token);
        localStorage.setItem("rememberMe", "true");
        localStorage.setItem("initial-render", "done");
      },
      { token: fakeJWT, appOrigin: app },
    );
    const response = await page.goto(`${app}${pagePath}`, {
      waitUntil: "domcontentloaded",
      timeout: 90000,
    });
    assert.equal(response?.status(), 200, "Vite route did not return 200");
    await page
      .getByText("No webhooks yet", { exact: true })
      .waitFor({ state: "visible", timeout: 90000 });
    await watch(page);
    await press(
      page.getByRole("button", { name: "Create webhook", exact: true }),
    );
    await dialog(page)
      .getByRole("textbox", { name: /^Name\b/ })
      .fill(name);
    await dialog(page)
      .getByRole("textbox", { name: /^URL\b/ })
      .fill(target);
    await press(
      dialog(page).getByRole("checkbox", { name: /^Request completed\b/ }),
    );
    await shot("filled");
    await press(button(page, "Create"));
    await button(page, "Saving…").waitFor({ state: "visible" });
    console.log(`${viewportLabel}: Create submitted; using real time`);

    record.saw_checking = await exists(button(page, "Checking…"), 36000);
    try {
      if (record.saw_checking) {
        check(
          await button(page, "Checking…").isDisabled(),
          "Checking… action is not disabled",
        );
        await shot("checking");
      } else if (await button(page, "Try again").isVisible())
        await shot("unexpected-retry");
    } finally {
      route.releaseRead();
    }

    record.saw_check_again = await exists(button(page, "Check again"), 3500);
    if (record.saw_check_again) {
      const waiting = dialog(page).getByText(
        /The server did not reply, and the webhook is not in the list yet\./,
      );
      check(
        await waiting.isVisible(),
        "Waiting copy not visible with Check again",
      );
      await shot("waiting");
      const clickedAt = elapsed();
      const readsBefore = route.reads.length;
      const postsBefore = route.posts.length;
      await press(button(page, "Check again"));
      // Wait for the browser to receive its GET (not just the route to receive it).
      await page.waitForFunction(
        () =>
          window.__noReplyEvidence.labels.filter(
            ({ label }) => label === "Check again",
          ).length >= 2,
        undefined,
        { timeout: 5000 },
      );
      check(
        route.reads
          .slice(readsBefore)
          .some(
            (item) =>
              item.t >= clickedAt &&
              item.while_first_post_held &&
              item.status === 200,
          ),
        "Check again did not produce an empty list GET while the POST was held",
      );
      check(
        route.posts.length === postsBefore,
        "Check again sent another POST",
      );
      record.check_again_clicked_t = clickedAt;
    }
    check(record.saw_checking, "Checking… was never visible");
    check(record.saw_check_again, "Check again was never visible");
    check(
      route.posts[0]?.status === null,
      "Original POST was already answered before landing",
    );
    record.dialog_open_before_landing = await dialog(page).isVisible();
    check(
      record.dialog_open_before_landing,
      "Dialog closed before the original POST landed",
    );
    check(
      route.reads.some(
        (item) => item.while_first_post_held && item.names.length === 0,
      ),
      "No empty list read was observed while POST was pending",
    );
    check(
      route.reads
        .filter((item) => item.while_first_post_held)
        .every((item) => item.names.length === 0),
      "A pre-landing GET included the created row",
    );
    record.post_release_t = elapsed();
    route.releasePost();
    const row = page.getByText(name, { exact: true });
    const [rowVisible, dialogClosed] = await Promise.all([
      exists(row, 10000),
      dialog(page)
        .waitFor({ state: "hidden", timeout: 10000 })
        .then(
          () => true,
          () => false,
        ),
    ]);
    await shot("landed");
    // Notistack can queue multiple messages. Observe beyond the first toast's
    // normal lifetime to catch a deferred duplicate or modal re-open.
    await delay(4800);
    const finalRowVisible = await row.isVisible();
    const finalDialogOpen = await dialog(page).isVisible();
    record.final_row_visible = finalRowVisible;
    record.final_dialog_open = finalDialogOpen;
    record.final_state = `dialog ${finalDialogOpen ? "open" : "closed"}; ${name} ${finalRowVisible ? "visible in list" : "not visible in list"}`;
    check(
      rowVisible && finalRowVisible && (await row.count()) === 1,
      "Expected exactly one new webhook visible in the final list",
    );
    check(
      dialogClosed && !finalDialogOpen,
      "Dialog remained open or reopened after landing",
    );
    check(route.posts[0]?.status === 201, "Original Create did not reply 201");
    check(
      route.posts[0]?.replied_t - route.posts[0]?.t > 30000,
      "POST was held for 30 seconds or less",
    );
    check(
      route.posts[0]?.fixture?.name === name &&
        route.posts[0]?.fixture?.url === target &&
        route.posts[0]?.fixture?.events?.includes("request.completed"),
      "POST did not contain the filled form and selected event",
    );
    check(
      route.reads.some(
        (item) =>
          item.status === 200 &&
          item.names.includes(name) &&
          !item.while_first_post_held,
      ),
      "No post-landing GET returned the created row",
    );
  } catch (error) {
    record.failed_checks.push(error.message);
    record.path_at_error = new URL(page.url()).pathname;
    record.visible_copy_at_error = (
      await page
        .locator("body")
        .innerText({ timeout: 1000 })
        .catch(() => "")
    ).slice(0, 1200);
  } finally {
    const state = await page
      .evaluate(() => window.__noReplyEvidence ?? null)
      .catch(() => null);
    record.ui = state;
    check(
      !record.requests.some(({ unexpected }) => unexpected),
      "At least one backend call lacked a fixture",
    );
    record.post_count = route.posts.length;
    record.created_toast_count = state?.created_toasts.length ?? 0;
    record.saw_try_again_while_open = Boolean(
      state?.labels.some(({ label }) => label === "Try again"),
    );
    record.closed_once_as_created = Boolean(
      state?.dialog_openings.length === 1 &&
        state?.dialog_closures.length === 1 &&
        route.posts[0]?.status === 201 &&
        record.dialog_open_before_landing &&
        record.final_row_visible &&
        record.final_dialog_open === false,
    );
    check(
      record.post_count === 1,
      `Expected one Create POST, got ${record.post_count}`,
    );
    check(
      !record.saw_try_again_while_open,
      "Try again appeared while the first Create was open",
    );
    check(
      record.created_toast_count <= 1,
      `Expected at most one created toast, got ${record.created_toast_count}`,
    );
    check(
      record.closed_once_as_created,
      "Dialog did not close exactly once as created",
    );
    route.releaseRead();
    route.releasePost();
    await context.close();
  }
  record.status = record.failed_checks.length ? "FAIL" : "PASS";
  console.log(
    `${viewportLabel}: ${record.status}; ${record.post_count} POST, ${record.created_toast_count} created toast(s); ${record.final_state}`,
  );
  for (const error of record.failed_checks)
    console.log(`  ${error.split("\n")[0]}`);
  return record;
}

// Load the repo Vite config without Vite's config bundling or .env loading.
// Keep dependency optimization outside the read-only source mount.
const server = await createServer({
  ...viteConfig,
  configFile: false,
  envFile: false,
  cacheDir: "/tmp/ome34-s2-vite",
  plugins: viteConfig.plugins.filter(
    ({ name }) => name !== "vite-plugin-checker",
  ),
  server: {
    ...viteConfig.server,
    host: "127.0.0.1",
    port: 3031,
    strictPort: true,
    hmr: false,
    watch: null,
    fs: { allow: ["/w/frontend", "/tmp/ome34-s2-vite"] },
  },
});
let browser;
const results = [];
try {
  await server.listen();
  browser = await chromium.launch({ args: ["--disable-dev-shm-usage"] });
  for (const viewport of viewports)
    results.push(await runSize(browser, viewport));
} finally {
  await browser?.close();
  await server.close();
  await writeFile(
    "/out/s2-noreply-run.json",
    `${JSON.stringify(
      {
        revision: process.env.S2_REVISION,
        timing:
          "Request t/replied_t are monotonic milliseconds since viewport start; ui.t is browser navigation-relative.",
        backend:
          "All backend responses are synthetic Playwright routes. Only Vite static requests can go to the network, inside a network-none container.",
        results,
      },
      null,
      2,
    )}\n`,
  );
}
if (results.some(({ status }) => status !== "PASS")) process.exitCode = 1;
