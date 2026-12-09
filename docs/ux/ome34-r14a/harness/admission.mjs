import { mkdir, writeFile } from "node:fs/promises";
import {
  getBrowser,
  FAKE_JWT,
  PORTS,
} from "/srv/fleet/work/r14a/harness/grade14/harness/lib.mjs";

const build = process.argv[2];
if (!["before", "after", "tip"].includes(build)) {
  console.error("Usage: node admission.mjs <before|after|tip>");
  process.exit(2);
}
process.env.PLAYWRIGHT_BROWSERS_PATH ??= "/opt/pw-browsers";

const root = "/srv/fleet/work/r14a";
const item = 7;
const scenario = "admission-reload-500";
const appOrigin = `http://127.0.0.1:${PORTS[build]}`;
const backend = "http://localhost:8100";
const activeUrl = `${backend}/agentcc/org-configs/active/`;
const path =
  "/dashboard/gateway/settings?tab=org-config&section=budgets&focus=admission";
const viewports = [
  [1440, 900],
  [390, 844],
  [360, 780],
];
const draftAmount = "0.41";
const retryName = /^(?:try again|retry)(?:\b.*)?$/i;
const readErrorText =
  /(?:could(?:n['’]t| not)|unable|failed|can['’]t|cannot|not able)\b[^.!?]{0,90}\b(?:load|read|reload|refresh)\b[^.!?]{0,90}\b(?:admission|policy)\b|\b(?:policy|admission policy)\b[^.!?]{0,50}\b(?:could not|couldn['’]t|was not|wasn['’]t|failed to|cannot|can['’]t)\b[^.!?]{0,35}\b(?:load(?:ed)?|read|reload(?:ed)?|refresh(?:ed)?)\b|\b(?:policy (?:read|reload|refresh) failed|server error|(?:the )?server (?:returned|encountered|reported) an error|HTTP 500)\b/i;
const releaseText =
  /\bdaily (?:admission )?caps\b[^.!?]{0,110}\b(?:cannot|can['’]t|can not|unavailable|not available)\b[^.!?]{0,100}\bin this release\b/i;
const guardText =
  /(?:saved|current|server) policy (?:has )?changed|(?:review|discard) (?:your edits|this draft)|(?:revision|draft) (?:is |has )?(?:stale|changed|out of date)/i;

function deferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function bounded(promise, message, ms = 5000) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(message)), ms);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function activeFixture(revision) {
  return {
    status: true,
    result: {
      organization: "00000000-0000-4000-8000-0000000000b1",
      admission_cap_ledger: "ready",
      budgets: { admission_caps_enabled: true, policy_revision: revision },
      routing: { agents: { max_run_usd: revision === 1 ? 0.2 : 0.28 } },
      version: revision,
    },
  };
}

async function mockNetwork(page) {
  const reads = [];
  const writes = [];
  const holds = [];
  const pending = [];
  let revision = 1;
  const reply = (route, status, json) =>
    route.fulfill({
      status,
      json,
      headers: {
        "access-control-allow-origin": appOrigin,
        "access-control-allow-credentials": "true",
      },
    });
  // Override shared fixture mode and delay without mutating the stub.
  await page.route(`${backend}/**`, (route) =>
    route.continue({
      headers: {
        ...route.request().headers(),
        "x-stub-mode": "populated",
        "x-stub-delay": "0",
      },
    }),
  );
  await page.route(`${backend}/agentcc/org-configs/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const endpoint = new URL(request.url()).pathname;
    if (method === "GET" && endpoint === new URL(activeUrl).pathname) {
      const hold = holds.shift();
      const entry = {
        trigger: hold?.trigger ?? "background-or-initial",
        status: null,
        revision: null,
      };
      reads.push(entry);
      if (hold) {
        hold.started.resolve();
        await hold.release.promise;
        if (hold.nextRevision) revision = hold.nextRevision;
      }
      entry.status = hold?.status ?? 200;
      entry.revision = entry.status === 200 ? revision : null;
      return reply(
        route,
        entry.status,
        entry.status === 200
          ? activeFixture(revision)
          : {
              status: false,
              message: "Internal server error",
            },
      );
    }
    if (!["GET", "OPTIONS", "HEAD"].includes(method)) {
      let body;
      try {
        body = request.postDataJSON();
      } catch {
        /* Record only allowlisted fields. */
      }
      const budgets = body?.budgets;
      const runCeiling = body?.routing?.agents?.max_run_usd;
      writes.push({
        method,
        endpoint,
        fields: {
          ...(Number.isSafeInteger(budgets?.policy_revision) && {
            policyRevision: budgets.policy_revision,
          }),
          ...(typeof budgets?.admission_caps_enabled === "boolean" && {
            capsEnabled: budgets.admission_caps_enabled,
          }),
          ...(typeof runCeiling === "number" && { runCeiling }),
        },
      });
      return reply(route, 409, {
        status: false,
        message: "Unexpected write in this read-only scenario",
      });
    }
    return route.fallback();
  });
  await page.route(`${backend}/agentcc/api-keys/**`, (route) =>
    route.request().method() === "GET"
      ? reply(route, 200, { status: true, result: [] })
      : route.fallback(),
  );
  return {
    reads,
    writes,
    hold(trigger, status, nextRevision) {
      const entry = {
        trigger,
        status,
        nextRevision,
        started: deferred(),
        release: deferred(),
      };
      holds.push(entry);
      pending.push(entry);
      return entry;
    },
    async releaseAll() {
      for (const entry of pending) entry.release.resolve();
      await page.unrouteAll({ behavior: "wait" });
    },
  };
}

async function snapshot(panel) {
  return panel.evaluate(
    (root, regexes) => {
      const [retryName, readErrorText, releaseText, guardText] = regexes.map(
        ([source, flags]) => new RegExp(source, flags),
      );
      const normalize = (s) => (s ?? "").replace(/\s+/g, " ").trim();
      const isVisible = (element) => {
        if (!element) return false;
        const rect = element.getBoundingClientRect();
        return (
          rect.width > 0 &&
          rect.height > 0 &&
          getComputedStyle(element).visibility === "visible"
        );
      };
      const text = (element) =>
        isVisible(element) ? normalize(element.innerText) : null;
      const select = (id) => root.querySelector(`[data-testid="${id}"]`);
      const buttons = [
        ...root.querySelectorAll('button, [role="button"]'),
      ].filter(isVisible);
      const label = (button) =>
        normalize(button.getAttribute("aria-label") || button.innerText);
      const findButton = (rx) =>
        buttons.find((button) => rx.test(label(button)));
      const retry = findButton(retryName);
      const reload = findButton(/^Reload(?:ing)? (?:admission )?policy/i);
      const activate =
        select("admission-activate") ??
        findButton(/^(?:save and )?activate(?: draft| caps)?$/i);
      const draft = select("admission-draft");
      const ceiling = [...root.querySelectorAll("label")].find((el) =>
        /per-run ceiling/i.test(text(el) ?? ""),
      )?.control;
      const alerts = [
        ...root.querySelectorAll(
          '[role="alert"], [role="status"], .MuiAlert-root',
        ),
      ].filter(isVisible);
      const findMessage = (pattern) =>
        alerts.find((el) => pattern.test(text(el) ?? "")) ??
        [...root.querySelectorAll("p, span, div")]
          .filter(isVisible)
          .reverse()
          .find((el) => pattern.test(text(el) ?? ""));
      // In case the fix reports an error as a toast outside the editor.
      const externalReadError = [
        ...document.querySelectorAll('[role="alert"], [role="status"]'),
      ].find((el) => !root.contains(el) && readErrorText.test(text(el) ?? ""));
      const readError = [
        select("admission-error"),
        findMessage(readErrorText),
        externalReadError,
      ].find(isVisible);
      const release = findMessage(releaseText);
      const validation = select("admission-validation");
      const revisionGuard = guardText.test(text(validation) ?? "")
        ? validation
        : findMessage(guardText);
      const rect = (element) => {
        if (!isVisible(element)) return null;
        const { left, right, top, bottom } = element.getBoundingClientRect();
        return { left, right, top, bottom };
      };
      const visibleRect = (element) => {
        const box = rect(element);
        if (!box) return null;
        const clipped = {
          left: Math.max(0, box.left),
          top: Math.max(0, box.top),
          right: Math.min(innerWidth, box.right),
          bottom: Math.min(innerHeight, box.bottom),
        };
        for (
          let ancestor = element.parentElement;
          ancestor;
          ancestor = ancestor.parentElement
        ) {
          const css = getComputedStyle(ancestor);
          const bounds = ancestor.getBoundingClientRect();
          if (css.overflowX !== "visible") {
            clipped.left = Math.max(
              clipped.left,
              bounds.left + ancestor.clientLeft,
            );
            clipped.right = Math.min(
              clipped.right,
              bounds.left + ancestor.clientLeft + ancestor.clientWidth,
            );
          }
          if (css.overflowY !== "visible") {
            clipped.top = Math.max(
              clipped.top,
              bounds.top + ancestor.clientTop,
            );
            clipped.bottom = Math.min(
              clipped.bottom,
              bounds.top + ancestor.clientTop + ancestor.clientHeight,
            );
          }
        }
        return area(clipped) ? clipped : null;
      };
      const area = (box) =>
        box
          ? Math.max(0, box.right - box.left) *
            Math.max(0, box.bottom - box.top)
          : 0;
      const overlap = (feedback, control) => {
        const a = visibleRect(feedback);
        const b = visibleRect(control);
        return a && b
          ? Math.round(
              area({
                left: Math.max(a.left, b.left),
                top: Math.max(a.top, b.top),
                right: Math.min(a.right, b.right),
                bottom: Math.min(a.bottom, b.bottom),
              }),
            )
          : null;
      };
      const control = (button) =>
        isVisible(button)
          ? {
              label: label(button),
              enabled: !button.matches(':disabled, [aria-disabled="true"]'),
              inViewport: Boolean(visibleRect(button)),
              fullyInViewport:
                Math.abs(area(visibleRect(button)) - area(rect(button))) < 1,
            }
          : null;
      const errorText = text(readError);
      return {
        savedStatus: text(
          select("admission-policy-current")?.firstElementChild,
        ),
        draftVisible: isVisible(draft),
        draftHeading: text(draft?.firstElementChild),
        perRunCeiling: isVisible(ceiling) ? ceiling.value : null,
        activate: control(activate),
        reload: control(reload),
        retry: control(retry),
        errorText,
        errorInViewport: Boolean(visibleRect(readError)),
        reportsPolicyReadFailure: readErrorText.test(errorText ?? ""),
        explicitlyMentionsServerError:
          /\bserver error\b|\bserver (?:returned|encountered|reported) an error\b|\bHTTP 500\b/i.test(
            errorText ?? "",
          ),
        releaseUnavailableText: text(release),
        releaseUnavailableInViewport: Boolean(visibleRect(release)),
        revisionGuardText: text(revisionGuard),
        feedbackOverlapPx2: {
          readErrorWithActivate: overlap(readError, activate),
          readErrorWithReload: overlap(readError, reload),
          readErrorWithRetry:
            retry && readError?.contains(retry)
              ? "contained-action"
              : overlap(readError, retry),
          releaseNoticeWithActivate: overlap(release, activate),
        },
      };
    },
    [retryName, readErrorText, releaseText, guardText].map((rx) => [
      rx.source,
      rx.flags,
    ]),
  );
}

async function run(browser, width, height) {
  const row = {
    item,
    scenario,
    build,
    width,
    observed: { shots: {} },
    verdict_hint: "scenario-incomplete",
  };
  const o = row.observed;
  const ctx = await browser.newContext({
    viewport: { width, height },
    deviceScaleFactor: 1,
    colorScheme: "light",
  });
  let network;
  let stage = "setup";
  let readsBeforeRetry = null;
  try {
    await ctx.addInitScript((jwt) => {
      localStorage.setItem("accessToken", jwt);
      localStorage.setItem("refreshToken", jwt);
      localStorage.setItem("rememberMe", "true");
      localStorage.setItem("initial-render", "done");
    }, FAKE_JWT);
    const page = await ctx.newPage();
    page.setDefaultTimeout(10000);
    network = await mockNetwork(page);
    const panel = page.getByTestId("admission-cap-policy");
    const shot = async (name) => {
      const file = `${root}/shots/i${item}-${scenario}${name === "error" ? "" : `-${name}`}-${build}-${width}.png`;
      await page.screenshot({ path: file, animations: "disabled" });
      o.shots[name] = file;
    };
    const revision = (n) =>
      panel.getByTestId("admission-policy-current").getByRole("heading", {
        name: new RegExp(
          `Daily caps active in saved policy\\s*·\\s*Revision ${n}`,
          "i",
        ),
      });
    const retry = page
      .getByRole("button", { name: retryName })
      .and(
        page.locator(
          '[data-testid="admission-cap-policy"] button, [role="alert"] button, [role="status"] button',
        ),
      )
      .first();
    const reload = panel.getByRole("button", {
      name: /^Reload admission policy$/i,
    });
    await page.goto(`${appOrigin}${path}`, { waitUntil: "domcontentloaded" });
    await revision(1).waitFor({ state: "visible", timeout: 45000 });
    o.initialFixture = {
      capsActive: true,
      ledger: "ready",
      revision: 1,
      savedPerRunCeiling: "0.20",
    };
    o.initial = await snapshot(panel);

    stage = "draft";
    await panel.getByTestId("admission-edit").click();
    const ceiling = panel.getByLabel(/per-run ceiling/i);
    await ceiling.fill(draftAmount);
    const activate = panel.getByTestId("admission-activate");
    await activate
      .locator("xpath=self::*[not(@disabled)]")
      .waitFor({ state: "visible" });
    o.enteredDraft = await snapshot(panel);
    await shot("draft");

    stage = "reload";
    const fail = network.hold("reload", 500);
    await reload.click();
    await bounded(
      fail.started.promise,
      "Reload did not issue an active policy GET",
    );
    o.pending = await snapshot(panel);
    await shot("pending");
    const failedResponse = page.waitForResponse(
      (r) => r.url().split("?")[0] === activeUrl && r.status() === 500,
    );
    fail.release.resolve();
    await failedResponse;
    await Promise.any([
      panel
        .getByTestId("admission-error")
        .waitFor({ state: "visible", timeout: 2500 }),
      panel
        .getByText(readErrorText)
        .first()
        .waitFor({ state: "visible", timeout: 2500 }),
      retry.waitFor({ state: "visible", timeout: 2500 }),
    ]).catch(() => {});
    o.error = await snapshot(panel);
    if ((await retry.isVisible()) && !o.error.retry) {
      o.error.retry = {
        label: (await retry.innerText()).trim(),
        enabled: await retry.isEnabled(),
        externalToPanel: true,
      };
    }
    await shot("error");

    stage = "retry";
    o.retryReadCount = 0;
    if ((await retry.isVisible()) && (await retry.isEnabled())) {
      // Measure first, then scroll to the action as a user would have to on a phone.
      await retry.scrollIntoViewIfNeeded();
      o.errorAtRetry = await snapshot(panel);
      await shot("retry");
      readsBeforeRetry = network.reads.length;
      const success = network.hold("retry", 200, 2);
      await retry.click();
      try {
        await bounded(
          success.started.promise,
          "Retry did not issue an active policy GET",
          3000,
        );
        o.retryReadCount = 1;
        o.retryPending = await snapshot(panel);
      } catch (error) {
        o.retryIssue = error.message;
      } finally {
        success.release.resolve();
      }
      if (o.retryReadCount > 0) {
        await revision(2).waitFor({ state: "visible" });
        o.recovered = await snapshot(panel);
        const guard = panel
          .getByTestId("admission-validation")
          .or(panel.getByText(guardText).first())
          .first();
        await (
          (await guard.isVisible()) ? guard : revision(2)
        ).scrollIntoViewIfNeeded();
        await shot("revision");
      }
    }
    const preserved =
      o.pending.perRunCeiling === draftAmount &&
      o.error.perRunCeiling === draftAmount;
    o.draftPreservedThroughPendingAnd500 = preserved;
    o.activationBlockedOn500 = o.error.activate?.enabled === false;
    o.retryClearedPolicyReadError = o.recovered ? !o.recovered.errorText : null;
    o.revisionGuardHeld = Boolean(
      o.recovered?.revisionGuardText &&
        o.recovered?.activate?.enabled === false &&
        o.recovered?.perRunCeiling === draftAmount,
    );
    row.verdict_hint = o.error.releaseUnavailableText
      ? "regression: release-unavailable notice shown after HTTP 500"
      : !o.error.reportsPolicyReadFailure || o.retryReadCount !== 1
        ? "read-failure feedback or working retry missing"
        : !preserved
          ? "no misleading release notice; draft lost on reload"
          : !o.activationBlockedOn500 ||
              !o.retryClearedPolicyReadError ||
              !o.revisionGuardHeld
            ? "read error handled; activation safety or revision guard missing"
            : "read failure explained; retry re-read; draft and revision guard preserved";
  } catch (error) {
    o.incomplete = { stage, message: String(error.message).split("\n")[0] };
  } finally {
    try {
      await network?.releaseAll();
    } finally {
      await ctx.close();
    }
    o.policyReads = network?.reads ?? [];
    o.writes = network?.writes ?? [];
    o.patchCount = o.writes.filter(({ method }) => method === "PATCH").length;
    o.postCount = o.writes.filter(({ method }) => method === "POST").length;
    o.retryReadCount =
      readsBeforeRetry === null ? 0 : o.policyReads.length - readsBeforeRetry;
  }
  return row;
}

await mkdir(`${root}/shots`, { recursive: true });
const results = [];
const browser = await getBrowser();
try {
  for (const [width, height] of viewports)
    results.push(await run(browser, width, height));
} finally {
  await browser.close();
}
const resultFile = `${root}/proof/results-admission-${build}.json`;
await writeFile(resultFile, `${JSON.stringify(results, null, 2)}\n`);
console.log(resultFile);
for (const { width, verdict_hint, observed } of results) {
  console.log(
    `${build} ${width}: ${verdict_hint}${observed.incomplete ? ` (${observed.incomplete.stage}: ${observed.incomplete.message})` : ""}`,
  );
}
