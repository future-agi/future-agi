#!/usr/bin/env node
import { mkdir, writeFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import {
  getBrowser,
  FAKE_JWT,
  PORTS,
} from "/srv/fleet/work/r14a/harness/grade14/harness/lib.mjs";

const build = process.argv[2];
if (!["before", "after", "tip"].includes(build)) {
  console.error(
    "Usage: node /srv/fleet/work/r14a/proof/mcp.mjs <before|after|tip>",
  );
  process.exit(2);
}
process.env.PLAYWRIGHT_BROWSERS_PATH ??= "/opt/pw-browsers";
const root = "/srv/fleet/work/r14a";
const origin = `http://127.0.0.1:${PORTS[build]}`;
const screen = "/dashboard/gateway/mcp?tab=approvals";
const api = "http://localhost:8100";
const approvals = "/agentcc/mcp/approvals/";
const approvalId = "00000000-0000-4000-8000-000000000014";
const decisionPath = `${approvals}${approvalId}/decision/`;
const tool = "support-tools__search_docs";
const cardSelector = `article[aria-label="Approval for ${tool}"]`;
const conflict = {
  message: "This approval is no longer pending. Refresh the list.",
};
const dimensions = [
  [1440, 900],
  [390, 844],
  [360, 780],
];
const scenarios = [
  { item: 2, scenario: "ack-slow-read" },
  { item: 4, scenario: "expiry-conflict" },
];
const ACK_CHECK_MS = 31_200;
const EXPIRY_WINDOW_MS = 14_000;
const wrap = (result) => ({ status: true, result });
const shotPath = (item, scenario, width) =>
  `${root}/shots/i${item}-${scenario}-${build}-${width}.png`;

function fulfill(route, status, json) {
  return route.fulfill({
    status,
    json,
    headers: {
      "access-control-allow-origin": origin,
      "access-control-allow-credentials": "true",
      "cache-control": "no-store",
    },
  });
}

async function setup(page, item) {
  const state = { posts: [], reads: [], row: null, inFlightReads: 0 };
  let hold = false;
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  state.release = () => {
    hold = false;
    release();
  };

  // Never forward an approval mutation to the shared stub. Other scenario
  // dependencies are read-only and use the grade's per-page stub variant.
  await page.route(`${api}/**`, (route) => {
    const request = route.request();
    if (!["GET", "OPTIONS"].includes(request.method()))
      return fulfill(route, 405, {});
    return route.continue({
      headers: {
        ...request.headers(),
        "x-stub-area": "mcp-g5vs",
        "x-stub-mode": "populated",
        "x-stub-delay": "0",
      },
    });
  });
  await page.route(`${api}${approvals}**`, async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === "OPTIONS") return route.fallback();
    if (req.method() === "GET" && path === approvals) {
      const now = Date.now();
      state.row ??= {
        approval_id: approvalId,
        org_id: "00000000-0000-4000-8000-000000000009",
        virtual_server_id: "00000000-0000-4000-8000-0000000000a1",
        tool,
        args_hash: "a".repeat(64),
        agent_run_id: "proof-run",
        principal: { kind: "user", user_id: "u1" },
        status: "pending",
        requested_at: new Date(now - 60_000).toISOString(),
        expires_at: new Date(
          now + (item === 4 ? EXPIRY_WINDOW_MS : 3_600_000),
        ).toISOString(),
      };
      const read = { held: hold, requestedAt: now };
      state.reads.push(read);
      if (read.held) {
        ++state.inFlightReads;
        await gate;
        --state.inFlightReads;
      }
      read.result = state.row.status;
      read.releasedAt = Date.now();
      return fulfill(route, 200, wrap([state.row]));
    }
    if (req.method() !== "POST" || path !== decisionPath || !state.row)
      return fulfill(route, 404, {});
    const { decision } = req.postDataJSON() ?? {};
    const requestAt = Date.now();
    const expiresAt = Date.parse(state.row.expires_at);
    const post = {
      decision,
      requestAt,
      msToExpiryAtSubmit: expiresAt - requestAt,
    };
    state.posts.push(post);
    if (item === 4) {
      // The request was pending when submitted. It expires while its POST is
      // in flight. The actual endpoint's 409 body does not identify the cause.
      await sleep(Math.max(0, expiresAt - Date.now() + 200));
      state.row.status = "expired";
    }
    if (state.row.status !== "pending") {
      Object.assign(post, {
        status: 409,
        mockRecordStatus: state.row.status,
        responseAt: Date.now(),
      });
      return fulfill(route, 409, conflict);
    }
    state.row.status = decision === "deny" ? "denied" : "approved";
    state.row.decided_by = "Alex Rivera";
    state.row.decided_at = new Date().toISOString();
    hold = true;
    Object.assign(post, {
      status: 200,
      mockRecordStatus: state.row.status,
      responseAt: Date.now(),
    });
    return fulfill(route, 200, wrap(state.row));
  });
  return state;
}

async function inspect(page) {
  return page.evaluate(
    ({ cardSelector }) => {
      const norm = (text) => (text || "").replace(/\s+/g, " ").trim();
      const rendered = (el) =>
        el?.getClientRects().length &&
        getComputedStyle(el).visibility === "visible";
      const bounds = (el) => {
        const { x, y, width, height } = el.getBoundingClientRect();
        return {
          x: Math.round(x),
          y: Math.round(y),
          width: Math.round(width),
          height: Math.round(height),
        };
      };
      const overlapPx = (a, b) =>
        Math.max(
          0,
          Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x),
        ) *
        Math.max(
          0,
          Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y),
        );
      const viewport = { x: 0, y: 0, width: innerWidth, height: innerHeight };
      const card = document.querySelector(cardSelector);
      const dialog = Array.from(
        document.querySelectorAll('[role="dialog"]'),
      ).find(rendered);
      const statusText =
        Array.from(card?.querySelectorAll("span, p, div") || [])
          .filter(rendered)
          .map((el) => norm(el.innerText))
          .find((t) => /^(Pending|Approved|Denied|Expired)$/i.test(t)) ?? null;
      const controls = Array.from(document.querySelectorAll("button"))
        .filter(rendered)
        .map((el) => {
          const text = norm(el.getAttribute("aria-label") || el.innerText);
          return {
            text,
            inDialog: Boolean(dialog?.contains(el)),
            inCard: Boolean(card?.contains(el)),
            enabled:
              !el.disabled && el.getAttribute("aria-disabled") !== "true",
            busy: el.getAttribute("aria-busy") === "true",
            box: bounds(el),
          };
        })
        .filter(
          ({ text, inDialog }) =>
            inDialog ||
            /^(Approve|Deny|Refresh|Reload|Copy reference|Try again|Retry)$/i.test(
              text,
            ),
        );
      const noReply =
        /did not (?:reply|respond)|no (?:reply|response)|unanswered|timed out/i;
      const expiry = /\bexpired\b|\bhas passed\b|\bexpiration\b/i;
      const nextStep =
        /\brefresh\b|\breload\b|\b(?:new|another|fresh) (?:approval |tool call )?request\b|\b(?:agent|caller)\b.*\b(?:again|another tool call|resubmit)\b/i;
      const retryLabel = /^(?:Try again|Retry)$/i;
      const isFeedback =
        /could not be confirmed|already decided|expired|no longer pending|request (?:approved|denied)|decision (?:recorded|saved)|refresh before/i;
      const selector =
        '[role="alert"], [role="status"], [aria-live], .notistack-Snackbar, p, span';
      const feedback = Array.from(document.querySelectorAll(selector))
        .filter(rendered)
        .flatMap((el) => {
          const text = norm(el.innerText);
          const semantic = el.matches(
            '[role="alert"], [role="status"], [aria-live], .notistack-Snackbar',
          );
          if (
            !text ||
            /^(?:Expired|Expired requests)$/i.test(text) ||
            (!semantic &&
              !isFeedback.test(text) &&
              !noReply.test(text) &&
              !expiry.test(text))
          )
            return [];
          const location = el.closest(
            '.notistack-Snackbar, [class*="Snackbar"]',
          )
            ? "toast"
            : dialog?.contains(el)
              ? "dialog"
              : card?.contains(el)
                ? "card"
                : "page";
          return [{ text, location, box: bounds(el), semantic }];
        })
        .filter(
          (f, i, all) =>
            !all.some(
              (other, j) =>
                j !== i &&
                f.location === other.location &&
                ((other.text === f.text &&
                  (Number(other.semantic) > Number(f.semantic) ||
                    (other.semantic === f.semantic && j < i))) ||
                  (other.semantic &&
                    !f.semantic &&
                    other.text.includes(f.text))),
            ),
        )
        .map(({ text, location, box }) => ({
          text,
          location,
          box,
          inViewport: overlapPx(box, viewport) > 0,
          overlaps: controls.map((c) => ({
            control: c.text,
            inDialog: c.inDialog,
            pixels: overlapPx(box, c.box),
          })),
        }));
      return {
        cardStatus: statusText,
        dialogText: dialog ? norm(dialog.innerText) : null,
        emptyStateVisible: Array.from(
          document.querySelectorAll("h1,h2,h3,h4,h5,h6,p"),
        ).some(
          (el) =>
            rendered(el) &&
            /^no (?:tool )?approval requests/i.test(norm(el.innerText)),
        ),
        noReplyVisible: feedback.some((f) => noReply.test(f.text)),
        retryVisible: controls.some((c) => retryLabel.test(c.text)),
        retryEnabled: controls.some(
          (c) => retryLabel.test(c.text) && c.enabled,
        ),
        cardDecisionEnabled: controls.some(
          (c) => c.inCard && c.enabled && /^(Approve|Deny)$/i.test(c.text),
        ),
        alreadyDecidedVisible: feedback.some((f) =>
          /already decided|someone else (?:approved|denied)/i.test(f.text),
        ),
        expiryExplanationVisible: feedback.some(
          (f) =>
            expiry.test(f.text) &&
            !/\bexpir(?:y|ation)\b.*does not run/i.test(f.text),
        ),
        expiryNextStepVisible: feedback.some(
          (f) => expiry.test(f.text) && nextStep.test(f.text),
        ),
        controls,
        feedback,
      };
    },
    { cardSelector },
  );
}

async function activate(locator, mobile) {
  return mobile
    ? locator.tap({ timeout: 6000 })
    : locator.click({ timeout: 6000 });
}

async function submit(page, button, mobile, timeout = 25_000) {
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url() === `${api}${decisionPath}` && r.request().method() === "POST",
      { timeout },
    ),
    activate(button, mobile),
  ]);
  const failure = await response.finished();
  if (failure) throw failure;
  return response.status();
}

async function run(browser, width, height, { item, scenario }) {
  const row = {
    item,
    scenario,
    build,
    width,
    observed: {},
    verdict_hint: "inconclusive",
  };
  const observed = row.observed;
  const mobile = width < 600;
  const ctx = await browser.newContext({
    viewport: { width, height },
    isMobile: mobile,
    hasTouch: mobile,
    deviceScaleFactor: 1,
    colorScheme: "light",
    timezoneId: "UTC",
  });
  let state;
  let page;
  try {
    await ctx.addInitScript((jwt) => {
      localStorage.setItem("accessToken", jwt);
      localStorage.setItem("refreshToken", jwt);
      localStorage.setItem("rememberMe", "true");
      localStorage.setItem("initial-render", "done");
    }, FAKE_JWT);
    page = await ctx.newPage();
    state = await setup(page, item);
    await page.goto(`${origin}${screen}`, { waitUntil: "domcontentloaded" });
    const card = page.locator(cardSelector);
    const dialog = page.getByRole("dialog");
    await card
      .getByRole("button", { name: "Approve", exact: true })
      .waitFor({ timeout: 25_000 });
    observed.initial = await inspect(page);
    await activate(
      card.getByRole("button", { name: "Approve", exact: true }),
      mobile,
    );
    observed.firstBrowserResponse = await submit(
      page,
      dialog.getByRole("button", {
        name: /^(Approve tool call|Approve|Confirm)$/i,
      }),
      mobile,
    );

    if (item === 2) {
      await sleep(
        Math.max(0, state.posts[0].requestAt + ACK_CHECK_MS - Date.now()),
      );
      observed.atCheckpoint = {
        elapsedMs: Date.now() - state.posts[0].requestAt,
        heldReadStarted: state.reads.some((read) => read.held),
        heldReadsUnreleased: state.inFlightReads,
        postCount: state.posts.length,
        ...(await inspect(page)),
      };
      const shot = shotPath(item, scenario, width);
      await page.screenshot({ path: shot, timeout: 12_000 });
      observed.shot = shot;
      const retry = page
        .getByRole("button", { name: /^(Try again|Retry)$/i })
        .first();
      observed.retryAttempt = null;
      if ((await retry.isVisible()) && (await retry.isEnabled())) {
        observed.retryAttempt = mobile ? "tap" : "click";
        observed.retryBrowserResponse = await submit(
          page,
          retry,
          mobile,
          6500,
        ).catch((error) => {
          observed.retryError = `${error.name}: ${error.message.split("\n")[0]}`;
          return null;
        });
      }
      observed.postCountWhileReadHeld = state.posts.length;
      state.release();
      await card
        .getByText("Approved", { exact: true })
        .waitFor({ timeout: 9000 })
        .catch(() => {});
      await dialog.waitFor({ state: "hidden", timeout: 3500 }).catch(() => {});
      observed.afterReadRelease = await inspect(page);
      if (observed.retryAttempt) {
        const afterRetry = shotPath(item, `${scenario}-retried`, width);
        await page.screenshot({ path: afterRetry, timeout: 12_000 });
        observed.retryShot = afterRetry;
      }
      const s = observed.atCheckpoint;
      if (observed.firstBrowserResponse === 200 && s.heldReadsUnreleased > 0) {
        if (
          s.noReplyVisible ||
          s.retryVisible ||
          (!s.dialogText && s.cardDecisionEnabled) ||
          observed.postCountWhileReadHeld > 1
        ) {
          row.verdict_hint =
            "regression: acknowledged decision offers a repeat action or is reported as unanswered";
        } else if (
          /^approved$/i.test(s.cardStatus) &&
          !s.dialogText &&
          observed.postCountWhileReadHeld === 1
        ) {
          row.verdict_hint =
            "fixed: shows Approved before the held read returns, with no repeat action";
        } else if (
          /^pending$/i.test(s.cardStatus) &&
          s.dialogText &&
          s.controls.some((c) => c.inDialog && c.busy && !c.enabled)
        ) {
          row.verdict_hint =
            "baseline: pending, no false timeout or repeat action";
        } else {
          row.verdict_hint =
            "acknowledged decision is not shown while the read is held";
        }
      }
    } else {
      await dialog.waitFor({ state: "hidden", timeout: 6000 }).catch(() => {});
      // Put the affected card in view for mobile captures; page-level feedback
      // and the card are both adjacent in this isolated one-row fixture.
      await card.scrollIntoViewIfNeeded({ timeout: 3000 }).catch(() => {});
      observed.atConflict = await inspect(page);
      const shot = shotPath(item, scenario, width);
      await page.screenshot({ path: shot, timeout: 12_000 });
      observed.shot = shot;
      observed.conflictResponse = conflict;
      const s = observed.atConflict;
      if (
        observed.firstBrowserResponse === 409 &&
        state.posts[0].msToExpiryAtSubmit > 0 &&
        !s.dialogText
      ) {
        if (s.alreadyDecidedVisible)
          row.verdict_hint =
            "regression: expiry is attributed to another decision";
        else if (s.expiryExplanationVisible && s.expiryNextStepVisible)
          row.verdict_hint = "fixed: expiry is explained with a next step";
        else row.verdict_hint = "baseline: generic conflict feedback";
      }
    }
  } catch (error) {
    observed.harnessError = `${error.name}: ${error.message.split("\n")[0]}`;
    if (page && !page.isClosed()) {
      const shot = shotPath(item, scenario, width);
      await page.screenshot({ path: shot, timeout: 3500 }).then(
        () => {
          observed.shot = shot;
        },
        () => {},
      );
    }
  } finally {
    if (state) {
      state.release();
      observed.postCount = state.posts.length;
      observed.posts = state.posts.map(
        ({ requestAt, responseAt, ...post }) => ({
          ...post,
          responseDelayMs:
            responseAt === undefined ? null : responseAt - requestAt,
        }),
      );
      observed.listReads = state.reads.map(({ held, result }) => ({
        held,
        result: result ?? null,
      }));
    }
    await ctx.close();
  }
  console.log(
    `${build} ${width} item ${item}: ${observed.harnessError ?? row.verdict_hint}`,
  );
  return row;
}

await Promise.all([
  mkdir(`${root}/proof`, { recursive: true }),
  mkdir(`${root}/shots`, { recursive: true }),
]);
const browser = await getBrowser();
try {
  const byWidth = await Promise.all(
    dimensions.map(async ([width, height]) => {
      const rows = [];
      for (const scenario of scenarios)
        rows.push(await run(browser, width, height, scenario));
      return rows;
    }),
  );
  const rows = byWidth
    .flat()
    .sort(
      (a, b) =>
        a.item - b.item ||
        dimensions.findIndex(([w]) => w === a.width) -
          dimensions.findIndex(([w]) => w === b.width),
    );
  await writeFile(
    `${root}/proof/results-mcp-${build}.json`,
    `${JSON.stringify(rows, null, 2)}\n`,
  );
} finally {
  await browser.close();
}
