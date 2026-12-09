import { mkdir, writeFile } from "node:fs/promises";
import {
  getBrowser,
  FAKE_JWT,
  PORTS,
} from "/srv/fleet/work/r14a/harness/grade14/harness/lib.mjs";
import webhookRoutes from "/srv/fleet/work/r14a/harness/grade14/harness/routes/40-webhooks.mjs";
import logRoutes from "/srv/fleet/work/r14a/harness/grade14/harness/routes/00-g6-logs.mjs";
import { logs as logSeed } from "/srv/fleet/work/r14a/harness/grade14/harness/routes/01-sessions.mjs";

const root = "/srv/fleet/work/r14a";
const build = process.argv[2];
if (!["before", "after", "tip"].includes(build)) {
  console.error(
    "Usage: node /srv/fleet/work/r14a/proof/toast.mjs <before|after|tip>",
  );
  process.exit(2);
}
process.env.PLAYWRIGHT_BROWSERS_PATH ??= "/opt/pw-browsers";
const origin = `http://127.0.0.1:${PORTS[build]}`;
const base = "/dashboard/gateway";
const viewports = [
  [1440, 900],
  [390, 844],
  [360, 780],
];
const hookName = "slack_requests";
const hookId = "00000000-0000-4000-8000-000000000402";
const log = logSeed[0];
// Exact synthetic receiver message from the Grade 14 expanded-warning evidence.
const receiverError =
  "Receiver answered HTTP 500: upstream timeout. Check the configured webhook receiver and confirm the endpoint is reachable before you send a test. Unexpected delays can occur when the receiving service is unavailable. Send another test after its operator confirms the service is ready.";
const toast =
  '.notistack-Snackbar, [class*="notistack-MuiContent"], .MuiSnackbar-root';
const text = (scope, value) =>
  scope.getByText(value, { exact: typeof value === "string" });
const button = (scope, name) =>
  scope.getByRole("button", { name, exact: typeof name === "string" });
// Intersect selectors because Playwright-core 1.48 predates filter({ visible: true }).
const visible = (page, locator) =>
  locator.and(page.locator(":visible")).first();
const normal = (value) => value?.trim().replace(/\s+/g, " ") ?? null;
const buttonName = /^(?:Show more|Read more|Expand)(?:\b|$)/i;

async function screenshot(page, scenario, width) {
  const path = `${root}/shots/i6-${scenario}-${build}-${width}.png`;
  await page.screenshot({ path, timeout: 12000 });
  return path;
}

async function click(locator, mobile, timeout = 10000) {
  if (mobile) await locator.tap({ timeout });
  else await locator.click({ timeout });
}

async function present(locator, timeout = 800) {
  return locator.waitFor({ state: "visible", timeout }).then(
    () => true,
    () => false,
  );
}

async function visibleText(locator) {
  if (await locator.isVisible()) return normal(await locator.innerText());
  return null;
}

function mock(page, area) {
  const writes = [];
  const deliveryRequests = [];
  const detailRequests = [];
  const wrap = (result) => ({ status: true, result });
  // Read the harness seed once; do not call its shared, stateful write handlers.
  const hooks =
    area === "webhooks"
      ? structuredClone(webhookRoutes[0].h({ mode: "populated" }).result)
      : [];
  const deliveries =
    area === "webhooks"
      ? structuredClone(
          webhookRoutes.at(-1).h({ q: {}, mode: "populated" }).result,
        )
      : [];
  const receiveTest = {
    success: false,
    status_code: 500,
    error: receiverError,
  };
  const respond = (route, json, status = 200) =>
    route.fulfill({
      status,
      json,
      headers: {
        "access-control-allow-origin": origin,
        "access-control-allow-credentials": "true",
      },
    });

  const ready = page.route("http://localhost:8100/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const { pathname } = url;
    const method = request.method();
    if (method === "OPTIONS") return route.continue();
    if (area === "webhooks") {
      if (method === "GET" && pathname === "/agentcc/webhooks/")
        return respond(route, wrap(hooks));
      if (method === "GET" && pathname === "/agentcc/webhook-events/") {
        const filter = url.searchParams.get("webhook_id");
        deliveryRequests.push({ webhookId: filter });
        return respond(
          route,
          wrap(
            deliveries.filter((event) => !filter || event.webhook === filter),
          ),
        );
      }
      if (
        method === "POST" &&
        /^\/agentcc\/webhooks\/[^/]+\/test\/$/.test(pathname)
      ) {
        const id = pathname.split("/")[3];
        const body = request.postData();
        // This POST has no documented body fields. Record absence/size, not arbitrary data.
        writes.push({
          method,
          operation: "send-test",
          webhookIdMatches: id === hookId,
          body:
            body === null
              ? null
              : /^\{\s*\}$/.test(body)
                ? {}
                : { bytes: Buffer.byteLength(body) },
        });
        return respond(route, wrap(receiveTest));
      }
    } else if (
      method === "GET" &&
      pathname.startsWith("/agentcc/request-logs/")
    ) {
      for (const handler of logRoutes) {
        const m = pathname.match(handler.re);
        if (!m) continue;
        if (m[1] === log.id) detailRequests.push({ logIdMatchesSeed: true });
        const payload = handler.h({
          m,
          q: Object.fromEntries(url.searchParams),
          mode: "g6logs",
        });
        return respond(route, payload);
      }
    }
    if (
      /^(PATCH|POST|PUT|DELETE)$/.test(method) &&
      pathname.startsWith("/agentcc/")
    ) {
      writes.push({ method, operation: "unexpected-gateway-write" });
      return respond(
        route,
        { status: false, result: "Unexpected write in proof." },
        400,
      );
    }
    return route.continue(); // read-only shared shell setup and other out-of-scope reads
  });
  return { ready, writes, deliveryRequests, detailRequests };
}

// Capture bounding rectangles and independent hit tests. For labels, use the
// range of rendered glyphs, not the width of the summary's grid column.
async function measure(
  page,
  locators,
  overlayLocator,
  inlineLocator,
  textKeys = [],
) {
  const handleIfVisible = async (locator) =>
    locator && (await locator.isVisible()) ? locator.elementHandle() : null;
  const handles = Object.fromEntries(
    await Promise.all(
      Object.entries(locators).map(async ([key, locator]) => [
        key,
        await handleIfVisible(locator),
      ]),
    ),
  );
  const [overlay, inline] = await Promise.all([
    handleIfVisible(overlayLocator),
    handleIfVisible(inlineLocator),
  ]);
  try {
    return await page.evaluate(
      ({ handles, overlay, inline, textKeys, toastSelector }) => {
        const round = (number) => Math.round(number * 10) / 10;
        const encode = (rect) => ({
          x: round(rect.x),
          y: round(rect.y),
          width: round(rect.width),
          height: round(rect.height),
        });
        const overlayRect = overlay?.getBoundingClientRect();
        const inlineRect = inline?.getBoundingClientRect();
        const intersection = (a, b) => {
          if (!b) return null;
          const x = Math.max(a.left, b.left),
            y = Math.max(a.top, b.top);
          const width = Math.min(a.right, b.right) - x,
            height = Math.min(a.bottom, b.bottom) - y;
          return width > 0 && height > 0 ? { x, y, width, height } : null;
        };
        const facts = {};
        for (const [key, element] of Object.entries(handles)) {
          if (!element) {
            facts[key] = { rendered: false };
            continue;
          }
          const range = document.createRange();
          range.selectNodeContents(element);
          const r = textKeys.includes(key)
            ? range.getBoundingClientRect()
            : element.getBoundingClientRect();
          const over = intersection(r, overlayRect);
          const beside = intersection(r, inlineRect);
          const fraction = over
            ? (over.width * over.height) / (r.width * r.height)
            : 0;
          const samples = [];
          for (const dy of [0.2, 0.5, 0.8])
            for (const dx of [0.2, 0.5, 0.8]) {
              const x = r.x + dx * r.width,
                y = r.y + dy * r.height;
              const top = document.elementFromPoint(x, y);
              const hit = !top
                ? "offscreen"
                : element.contains(top)
                  ? "target"
                  : overlay?.contains(top) || top.closest(toastSelector)
                    ? "toast"
                    : inline?.contains(top)
                      ? "inline-feedback"
                      : "other";
              samples.push({ x: round(x), y: round(y), hit });
            }
          facts[key] = {
            rendered: true,
            text: element.innerText.trim().replace(/\s+/g, " "),
            box: encode(r),
            toastIntersection: over ? encode(over) : null,
            toastCoveragePercent: round(fraction * 100),
            inlineFeedbackIntersection: beside ? encode(beside) : null,
            sampleHits: samples.map(({ hit }) => hit),
            center: samples[4],
          };
        }
        return {
          overlayBox: overlayRect ? encode(overlayRect) : null,
          inlineFeedbackBox: inlineRect ? encode(inlineRect) : null,
          targets: facts,
        };
      },
      { handles, overlay, inline, textKeys, toastSelector: toast },
    );
  } finally {
    await Promise.all(
      [...Object.values(handles), overlay, inline]
        .filter(Boolean)
        .map((handle) => handle.dispose()),
    );
  }
}

async function webhookScenario(page, network, { width, mobile, scenario }) {
  await page.goto(`${origin}${base}/webhooks`, {
    waitUntil: "domcontentloaded",
  });
  if (mobile) {
    await click(button(page, `Actions for ${hookName}`), mobile, 50000);
    await click(
      page.getByRole("menuitem", { name: "Send test", exact: true }),
      mobile,
    );
  } else {
    await click(button(page, `Send test to ${hookName}`), mobile, 50000);
  }
  const deliveries = button(page, "View deliveries");
  const status = visible(page, text(page, /^Not delivered$/i));
  const resultCard = visible(
    page,
    page.getByRole("status").filter({ has: deliveries }),
  );
  await status.waitFor();
  await deliveries.waitFor();
  const findToast = (needle) =>
    visible(page, page.locator(toast).filter({ hasText: needle }));
  const overlay = findToast(/(?:test not delivered|receiver answered)/i);
  let expanded = false;
  const expand = visible(page, button(page.locator(toast), buttonName));
  if (await present(expand)) {
    await click(expand, mobile);
    expanded = await present(
      visible(page, button(page.locator(toast), /Show less|Collapse/i)),
    );
  }
  // Let the short snackbar enter/resize transition settle before measuring.
  await page.waitForTimeout(220);
  const targets = {
    viewDeliveries: deliveries,
    resultCard,
    createWebhook: button(page, "Create webhook"),
  };
  const inlineWarning = visible(
    page,
    resultCard.getByText(/Receiver answered HTTP 500: upstream timeout/i),
  );
  const geometry = await measure(page, targets, overlay, inlineWarning);
  const observed = {
    feedback: {
      placement: geometry.overlayBox
        ? "toast"
        : (await resultCard.isVisible())
          ? "inline"
          : "not-found",
      expandedToast: expanded,
      toastText: await visibleText(overlay),
      inlineWarningText: await visibleText(inlineWarning),
      inlineResultText: await visibleText(resultCard),
      receiver500Shown: await visible(
        page,
        resultCard.getByText("HTTP 500", { exact: true }),
      ).isVisible(),
    },
    ...geometry,
    shots: [await screenshot(page, scenario, width)],
  };
  const center = geometry.targets.viewDeliveries.center;
  if (center && center.hit !== "offscreen") {
    // Raw coordinates are intentional: locator.click/tap waits for the toast to
    // go away and gives a false pass if it currently intercepts the control.
    if (mobile) await page.touchscreen.tap(center.x, center.y);
    else await page.mouse.click(center.x, center.y);
    await page
      .waitForURL((url) => url.searchParams.get("webhook") === hookId, {
        timeout: 1000,
      })
      .catch(() => {});
    const url = new URL(page.url());
    if (url.searchParams.get("webhook") === hookId) {
      await page
        .waitForResponse(
          (r) => r.url().includes(`/webhook-events/?webhook_id=${hookId}`),
          { timeout: 400 },
        )
        .catch(() => {});
    }
    observed.followupTap = {
      attempted: true,
      pathname: url.pathname,
      correctWebhookFilter: url.searchParams.get("webhook") === hookId,
    };
  } else {
    observed.followupTap = { attempted: false, correctWebhookFilter: false };
  }
  observed.shots.push(await screenshot(page, `${scenario}-followup`, width));
  observed.network = {
    postCount: network.writes.filter((write) => write.method === "POST").length,
    patchCount: network.writes.filter((write) => write.method === "PATCH")
      .length,
    writes: network.writes,
    scopedDeliveryGetCount: network.deliveryRequests.filter(
      (entry) => entry.webhookId === hookId,
    ).length,
  };
  const blocked =
    geometry.targets.viewDeliveries.sampleHits?.filter((hit) => hit === "toast")
      .length ?? 0;
  const verdict_hint =
    !observed.feedback.receiver500Shown || observed.network.postCount !== 1
      ? "Missing expected receiver result or single Send test POST."
      : !observed.followupTap.correctWebhookFilter
        ? `Delivery follow-up did not navigate; toast intercepted ${blocked}/9 sampled points.`
        : blocked
          ? `Delivery follow-up navigated, but the toast intercepted ${blocked}/9 sampled points.`
          : "Delivery follow-up navigated to the correct webhook filter with no toast hit on the control.";
  return { observed, verdict_hint };
}

async function logsScenario(page, network, { width, mobile, scenario }) {
  const copyLink = scenario === "logs-copy-link";
  const selected = copyLink ? "Copy request link" : "Copy reference";
  const expectedNotice = copyLink ? "Request link copied" : "Reference copied";
  await page.goto(`${origin}${base}/logs`, { waitUntil: "domcontentloaded" });
  if (mobile) {
    const requests = page.getByRole("list", { name: "Requests" });
    await click(requests.getByRole("button").first(), mobile, 50000);
  } else {
    await click(
      page.locator(`.ag-center-cols-container [row-id="${log.id}"]`).first(),
      mobile,
      50000,
    );
  }
  const summary = page.getByRole("list", { name: "Summary", exact: true });
  await summary.waitFor();
  const targets = {
    durationLabel: text(summary, "Duration"),
    tokensLabel: text(summary, "Tokens"),
    durationValue: text(summary, "300 ms"),
    tokensValue: text(summary, "300 in / 100 out"),
    copyReference: button(page, "Copy reference"),
    copyLink: button(page, "Copy request link"),
  };
  const draw = visible(page, page.getByRole("dialog").filter({ has: summary }));
  const labelKeys = ["durationLabel", "tokensLabel"];
  const beforeAction = await measure(page, targets, null, null, labelKeys);
  const control = visible(page, button(page, selected));
  await click(control, mobile);
  const receipt = /\b(?:copied|on the clipboard)\b/i;
  const inlineFeedback = visible(page, draw.getByText(receipt));
  const toastFeedback = visible(
    page,
    page.locator(toast).filter({ hasText: receipt }),
  );
  const anyFeedback = visible(page, page.getByText(receipt));
  await present(anyFeedback, 1400);
  await page.waitForTimeout(210);
  const geometry = await measure(
    page,
    targets,
    toastFeedback,
    inlineFeedback,
    labelKeys,
  );
  const copyExpected = copyLink
    ? new URL(`${base}/logs?log=${log.id}`, origin).href
    : log.request_id;
  // Real Chromium clipboard, not a writeText test double. Record equality only.
  const clipboardMatches = await page.evaluate(async (expected) => {
    try {
      return (await navigator.clipboard.readText()) === expected;
    } catch {
      return null;
    }
  }, copyExpected);
  const toastText = await visibleText(toastFeedback);
  const inlineText = await visibleText(inlineFeedback);
  const capturedText =
    toastText ?? inlineText ?? (await visibleText(anyFeedback));
  const observed = {
    feedback: {
      placement: toastText ? "toast" : capturedText ? "inline" : "not-found",
      text: capturedText,
      exactGradeReceipt: capturedText === expectedNotice,
    },
    clipboardMatches,
    beforeCopyTargets: beforeAction.targets,
    ...geometry,
    network: {
      postCount: network.writes.filter((write) => write.method === "POST")
        .length,
      patchCount: network.writes.filter((write) => write.method === "PATCH")
        .length,
      expectedLogDetailGetCount: network.detailRequests.length,
    },
    shots: [await screenshot(page, scenario, width)],
  };
  const covered = labelKeys.filter(
    (key) =>
      geometry.targets[key].toastIntersection ||
      geometry.targets[key].inlineFeedbackIntersection,
  );
  const hidden = labelKeys.filter(
    (key) =>
      !geometry.targets[key].rendered ||
      geometry.targets[key].center?.hit === "offscreen",
  );
  const verdict_hint =
    clipboardMatches !== true || !capturedText
      ? "Missing copy confirmation or clipboard does not match the expected value."
      : covered.length
        ? `Copy succeeds, but the feedback overlaps: ${covered.join(", ")}.`
        : hidden.length
          ? `Copy succeeds, but summary labels are not in view: ${hidden.join(", ")}.`
          : "Copy succeeds, confirmation is visible, and neither summary label is overlapped.";
  return { observed, verdict_hint };
}

await mkdir(`${root}/shots`, { recursive: true });
const browser = await getBrowser();
const rows = [];
try {
  for (const [width, height] of viewports) {
    const mobile = width < 640;
    for (const scenario of [
      "webhook-test-warning",
      "logs-copy-reference",
      "logs-copy-link",
    ]) {
      const area = scenario.startsWith("webhook") ? "webhooks" : "logs";
      const context = await browser.newContext({
        viewport: { width, height },
        deviceScaleFactor: 1,
        colorScheme: "light",
        timezoneId: "UTC",
        isMobile: mobile,
        hasTouch: mobile,
      });
      try {
        await context.addInitScript((jwt) => {
          localStorage.setItem("accessToken", jwt);
          localStorage.setItem("refreshToken", jwt);
          localStorage.setItem("rememberMe", "true");
          localStorage.setItem("initial-render", "done");
        }, FAKE_JWT);
        if (area === "logs")
          await context.grantPermissions(
            ["clipboard-read", "clipboard-write"],
            { origin },
          );
        const page = await context.newPage();
        page.setDefaultTimeout(10000);
        const network = mock(page, area);
        await network.ready;
        try {
          const run = area === "webhooks" ? webhookScenario : logsScenario;
          const evidence = await run(page, network, {
            width,
            mobile,
            scenario,
          });
          rows.push({ item: 6, scenario, build, width, ...evidence });
          console.log(
            `${build} ${width} ${scenario}: ${evidence.verdict_hint}`,
          );
        } catch (error) {
          // Preserve evidence instead of turning an unobservable state or a
          // regression into a nonzero exit. Do not dump DOM/headers/storage.
          const shot = await screenshot(page, scenario, width).catch(
            () => null,
          );
          const message = String(error.message)
            .split("\n")
            .slice(0, 5)
            .join("\n");
          rows.push({
            item: 6,
            scenario,
            build,
            width,
            observed: { incomplete: true, message, shots: shot ? [shot] : [] },
            verdict_hint:
              "Scenario setup or evidence collection did not complete.",
          });
          console.error(`${build} ${width} ${scenario}: ${message}`);
        }
      } finally {
        await context.close();
      }
    }
  }
} finally {
  await browser.close();
  await writeFile(
    `${root}/proof/results-toast-${build}.json`,
    `${JSON.stringify(rows, null, 2)}\n`,
  );
}
